"""Unit tests for the remote MCP Lambda (src/mcp_server). No network, no AWS.

Run: python3 -m pytest tests/mcp_server -q
"""

import base64
import json
import sys
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "mcp_server"))

import handler  # noqa: E402
import mcp_auth  # noqa: E402
import mcp_tools  # noqa: E402

REGION, POOL, CLIENT = "us-east-1", "us-east-1_TestPool", "mcpclient123"
ISS = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwks(key=KEY, kid="k1"):
    nums = key.public_key().public_numbers()
    return {"keys": [{"kty": "RSA", "kid": kid, "alg": "RS256", "use": "sig",
                      "n": _b64(nums.n.to_bytes((nums.n.bit_length() + 7) // 8, "big")),
                      "e": _b64(nums.e.to_bytes(3, "big"))}]}


def make_token(key=KEY, kid="k1", alg="RS256", **overrides):
    now = int(time.time())
    claims = {"iss": ISS, "token_use": "access", "client_id": CLIENT, "sub": "user-1",
              "exp": now + 3600, "iat": now, "custom:tenant_id": "t-abc123", "custom:role": "admin"}
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    h = _b64(json.dumps({"alg": alg, "kid": kid}).encode())
    p = _b64(json.dumps(claims).encode())
    sig = key.sign(f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{h}.{p}.{_b64(sig)}"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in {"AWS_REGION": REGION, "MCP_USER_POOL_ID": POOL, "MCP_CLIENT_ID": CLIENT,
                 "MCP_COGNITO_DOMAIN": "auth.example.com", "CORE_API_URL": "https://core.example.com/Prod/",
                 "MCP_PUBLIC_BASE_URL": "", "MCP_AUTH_MODE": "facade", "MCP_ALLOWED_ORIGINS": "",
                 "MCP_ORIGIN_MODE": "log", "MCP_SIGNUP_URL": "https://account.example.com",
                 "MCP_ALLOWED_REDIRECTS": ""}.items():
        monkeypatch.setenv(k, v)
    handler._verifier = mcp_auth.CognitoVerifier(REGION, POOL, [CLIENT], fetch=lambda: _jwks())
    yield
    handler._verifier = None


def ev(method, path, body=None, headers=None, host="abc.execute-api.us-east-1.amazonaws.com"):
    return {"rawPath": path, "headers": headers or {},
            "requestContext": {"http": {"method": method}, "domainName": host},
            "body": json.dumps(body) if isinstance(body, (dict, list)) else body, "isBase64Encoded": False}


def rpc(method, params=None, mid=1, token=None, headers=None):
    h = {"authorization": f"Bearer {token or make_token()}", "content-type": "application/json"}
    h.update(headers or {})
    msg = {"jsonrpc": "2.0", "method": method, "id": mid}
    if params is not None:
        msg["params"] = params
    return handler.handler(ev("POST", "/mcp", msg, h), None)


def body(resp):
    return json.loads(resp["body"]) if resp["body"] else None


# --- token verification -----------------------------------------------------

class TestVerifier:
    def v(self, **kw):
        return mcp_auth.CognitoVerifier(REGION, POOL, [CLIENT], fetch=lambda: _jwks(), **kw)

    def test_valid(self):
        assert self.v().verify(make_token())["custom:tenant_id"] == "t-abc123"

    @pytest.mark.parametrize("override,msg", [
        ({"client_id": "webclient"}, "not issued to the MCP client"),
        ({"token_use": "id"}, "not an access token"),
        ({"iss": "https://evil.example.com"}, "wrong issuer"),
        ({"exp": int(time.time()) - 3600}, "expired"),
        ({"exp": int(time.time()) - 30}, "expired"),
        ({"exp": int(time.time()) + 10}, "about to expire"),
        ({"exp": None}, "missing exp"),
    ])
    def test_claim_rejections(self, override, msg):
        with pytest.raises(mcp_auth.AuthError, match=msg):
            self.v().verify(make_token(**override))

    def test_wrong_key(self):
        with pytest.raises(mcp_auth.AuthError, match="bad signature"):
            self.v().verify(make_token(key=OTHER_KEY))

    def test_alg_none_rejected(self):
        with pytest.raises(mcp_auth.AuthError, match="unsupported alg"):
            self.v().verify(make_token(alg="none"))

    def test_garbage(self):
        for t in ("", "a.b", "a.b.c", "....."):
            with pytest.raises(mcp_auth.AuthError):
                self.v().verify(t)

    def test_unknown_kid_refetch_rate_limited(self):
        calls = []
        v = mcp_auth.CognitoVerifier(REGION, POOL, [CLIENT], fetch=lambda: calls.append(1) or _jwks())
        v.verify(make_token())
        for _ in range(5):
            with pytest.raises(mcp_auth.AuthError, match="unknown signing key"):
                v.verify(make_token(kid="nope"))
        assert len(calls) == 1

    def test_jwks_fetch_failure(self):
        def boom():
            raise OSError("down")
        with pytest.raises(mcp_auth.AuthError, match="could not fetch"):
            mcp_auth.CognitoVerifier(REGION, POOL, [CLIENT], fetch=boom).verify(make_token())


# --- discovery + registration ---------------------------------------------

class TestDiscovery:
    def test_protected_resource_both_paths(self):
        for p in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            r = handler.handler(ev("GET", p), None)
            assert r["statusCode"] == 200
            b = body(r)
            assert b["resource"] == "https://abc.execute-api.us-east-1.amazonaws.com/mcp"
            assert b["authorization_servers"] == ["https://abc.execute-api.us-east-1.amazonaws.com"]

    def test_public_base_url_override(self, monkeypatch):
        monkeypatch.setenv("MCP_PUBLIC_BASE_URL", "https://mcp.example.com/")
        b = body(handler.handler(ev("GET", "/.well-known/oauth-protected-resource"), None))
        assert b["resource"] == "https://mcp.example.com/mcp"

    def test_as_metadata(self):
        b = body(handler.handler(ev("GET", "/.well-known/oauth-authorization-server"), None))
        assert b["issuer"] == "https://abc.execute-api.us-east-1.amazonaws.com"
        assert b["authorization_endpoint"] == "https://auth.example.com/oauth2/authorize"
        assert b["token_endpoint"] == "https://auth.example.com/oauth2/token"
        assert b["registration_endpoint"].endswith("/register")
        assert b["code_challenge_methods_supported"] == ["S256"]
        assert b["token_endpoint_auth_methods_supported"] == ["none"]

    def test_cognito_mode(self, monkeypatch):
        monkeypatch.setenv("MCP_AUTH_MODE", "cognito")
        b = body(handler.handler(ev("GET", "/.well-known/oauth-protected-resource"), None))
        assert b["authorization_servers"] == [ISS]
        assert handler.handler(ev("GET", "/.well-known/oauth-authorization-server"), None)["statusCode"] == 404
        assert handler.handler(ev("POST", "/register", {"redirect_uris": ["http://localhost/callback"]}), None)["statusCode"] == 404

    @pytest.mark.parametrize("uri", ["https://claude.ai/api/mcp/auth_callback",
                                     "http://localhost:53412/callback", "http://127.0.0.1/callback"])
    def test_register_allowed(self, uri):
        r = handler.handler(ev("POST", "/register", {"redirect_uris": [uri], "client_name": "Claude Code",
                                                     "token_endpoint_auth_method": "client_secret_post"}), None)
        assert r["statusCode"] == 201
        b = body(r)
        assert b["client_id"] == CLIENT and "client_secret" not in b
        assert b["token_endpoint_auth_method"] == "none"

    @pytest.mark.parametrize("uri", ["https://evil.example.com/cb", "http://localhost.evil.com/callback",
                                     "http://localhost:80/other", "https://claude.ai/api/mcp/auth_callback?x=1"])
    def test_register_rejected(self, uri):
        r = handler.handler(ev("POST", "/register", {"redirect_uris": ["http://localhost/callback", uri]}), None)
        assert r["statusCode"] == 400 and body(r)["error"] == "invalid_redirect_uri"

    @pytest.mark.parametrize("uri", ["http://localhost:1/callback\n", "http://localhost:99999/callback",
                                     "http://localhost:0/callback", "http://localhost:1@evil.com/callback"])
    def test_register_rejects_loopback_tricks(self, uri):
        assert handler.handler(ev("POST", "/register", {"redirect_uris": [uri]}), None)["statusCode"] == 400

    def test_register_odd_grant_types(self):
        r = handler.handler(ev("POST", "/register", {"redirect_uris": ["http://localhost/callback"],
                                                     "grant_types": 5}), None)
        assert r["statusCode"] == 201 and body(r)["grant_types"] == ["authorization_code", "refresh_token"]

    def test_register_deep_nesting(self):
        assert handler.handler(ev("POST", "/register", "[" * 200000), None)["statusCode"] == 400

    def test_openid_configuration_not_served(self):
        assert handler.handler(ev("GET", "/.well-known/openid-configuration"), None)["statusCode"] == 404

    def test_register_bad_body(self):
        assert handler.handler(ev("POST", "/register", "not json"), None)["statusCode"] == 400
        assert handler.handler(ev("POST", "/register", {}), None)["statusCode"] == 400


# --- MCP transport ----------------------------------------------------------

class TestTransport:
    def test_no_token_401_with_resource_metadata(self):
        r = handler.handler(ev("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize"}), None)
        assert r["statusCode"] == 401
        www = r["headers"]["WWW-Authenticate"]
        assert 'resource_metadata="https://abc.execute-api.us-east-1.amazonaws.com/.well-known/oauth-protected-resource/mcp"' in www
        assert "invalid_token" not in www

    def test_bad_token_401_invalid_token(self):
        r = rpc("initialize", {}, token=make_token(client_id="webclient"))
        assert r["statusCode"] == 401 and 'error="invalid_token"' in r["headers"]["WWW-Authenticate"]

    def test_initialize_negotiates(self):
        b = body(rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}))
        assert b["result"]["protocolVersion"] == "2025-06-18"
        assert b["result"]["capabilities"] == {"tools": {"listChanged": False}}
        b = body(rpc("initialize", {"protocolVersion": "2099-01-01"}))
        assert b["result"]["protocolVersion"] == "2025-11-25"

    def test_unsupported_header_version_400(self):
        r = rpc("tools/list", headers={"mcp-protocol-version": "2026-07-28"})
        assert r["statusCode"] == 400 and r["headers"]["Content-Type"] == "text/plain"

    def test_modern_meta_400(self):
        r = rpc("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}})
        assert r["statusCode"] == 400

    def test_duplicate_version_header(self):
        assert rpc("ping", headers={"mcp-protocol-version": "2025-06-18,2025-06-18"})["statusCode"] == 200

    def test_initialize_exempt_from_version_header(self):
        r = rpc("initialize", {"protocolVersion": "2025-06-18"}, headers={"mcp-protocol-version": "2026-06-01"})
        assert r["statusCode"] == 200 and body(r)["result"]["protocolVersion"] == "2025-06-18"

    def test_deep_nesting_and_huge_body(self):
        h = {"authorization": f"Bearer {make_token()}"}
        assert handler.handler(ev("POST", "/mcp", "[" * 200000, h), None)["statusCode"] == 400
        assert handler.handler(ev("POST", "/mcp", "x" * 1_100_000, h), None)["statusCode"] == 413

    def test_nested_jwt_segment_is_401(self):
        bad = _b64(b"[" * 5000) + "." + _b64(b"{}") + ".sig"
        assert rpc("ping", token=bad)["statusCode"] == 401

    def test_notification_202(self):
        h = {"authorization": f"Bearer {make_token()}"}
        r = handler.handler(ev("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, h), None)
        assert r["statusCode"] == 202 and r["body"] == ""

    def test_batch_and_parse_errors(self):
        h = {"authorization": f"Bearer {make_token()}"}
        assert handler.handler(ev("POST", "/mcp", [{"jsonrpc": "2.0"}], h), None)["statusCode"] == 400
        r = handler.handler(ev("POST", "/mcp", "{nope", h), None)
        assert r["statusCode"] == 400 and body(r)["error"]["code"] == -32700

    def test_get_and_delete_405(self):
        for m in ("GET", "DELETE"):
            r = handler.handler(ev(m, "/mcp"), None)
            assert r["statusCode"] == 405 and r["headers"]["Allow"] == "POST"

    def test_origin_enforce(self, monkeypatch):
        monkeypatch.setenv("MCP_ORIGIN_MODE", "enforce")
        monkeypatch.setenv("MCP_ALLOWED_ORIGINS", "https://claude.ai")
        assert rpc("ping", headers={"origin": "https://evil.example.com"})["statusCode"] == 403
        assert rpc("ping", headers={"origin": "https://claude.ai"})["statusCode"] == 200
        assert rpc("ping")["statusCode"] == 200  # no Origin header is fine

    def test_origin_log_mode_allows(self):
        assert rpc("ping", headers={"origin": "https://evil.example.com"})["statusCode"] == 200

    def test_tools_list_has_no_delete_namespace(self):
        names = {t["name"] for t in body(rpc("tools/list"))["result"]["tools"]}
        assert "search" in names and "delete_namespace" not in names

    def test_unknown_method_and_tool(self):
        assert body(rpc("resources/list"))["error"]["code"] == -32601
        assert body(rpc("tools/call", {"name": "delete_namespace", "arguments": {"id": "x"}}))["error"]["code"] == -32602

    def test_unknown_path_404(self):
        assert handler.handler(ev("GET", "/nope"), None)["statusCode"] == 404


# --- tool calls -------------------------------------------------------------

class TestTools:
    @pytest.fixture
    def upstream(self, monkeypatch):
        calls = []

        def fake(base_url, token, method, path, params=None, body=None):
            calls.append({"base": base_url, "token": token, "method": method, "path": path,
                          "params": params, "body": body})
            if isinstance(fake.result, Exception):
                raise fake.result
            return fake.result
        fake.result = {"ok": True}
        monkeypatch.setattr(mcp_tools, "call_api", fake)
        fake.calls = calls
        return fake

    def call(self, name, args, token=None):
        return body(rpc("tools/call", {"name": name, "arguments": args}, token=token))["result"]

    def test_search_forwards_caller_token(self, upstream):
        tok = make_token()
        res = self.call("search", {"query": "pricing", "namespace": "mba/finance", "top_k": 99}, token=tok)
        assert res["isError"] is False
        c = upstream.calls[0]
        assert c["token"] == tok and c["method"] == "POST" and c["path"] == "/api/query"
        assert c["body"] == {"query": "pricing", "top_k": 50, "rerank": True, "synthesize": False,
                             "namespace": "mba/finance"}

    def test_search_rerank_false(self, upstream):
        self.call("search", {"query": "q", "filter": {"doc_id": "d1"}, "rerank": False, "top_k": 50})
        assert upstream.calls[0]["body"]["rerank"] is False
        assert self.call("search", {"query": "q", "rerank": "no"})["isError"] is True

    def test_list_documents_next_key_string_or_object(self, upstream):
        self.call("list_documents", {"next_key": '{"PK":"a"}'})
        self.call("list_documents", {"next_key": {"PK": "a"}})
        assert upstream.calls[0]["params"]["next_key"] == '{"PK":"a"}'
        assert upstream.calls[1]["params"]["next_key"] == '{"PK":"a"}'

    def test_missing_required_arg(self, upstream):
        res = self.call("search", {})
        assert res["isError"] is True and "'query' is required" in res["content"][0]["text"]
        assert not upstream.calls

    @pytest.mark.parametrize("tool,args", [
        ("get_document", {"doc_id": "../../admin"}),
        ("delete_document", {"doc_id": "x/../../../namespaces/victim"}),
        ("delete_document", {"doc_id": "a/b"}),
        ("get_document", {"doc_id": "ab c"}),
        ("get_document", {"doc_id": "d1", "namespace": "a/../b"}),
        ("get_namespace", {"id": ".."}),
        ("get_namespace", {"id": "a//b"}),
        ("get_namespace", {"id": "/a"}),
        ("get_namespace", {"id": "a/"}),
        ("get_namespace", {"id": "a/./b"}),
        ("get_namespace", {"id": "a%2F..%2Fb"}),
        ("update_namespace", {"id": "../../documents", "name": "x"}),
        ("update_document", {"doc_id": "d1", "new_namespace": "x/../y"}),
    ])
    def test_path_traversal_rejected(self, upstream, tool, args):
        res = self.call(tool, args)
        assert res["isError"] is True and not upstream.calls

    def test_upstream_401_becomes_http_401(self, upstream):
        upstream.result = mcp_tools.UpstreamError(401, "expired")
        r = rpc("tools/call", {"name": "list_namespaces", "arguments": {}})
        assert r["statusCode"] == 401 and 'error="invalid_token"' in r["headers"]["WWW-Authenticate"]

    @pytest.mark.parametrize("val", [1e999, float("nan"), 2.5, "5", True])
    def test_bad_top_k(self, upstream, val):
        assert self.call("search", {"query": "q", "top_k": val})["isError"] is True

    def test_non_string_tool_name(self, upstream):
        assert body(rpc("tools/call", {"name": [], "arguments": {}}))["error"]["code"] == -32602

    def test_namespace_path_encoding(self, upstream):
        self.call("get_namespace", {"id": "mba/finance 2"})
        # space is not allowed by the id rule -> rejected before any call
        assert not upstream.calls
        self.call("get_namespace", {"id": "mba/finance"})
        assert upstream.calls[0]["path"] == "/api/namespaces/mba/finance"

    def test_update_document_mapping(self, upstream):
        self.call("update_document", {"doc_id": "d1", "new_namespace": "x", "new_filename": "a.md"})
        c = upstream.calls[0]
        assert c["method"] == "PATCH" and c["path"] == "/api/documents/d1"
        assert c["params"] == {"current_namespace": "default"}
        assert c["body"] == {"namespace": "x", "filename": "a.md"}

    def test_update_document_requires_change(self, upstream):
        assert self.call("update_document", {"doc_id": "d1"})["isError"] is True

    def test_delete_document_is_soft_route(self, upstream):
        self.call("delete_document", {"doc_id": "d1", "namespace": "notes"})
        c = upstream.calls[0]
        assert (c["method"], c["path"], c["params"]) == ("DELETE", "/api/documents/id/d1", {"namespace": "notes"})

    def test_ingest_processing_note(self, upstream):
        upstream.result = {"success": True, "action": "processing", "doc_id": None}
        res = self.call("ingest_text", {"text": "hello"})
        assert res["isError"] is False and "still processing" in res["content"][0]["text"]

    def test_ingest_timeout_message(self, upstream):
        upstream.result = mcp_tools.UpstreamError(504, "timed out")
        res = self.call("ingest_text", {"text": "hello"})
        assert res["isError"] is True and "check list_documents" in res["content"][0]["text"]

    @pytest.mark.parametrize("status,detail,expect", [
        (403, "Forbidden", "Not permitted: Forbidden"),
        (404, "Document not found", "Not found: Document not found"),
        (429, "Monthly query limit reached.", "Monthly query limit reached. (usage limit"),
        (413, "too big", "refused the request: too big"),
        (500, "boom", "server error"),
    ])
    def test_error_mapping(self, upstream, status, detail, expect):
        upstream.result = mcp_tools.UpstreamError(status, detail, "req-9")
        res = self.call("list_namespaces", {})
        assert res["isError"] is True and expect in res["content"][0]["text"]
        if status == 500:
            assert "boom" not in res["content"][0]["text"] and "req-9" in res["content"][0]["text"]

    def test_403_without_workspace_points_to_signup(self, upstream):
        upstream.result = mcp_tools.UpstreamError(403, "no tenant")
        res = self.call("list_namespaces", {}, token=make_token(**{"custom:tenant_id": None}))
        assert "Finish signing up at https://account.example.com" in res["content"][0]["text"]


# --- upstream client error parsing -----------------------------------------

def test_detail_parsing():
    assert mcp_tools._detail(b'{"detail": "Monthly query limit reached."}', 429) == "Monthly query limit reached."
    assert mcp_tools._detail(b'{"detail": {"message": "nope"}}', 403) == "nope"
    assert mcp_tools._detail(b'<html>bad gateway</html>', 502) == "<html>bad gateway</html>"
    assert mcp_tools._detail(b"", 500) == "HTTP 500"


# --- upstream client hardening (real HTTP against a local server) -----------

def test_call_api_no_redirect_and_bad_bodies():
    import http.server
    import threading

    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path.startswith("/redirect"):
                self.send_response(302); self.send_header("Location", "/landing"); self.end_headers()
            elif self.path.startswith("/notjson"):
                self.send_response(200); self.end_headers(); self.wfile.write(b"<html>")
            elif self.path.startswith("/list"):
                self.send_response(200); self.end_headers(); self.wfile.write(b"[1,2]")
            elif self.path.startswith("/drop"):
                self.connection.close()
            else:
                self.send_response(200); self.end_headers(); self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with pytest.raises(mcp_tools.UpstreamError) as e:
            mcp_tools.call_api(base, "SECRET", "GET", "/redirect")
        assert e.value.status == 502
        assert all(p != "/landing" for p, _ in seen)  # token never followed the redirect
        with pytest.raises(mcp_tools.UpstreamError) as e:
            mcp_tools.call_api(base, "SECRET", "GET", "/notjson")
        assert e.value.status == 502
        assert mcp_tools.call_api(base, "SECRET", "GET", "/list") == {"result": [1, 2]}
        with pytest.raises(mcp_tools.UpstreamError) as e:
            mcp_tools.call_api(base, "SECRET", "GET", "/drop")
        assert e.value.status == 502
    finally:
        srv.shutdown()
