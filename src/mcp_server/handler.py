"""Remote MCP endpoint for Stache (Streamable HTTP, stateless, JSON responses).

Routes (API Gateway HTTP API, no authorizer; this function decides):
  POST /mcp                                     MCP JSON-RPC (bearer token required)
  GET|DELETE /mcp                               405 (no server push, no sessions)
  GET /.well-known/oauth-protected-resource[/mcp]   RFC 9728
  GET /.well-known/oauth-authorization-server   RFC 8414 (facade mode)
  POST /register                                RFC 7591 shim (facade mode)

Speaks the 2025-03-26 / 2025-06-18 / 2025-11-25 protocol revisions. Anything
newer is refused with a plain 400 so dual-era clients fall back to
``initialize``. Tool calls are forwarded to the core REST API with the
caller's own bearer token (see mcp_tools).

Config (env):
  MCP_USER_POOL_ID, MCP_CLIENT_ID          Cognito pool + the MCP connector client
  MCP_COGNITO_DOMAIN                       hosted-UI host, e.g. auth.stache.tech
  CORE_API_URL                             core API base, e.g. https://…/Prod/
  MCP_PUBLIC_BASE_URL                      optional canonical base (custom domain);
                                           default https://<request host>
  MCP_AUTH_MODE                            facade (default) | cognito
  MCP_ALLOWED_REDIRECTS                    extra exact redirect URIs for /register
  MCP_ALLOWED_ORIGINS                      comma list of allowed Origin values
  MCP_ORIGIN_MODE                          log (default) | enforce
  MCP_SIGNUP_URL                           where users without a workspace sign up
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import uuid

from mcp_auth import AuthError, CognitoVerifier
from mcp_tools import TOOL_NAMES, TOOLS, ToolInputError, UpstreamError, run_tool, to_text

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
DEFAULT_HEADER_VERSION = "2025-03-26"  # spec: assume this when the header is absent
SERVER_INFO = {"name": "stache", "title": "Stache", "version": "1.0.0"}
SCOPES = ["openid", "email", "profile"]
CLAUDE_CALLBACKS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback")
_LOOPBACK_RE = re.compile(r"http://(localhost|127\.0\.0\.1)(?::(\d{1,5}))?/callback")
MAX_BODY_BYTES = 1_048_576
INSTRUCTIONS = (
    "Stache is the user's personal knowledge base. Search it before answering questions about "
    "the user's own material, and cite document names.\n"
    "- Only `search` returns text. `get_document` returns metadata and a summary, not content.\n"
    "- An unfiltered search is a ranked sample across many documents. If you can name the "
    "document (doc_id, filename, date), pass it as `filter` (exact match; copy values from earlier "
    "results).\n"
    "- To read one document completely: filter to it, set top_k >= its total_chunks (max 50), "
    "rerank=false, order chunks by chunk_index, and check you have 0..total_chunks-1. If some are "
    "missing, say the text is partial.\n"
    "- Never summarize chunks from several filenames as if they were one document.\n"
    "- Namespace ids are case- and path-sensitive; get exact ids from `list_namespaces`.\n"
    "- Use `ingest_text` only when the user asks to save something."
)

_verifier: CognitoVerifier | None = None


def _env(name, default=""):
    return os.environ.get(name, default).strip()


def _get_verifier() -> CognitoVerifier:
    global _verifier
    if _verifier is None:
        _verifier = CognitoVerifier(_env("AWS_REGION", "us-east-1"), _env("MCP_USER_POOL_ID"),
                                    [_env("MCP_CLIENT_ID")])
    return _verifier


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _resp(status, body=None, *, headers=None, content_type="application/json"):
    h = {"Cache-Control": "no-store"}
    if body is not None:
        h["Content-Type"] = content_type
    h.update(headers or {})
    if body is None:
        text = ""
    elif isinstance(body, str):
        text = body
    else:
        text = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    return {"statusCode": status, "headers": h, "body": text, "isBase64Encoded": False}


def _headers(event) -> dict:
    return {str(k).lower(): v for k, v in (event.get("headers") or {}).items()}


def _body(event) -> str:
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    return raw


def _base_url(event) -> str:
    configured = _env("MCP_PUBLIC_BASE_URL").rstrip("/")
    if configured:
        return configured
    host = (event.get("requestContext") or {}).get("domainName") or _headers(event).get("host", "")
    return f"https://{host}"


def _issuer_metadata_url(base):
    return f"{base}/.well-known/oauth-protected-resource/mcp"


def _cognito_issuer():
    return f"https://cognito-idp.{_env('AWS_REGION', 'us-east-1')}.amazonaws.com/{_env('MCP_USER_POOL_ID')}"


def _facade() -> bool:
    return _env("MCP_AUTH_MODE", "facade").lower() != "cognito"


# ---------------------------------------------------------------------------
# OAuth discovery + registration
# ---------------------------------------------------------------------------

def protected_resource_metadata(base):
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base if _facade() else _cognito_issuer()],
        "scopes_supported": SCOPES,
        "bearer_methods_supported": ["header"],
        "resource_name": "Stache",
    }


def authorization_server_metadata(base):
    hosted = "https://" + _env("MCP_COGNITO_DOMAIN")
    return {
        "issuer": base,
        "authorization_endpoint": f"{hosted}/oauth2/authorize",
        "token_endpoint": f"{hosted}/oauth2/token",
        "revocation_endpoint": f"{hosted}/oauth2/revoke",
        "registration_endpoint": f"{base}/register",
        "scopes_supported": SCOPES,
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
    }


def _allowed_redirect(uri) -> bool:
    if not isinstance(uri, str):
        return False
    extra = {u.strip() for u in _env("MCP_ALLOWED_REDIRECTS").split(",") if u.strip()}
    if uri in CLAUDE_CALLBACKS or uri in extra:
        return True
    m = _LOOPBACK_RE.fullmatch(uri)
    return bool(m) and (m.group(2) is None or 1 <= int(m.group(2)) <= 65535)


class _TooLarge(Exception):
    pass


def _json_body(event):
    """Parse the request body as JSON; raises ValueError (bad JSON / too deep)
    or _TooLarge."""
    raw = _body(event)
    if len(raw) > MAX_BODY_BYTES:
        raise _TooLarge()
    try:
        return json.loads(raw)
    except RecursionError:
        raise ValueError("nesting too deep") from None


def register(event):
    """RFC 7591 shim: every client gets the one public Cognito client, but only
    for redirect URIs that client is allowed to use (Cognito re-checks them)."""
    try:
        req = _json_body(event) if _body(event) else {}
    except (ValueError, _TooLarge):
        return _resp(400, {"error": "invalid_client_metadata", "error_description": "body must be JSON"})
    if not isinstance(req, dict):
        return _resp(400, {"error": "invalid_client_metadata", "error_description": "body must be an object"})
    uris = req.get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        return _resp(400, {"error": "invalid_redirect_uri", "error_description": "redirect_uris is required"})
    bad = [u for u in uris if not _allowed_redirect(u)]
    if bad:
        logger.info("register: rejected redirect_uris %s", [str(u)[:200] for u in bad])
        return _resp(400, {"error": "invalid_redirect_uri",
                           "error_description": "redirect URI not allowed for this server"})
    requested = req.get("grant_types")
    requested = requested if isinstance(requested, list) else []
    grants = [g for g in requested if g in ("authorization_code", "refresh_token")] \
        or ["authorization_code", "refresh_token"]
    out = {
        "client_id": _env("MCP_CLIENT_ID"),
        "client_id_issued_at": int(time.time()),
        "client_name": str(req.get("client_name") or "MCP client")[:200],
        "redirect_uris": uris,
        "grant_types": grants,
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": " ".join(SCOPES),
    }
    logger.info("register: client_name=%r redirects=%d", out["client_name"], len(uris))
    return _resp(201, out)


# ---------------------------------------------------------------------------
# MCP JSON-RPC
# ---------------------------------------------------------------------------

def _rpc_result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _rpc_error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _unauthorized(base, error=None):
    challenge = f'Bearer resource_metadata="{_issuer_metadata_url(base)}", scope="{" ".join(SCOPES)}"'
    if error:
        challenge += f', error="{error}"'
    return _resp(401, {"error": error or "unauthorized"}, headers={"WWW-Authenticate": challenge})


def _origin_ok(headers) -> bool:
    origin = headers.get("origin")
    if not origin:
        return True
    allowed = {o.strip() for o in _env("MCP_ALLOWED_ORIGINS").split(",") if o.strip()}
    if origin in allowed:
        return True
    if _env("MCP_ORIGIN_MODE", "log").lower() == "enforce":
        logger.warning("origin rejected: %s", origin[:200])
        return False
    logger.info("origin not allow-listed (log mode): %s", origin[:200])
    return True


def _tool_error_text(exc: UpstreamError, claims: dict) -> str:
    if exc.status == 401:
        return "Stache rejected the sign-in. Reconnect the Stache connector to sign in again."
    if exc.status == 403:
        if not claims.get("custom:tenant_id") and _env("MCP_SIGNUP_URL"):
            return ("This Stache account doesn't have a workspace yet. Finish signing up at "
                    f"{_env('MCP_SIGNUP_URL')}, then reconnect the Stache connector.")
        return f"Not permitted: {exc.detail}"
    if exc.status == 404:
        return f"Not found: {exc.detail}"
    if exc.status == 429:
        return f"{exc.detail} (usage limit or rate limit; try again later)"
    if exc.status in (400, 409, 413, 422):
        return f"Stache refused the request: {exc.detail}"
    if exc.status == 504:
        return exc.detail if exc.detail != "timed out" else "Stache took too long to answer. Try again shortly."
    rid = f" (request id {exc.request_id})" if exc.request_id else ""
    return f"Stache had a server error{rid}. Try again shortly."


class _ReAuth(Exception):
    """Upstream said the token is no longer valid: answer HTTP 401 so the MCP
    client refreshes, instead of a tool error it would just show the user."""


def _call_tool(params, claims, token, mid):
    name = params.get("name")
    args = params.get("arguments")
    args = {} if args is None else args
    if not isinstance(name, str) or name not in TOOL_NAMES:
        return _rpc_error(mid, -32602, f"Unknown tool: {str(name)[:100]}")
    started = time.time()
    try:
        result = run_tool(name, args, base_url=_env("CORE_API_URL"), token=token)
        text, is_error = to_text(result), False
    except ToolInputError as exc:
        text, is_error = f"Invalid arguments: {exc}", True
    except UpstreamError as exc:
        logger.info("tool %s upstream %s", name, exc.status)
        if exc.status == 401:
            raise _ReAuth() from None
        text, is_error = _tool_error_text(exc, claims), True
    logger.info("tool %s done error=%s ms=%d tenant=%s", name, is_error,
                int((time.time() - started) * 1000), claims.get("custom:tenant_id", "-"))
    return _rpc_result(mid, {"content": [{"type": "text", "text": text}], "isError": is_error})


def handle_rpc(msg, claims, token):
    """One JSON-RPC message. Returns (status, response-or-None)."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return 400, _rpc_error(None, -32600, "Invalid Request")
    method = msg.get("method")
    if method is None:  # a response or error from the client: nothing to do
        return 202, None
    if "id" not in msg:  # notification
        return 202, None
    mid = msg["id"]
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return 200, _rpc_error(mid, -32602, "params must be an object")

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        return 200, _rpc_result(mid, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return 200, _rpc_result(mid, {})
    if method == "tools/list":
        return 200, _rpc_result(mid, {"tools": TOOLS})
    if method == "tools/call":
        return 200, _call_tool(params, claims, token, mid)
    return 200, _rpc_error(mid, -32601, f"Method not found: {method}")


def mcp_post(event, base):
    headers = _headers(event)
    if not _origin_ok(headers):
        return _resp(403, {"error": "origin not allowed"})

    auth = headers.get("authorization", "")
    if not auth.lower().startswith("bearer ") or not auth[7:].strip():
        return _unauthorized(base)
    token = auth[7:].strip()
    try:
        claims = _get_verifier().verify(token)
    except AuthError as exc:
        logger.info("auth rejected: %s", exc)
        return _unauthorized(base, "invalid_token")

    try:
        msg = _json_body(event)
    except _TooLarge:
        return _resp(413, _rpc_error(None, -32600, "Request too large"))
    except ValueError:
        return _resp(400, _rpc_error(None, -32700, "Parse error"))

    # Duplicate headers arrive comma-joined; take the first value. initialize
    # negotiates in its body, so the header is only enforced after it.
    version = (headers.get("mcp-protocol-version") or DEFAULT_HEADER_VERSION).split(",")[0].strip()
    is_initialize = isinstance(msg, dict) and msg.get("method") == "initialize"
    if version not in SUPPORTED_VERSIONS and not is_initialize:
        return _resp(400, f"Unsupported MCP-Protocol-Version: {version[:40]}", content_type="text/plain")
    if version not in SUPPORTED_VERSIONS:
        version = SUPPORTED_VERSIONS[0]
    if isinstance(msg, list):
        return _resp(400, _rpc_error(None, -32600, "Batch requests are not supported"))
    meta = (msg.get("params") or {}).get("_meta") if isinstance(msg, dict) and isinstance(msg.get("params"), dict) else None
    if isinstance(meta, dict) and "io.modelcontextprotocol/protocolVersion" in meta:
        return _resp(400, "This server speaks MCP 2025-11-25 and earlier; use initialize.",
                     content_type="text/plain")

    try:
        status, out = handle_rpc(msg, claims, token)
    except _ReAuth:
        return _unauthorized(base, "invalid_token")
    if out is None:
        return _resp(status)
    return _resp(status, out, headers={"MCP-Protocol-Version": version})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def handler(event, context):
    ctx = event.get("requestContext") or {}
    method = (ctx.get("http") or {}).get("method", "GET").upper()
    path = (event.get("rawPath") or "/").rstrip("/") or "/"
    base = _base_url(event)
    rid = getattr(context, "aws_request_id", None) or str(uuid.uuid4())
    logger.info("%s %s rid=%s", method, path, rid)

    try:
        if path == "/mcp":
            if method == "POST":
                return mcp_post(event, base)
            return _resp(405, {"error": "method not allowed"}, headers={"Allow": "POST"})

        if method == "GET" and path in ("/.well-known/oauth-protected-resource",
                                        "/.well-known/oauth-protected-resource/mcp"):
            return _resp(200, protected_resource_metadata(base))

        if _facade():
            if method == "GET" and path == "/.well-known/oauth-authorization-server":
                return _resp(200, authorization_server_metadata(base))
            if path == "/register" and method == "POST":
                return register(event)

        return _resp(404, {"error": "not found"})
    except Exception:  # never leak internals; log with request id
        logger.exception("unhandled error rid=%s", rid)
        return _resp(500, {"error": "internal error", "request_id": rid})
