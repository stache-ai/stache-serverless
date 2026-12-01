"""MCP tools for the remote MCP endpoint, served by calling the core REST API
with the caller's own bearer token.

Every tool goes through the core API so tenant scoping, RBAC, quotas, rate
limits, metering and suspension apply exactly as they do for the web app.
Schemas follow stache-tools' MCP server; there is deliberately no
``delete_namespace`` (with ``delete_documents`` it hard-deletes, bypassing trash).

No retries: a 429 is a quota/rate answer, and re-sending a POST could ingest
twice. Upstream timeout stays under API Gateway's 30s integration limit.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request

UPSTREAM_TIMEOUT = float(os.environ.get("MCP_UPSTREAM_TIMEOUT", "22"))
MAX_RESULT_CHARS = 100_000
# Identifiers go into URL paths, so no dot-segments, empty segments or
# percent-escapes can reach the core API: document ids are a single segment;
# namespace ids are '/'-separated segments that each start alphanumeric.
_DOC_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_NS_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}(/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}){0,9}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: the bearer token must not travel to a Location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class ToolInputError(Exception):
    """Bad arguments: reported to the model as a tool error."""


class UpstreamError(Exception):
    def __init__(self, status: int, detail: str, request_id: str | None = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.request_id = request_id


def _ro(title):
    return {"title": title, "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}


def _rw(title, *, destructive=False, idempotent=False):
    return {"title": title, "readOnlyHint": False, "destructiveHint": destructive,
            "idempotentHint": idempotent, "openWorldHint": False}


TOOLS: list[dict] = [
    {
        "name": "search",
        "description": "Search the user's Stache knowledge base. This is the ONLY tool that returns "
                       "document text. Returns ranked chunks with metadata (filename, doc_id, "
                       "chunk_index, total_chunks, date, ...). Without a filter, results are a sample "
                       "across many documents. To read one document completely, pass "
                       "filter={\"doc_id\": ...} (or filename/date), top_k >= its total_chunks, "
                       "rerank=false, then order the chunks by chunk_index.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to search for", "maxLength": 10000},
                "namespace": {"type": "string", "description": "Optional namespace to search within", "maxLength": 200},
                "top_k": {"type": "integer", "description": "Number of results (default 10, max 50)",
                          "default": 10, "minimum": 1, "maximum": 50},
                "filter": {"type": "object", "description": "Exact-match metadata filter; keys AND together, "
                           "e.g. {\"doc_id\": \"...\"} or {\"filename\": \"notes.pdf\"}. Copy values "
                           "from earlier results."},
                "rerank": {"type": "boolean", "default": True,
                           "description": "Rerank for relevance (default true). Use false when reading "
                                          "one document in chunk order."},
            },
            "required": ["query"],
        },
        "annotations": _ro("Search Stache"),
    },
    {
        "name": "ingest_text",
        "description": "Save text (notes, summaries, documentation) into the user's Stache knowledge base.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text content to save"},
                "namespace": {"type": "string", "description": "Target namespace (default 'default')", "maxLength": 200},
                "metadata": {"type": "object", "description": "Optional metadata, e.g. {\"title\": \"...\", \"source\": \"...\"}"},
                "chunking_strategy": {"type": "string", "enum": ["recursive", "markdown", "semantic", "character"],
                                      "default": "recursive", "description": "How to split the text"},
            },
            "required": ["text"],
        },
        "annotations": _rw("Save text to Stache"),
    },
    {
        "name": "list_namespaces",
        "description": "List the namespaces (folders) in the user's knowledge base.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": _ro("List namespaces"),
    },
    {
        "name": "get_namespace",
        "description": "Get one namespace's details.",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "string", "description": "Namespace ID"}},
                        "required": ["id"]},
        "annotations": _ro("Get namespace"),
    },
    {
        "name": "create_namespace",
        "description": "Create a namespace (folder) for organizing documents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Namespace ID, e.g. 'mba/finance'"},
                "name": {"type": "string", "description": "Display name"},
                "description": {"type": "string", "description": "What belongs in this namespace"},
                "parent_id": {"type": "string", "description": "Optional parent namespace ID"},
            },
            "required": ["id", "name"],
        },
        "annotations": _rw("Create namespace"),
    },
    {
        "name": "update_namespace",
        "description": "Rename a namespace or change its description.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Namespace ID"},
                "name": {"type": "string", "description": "New display name"},
                "description": {"type": "string", "description": "New description"},
            },
            "required": ["id"],
        },
        "annotations": _rw("Update namespace", idempotent=True),
    },
    {
        "name": "list_documents",
        "description": "List documents, optionally in one namespace. Pass next_key from a previous "
                       "result to get the next page.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string", "description": "Optional namespace filter"},
                "limit": {"type": "integer", "description": "Max documents (default 50, max 100)",
                          "default": 50, "minimum": 1, "maximum": 100},
                "next_key": {"type": "string", "description": "Pagination key from a previous call's "
                             "next_key, passed back exactly as returned"},
            },
        },
        "annotations": _ro("List documents"),
    },
    {
        "name": "get_document",
        "description": "Get a document's metadata and AI summary by ID: title, total_chunks, summary. "
                       "It does NOT return the text; use search with filter={\"doc_id\": ...} for that.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "Document ID"},
                "namespace": {"type": "string", "description": "Namespace (default 'default')"},
            },
            "required": ["doc_id"],
        },
        "annotations": _ro("Get document"),
    },
    {
        "name": "update_document",
        "description": "Move a document to another namespace, rename it, or replace its custom metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "Document ID"},
                "namespace": {"type": "string", "description": "Current namespace (default 'default')"},
                "new_namespace": {"type": "string", "description": "Namespace to move it to"},
                "new_filename": {"type": "string", "description": "New filename"},
                "metadata": {"type": "object", "description": "Custom metadata to replace the existing metadata"},
            },
            "required": ["doc_id"],
        },
        "annotations": _rw("Update document", idempotent=True),
    },
    {
        "name": "delete_document",
        "description": "Move a document to the trash (it can be restored from the Stache app).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "Document ID"},
                "namespace": {"type": "string", "description": "Namespace (default 'default')"},
            },
            "required": ["doc_id"],
        },
        "annotations": _rw("Delete document", destructive=True, idempotent=True),
    },
]

TOOL_NAMES = frozenset(t["name"] for t in TOOLS)


# ---------------------------------------------------------------------------
# Upstream client
# ---------------------------------------------------------------------------

def _detail(body: bytes, status: int) -> str:
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        text = (body or b"").decode("utf-8", "replace").strip()
        return text[:500] or f"HTTP {status}"
    detail = data.get("detail", data.get("message", data.get("error"))) if isinstance(data, dict) else None
    if isinstance(detail, str) and detail:
        return detail[:500]
    if isinstance(detail, dict):
        msg = detail.get("message") or detail.get("detail")
        if isinstance(msg, str) and msg:
            return msg[:500]
    return f"HTTP {status}"


def call_api(base_url: str, token: str, method: str, path: str, *,
             params: dict | None = None, body: dict | None = None) -> dict:
    url = base_url.rstrip("/") + path
    if params:
        clean = {k: ("true" if v is True else "false" if v is False else v)
                 for k, v in params.items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        **({"Content-Type": "application/json"} if data is not None else {}),
        "User-Agent": "stache-remote-mcp/1",
    })
    try:
        with _OPENER.open(req, timeout=UPSTREAM_TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except (OSError, http.client.HTTPException):
            raw = b""
        if 300 <= exc.code < 400:
            raise UpstreamError(502, "unexpected redirect from the Stache API") from None
        raise UpstreamError(exc.code, _detail(raw, exc.code),
                            exc.headers.get("x-request-id") if exc.headers else None) from None
    except TimeoutError:
        raise UpstreamError(504, "timed out") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise UpstreamError(504, "timed out") from None
        raise UpstreamError(502, "could not reach the Stache API") from None
    except (OSError, http.client.HTTPException):
        raise UpstreamError(502, "connection to the Stache API failed") from None
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise UpstreamError(502, "unreadable response from the Stache API") from None
    return data if isinstance(data, dict) else {"result": data}


# ---------------------------------------------------------------------------
# Argument helpers
# ---------------------------------------------------------------------------

def _str(args, key, *, required=False, default=None, max_len=10_000):
    val = args.get(key, default)
    if val is None or (isinstance(val, str) and not val.strip()):
        if required:
            raise ToolInputError(f"'{key}' is required")
        return default
    if not isinstance(val, str):
        raise ToolInputError(f"'{key}' must be a string")
    val = val.strip()
    if len(val) > max_len:
        raise ToolInputError(f"'{key}' is too long (max {max_len} characters)")
    return val


def _doc_id(args, key="doc_id"):
    val = _str(args, key, required=True, max_len=128)
    if not _DOC_ID_RE.fullmatch(val):
        raise ToolInputError(f"'{key}' is not a valid document id")
    return val


def _ns(args, key, *, required=False, default=None):
    val = _str(args, key, required=required, default=default, max_len=1000)
    if val is not None and not _NS_ID_RE.fullmatch(val):
        raise ToolInputError(f"'{key}' is not a valid namespace id (letters, digits, '-', '_', '.', "
                             "'/'-separated parts)")
    return val


def _int(args, key, default, lo, hi):
    val = args.get(key, default)
    if isinstance(val, bool) or not isinstance(val, (int, float)) or \
            (isinstance(val, float) and (not math.isfinite(val) or not val.is_integer())):
        raise ToolInputError(f"'{key}' must be an integer")
    return max(lo, min(hi, int(val)))


def _obj(args, key):
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, dict):
        raise ToolInputError(f"'{key}' must be an object")
    return val


def _path_id(value: str) -> str:
    # Values are already validated (no dot-segments); quote defensively anyway.
    return urllib.parse.quote(value, safe="/")


# ---------------------------------------------------------------------------
# Tool implementations: each returns a JSON-able result for the model.
# ---------------------------------------------------------------------------

def run_tool(name: str, args: dict, *, base_url: str, token: str):
    if not isinstance(args, dict):
        raise ToolInputError("arguments must be an object")

    def api(method, path, **kw):
        return call_api(base_url, token, method, path, **kw)

    if name == "search":
        rerank = args.get("rerank", True)
        if not isinstance(rerank, bool):
            raise ToolInputError("'rerank' must be true or false")
        body = {"query": _str(args, "query", required=True), "top_k": _int(args, "top_k", 10, 1, 50),
                "rerank": rerank, "synthesize": False}
        ns = _ns(args, "namespace")
        if ns:
            body["namespace"] = ns
        flt = _obj(args, "filter")
        if flt:
            body["filter"] = flt
        return api("POST", "/api/query", body=body)

    if name == "ingest_text":
        body = {"text": _str(args, "text", required=True, max_len=10 * 1024 * 1024),
                "chunking_strategy": _str(args, "chunking_strategy", default="recursive")}
        if body["chunking_strategy"] not in ("recursive", "markdown", "semantic", "character"):
            raise ToolInputError("'chunking_strategy' must be recursive, markdown, semantic or character")
        ns = _ns(args, "namespace")
        if ns:
            body["namespace"] = ns
        md = _obj(args, "metadata")
        if md:
            body["metadata"] = md
        try:
            result = api("POST", "/api/capture", body=body)
        except UpstreamError as exc:
            if exc.status == 504:
                raise UpstreamError(504, "The save timed out before Stache confirmed it. It may still "
                                         "finish; check list_documents in a minute before retrying.") from None
            raise
        if isinstance(result, dict) and result.get("action") == "processing":
            result["note"] = "Accepted and still processing; it will appear in list_documents shortly."
        return result

    if name == "list_namespaces":
        return api("GET", "/api/namespaces", params={"include_children": True})

    if name == "get_namespace":
        return api("GET", "/api/namespaces/" + _path_id(_ns(args, "id", required=True)))

    if name == "create_namespace":
        body = {"id": _ns(args, "id", required=True), "name": _str(args, "name", required=True, max_len=200),
                "description": _str(args, "description", default="", max_len=2000)}
        parent = _ns(args, "parent_id")
        if parent:
            body["parent_id"] = parent
        return api("POST", "/api/namespaces", body=body)

    if name == "update_namespace":
        ns_id = _ns(args, "id", required=True)
        body = {}
        for key, max_len in (("name", 200), ("description", 2000)):
            val = _str(args, key, max_len=max_len)
            if val is not None:
                body[key] = val
        if not body:
            raise ToolInputError("give a new 'name' or 'description'")
        return api("PUT", "/api/namespaces/" + _path_id(ns_id), body=body)

    if name == "list_documents":
        params = {"limit": _int(args, "limit", 50, 1, 100)}
        ns = _ns(args, "namespace")
        if ns:
            params["namespace"] = ns
        nk = args.get("next_key")
        if isinstance(nk, dict):  # tolerate a model passing the decoded object back
            nk = json.dumps(nk, separators=(",", ":"))
        nk = _str({"next_key": nk}, "next_key", max_len=4000)
        if nk:
            params["next_key"] = nk
        return api("GET", "/api/documents", params=params)

    if name == "get_document":
        doc_id = _doc_id(args)
        return api("GET", "/api/documents/id/" + _path_id(doc_id),
                   params={"namespace": _ns(args, "namespace", default="default")})

    if name == "update_document":
        doc_id = _doc_id(args)
        updates = {}
        new_ns = _ns(args, "new_namespace")
        if new_ns:
            updates["namespace"] = new_ns
        new_fn = _str(args, "new_filename", max_len=500)
        if new_fn:
            updates["filename"] = new_fn
        md = _obj(args, "metadata")
        if md is not None:
            updates["metadata"] = md
        if not updates:
            raise ToolInputError("give at least one of new_namespace, new_filename, metadata")
        return api("PATCH", "/api/documents/" + _path_id(doc_id),
                   params={"current_namespace": _ns(args, "namespace", default="default")}, body=updates)

    if name == "delete_document":
        doc_id = _doc_id(args)
        return api("DELETE", "/api/documents/id/" + _path_id(doc_id),
                   params={"namespace": _ns(args, "namespace", default="default")})

    raise KeyError(name)


def to_text(result) -> str:
    text = json.dumps(result, ensure_ascii=False, indent=1, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "\n... (truncated)"
    return text
