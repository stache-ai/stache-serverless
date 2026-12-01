"""Cognito access-token verification for the remote MCP endpoint.

The core API's JWT authorizer re-verifies every forwarded token; this check
exists so the MCP endpoint can answer a bad or missing token with a proper
401 + WWW-Authenticate (which is what starts the MCP client's OAuth flow), and
so only tokens minted for the MCP connector client are accepted here.

Cognito auth-code access tokens carry ``client_id`` and no ``aud`` (verified on
the staging pool, 2026-12-01, with and without RFC 8707 ``resource``), so the
binding is ``client_id`` in the allowed set.
"""

from __future__ import annotations

import base64
import json
import threading
import time
import urllib.request

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa


class AuthError(Exception):
    """Token missing, malformed, or rejected. Message is safe to log (no token)."""


def _b64d(seg: str) -> bytes:
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


def _rsa_key(jwk: dict) -> rsa.RSAPublicKey:
    n = int.from_bytes(_b64d(jwk["n"]), "big")
    e = int.from_bytes(_b64d(jwk["e"]), "big")
    return rsa.RSAPublicNumbers(e, n).public_key()


class CognitoVerifier:
    #: Minimum seconds between JWKS refetches triggered by an unknown ``kid``
    #: (so a stream of garbage kids can't hammer Cognito).
    REFETCH_INTERVAL = 60

    #: A token this close to expiry is refused here (401 -> client refreshes)
    #: rather than forwarded and refused upstream mid-call, where it would
    #: surface as a tool error instead of a refresh.
    MIN_REMAINING = 30

    def __init__(self, region: str, user_pool_id: str, client_ids, *,
                 leeway: int = 60, fetch=None, clock=time.time):
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        self.client_ids = frozenset(c for c in client_ids if c)
        self.leeway = leeway
        self._fetch = fetch or self._fetch_jwks
        self._clock = clock
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._last_fetch = 0.0
        self._lock = threading.Lock()

    def _fetch_jwks(self) -> dict:
        with urllib.request.urlopen(self.issuer + "/.well-known/jwks.json", timeout=3) as r:
            return json.loads(r.read())

    def _key(self, kid: str) -> rsa.RSAPublicKey | None:
        key = self._keys.get(kid)
        if key is not None:
            return key
        with self._lock:
            if kid in self._keys:
                return self._keys[kid]
            now = self._clock()
            if self._keys and now - self._last_fetch < self.REFETCH_INTERVAL:
                return None
            try:
                jwks = self._fetch()
            except Exception as exc:  # network/JSON: treat as unverifiable
                raise AuthError(f"could not fetch signing keys: {type(exc).__name__}") from None
            self._last_fetch = now
            self._keys = {k["kid"]: _rsa_key(k) for k in jwks.get("keys", [])
                          if k.get("kty") == "RSA" and k.get("kid")}
            return self._keys.get(kid)

    def verify(self, token: str) -> dict:
        if not self.client_ids:
            raise AuthError("no MCP client configured")
        parts = token.split(".")
        if len(token) > 16_384 or len(parts) != 3:
            raise AuthError("malformed token")
        try:
            header = json.loads(_b64d(parts[0]))
            claims = json.loads(_b64d(parts[1]))
            signature = _b64d(parts[2])
        except (ValueError, TypeError, RecursionError):
            raise AuthError("malformed token") from None
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise AuthError("malformed token")
        if header.get("alg") != "RS256":
            raise AuthError("unsupported alg")
        key = self._key(str(header.get("kid", "")))
        if key is None:
            raise AuthError("unknown signing key")
        try:
            key.verify(signature, f"{parts[0]}.{parts[1]}".encode("ascii"),
                       padding.PKCS1v15(), hashes.SHA256())
        except (InvalidSignature, ValueError):
            raise AuthError("bad signature") from None

        now = self._clock()
        if claims.get("iss") != self.issuer:
            raise AuthError("wrong issuer")
        if claims.get("token_use") != "access":
            raise AuthError("not an access token")
        if claims.get("client_id") not in self.client_ids:
            raise AuthError("token was not issued to the MCP client")
        try:
            exp = float(claims["exp"])
        except (KeyError, TypeError, ValueError):
            raise AuthError("missing exp") from None
        if exp - now < self.MIN_REMAINING:
            raise AuthError("token expired or about to expire")
        iat = claims.get("iat")
        if isinstance(iat, (int, float)) and iat > now + self.leeway:
            raise AuthError("token issued in the future")
        return claims
