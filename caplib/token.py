"""Signed bearer tokens (JWT, HS256), standard library only.

The thin slice's identity service issues these; every other service verifies
them. Deepening the Experience & Access layer swaps this for a real OIDC
provider (for example Keycloak) with RS256 keys published via JWKS.
"""
import base64
import hashlib
import hmac
import json
import os
import time

SECRET = os.environ.get("CAP_TOKEN_SECRET", "cap-local-dev-secret-change-me").encode()
ISSUER = "cap-identity"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue(claims: dict, ttl=3600) -> str:
    now = int(time.time())
    body = {"iss": ISSUER, "iat": now, "exp": now + ttl, **claims}
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(json.dumps(body).encode())
    sig = _b64(hmac.new(SECRET, f"{head}.{payload}".encode(), hashlib.sha256).digest())
    return f"{head}.{payload}.{sig}"


class TokenError(Exception):
    pass


def verify(tok: str) -> dict:
    try:
        head, payload, sig = tok.split(".")
    except (AttributeError, ValueError):
        raise TokenError("malformed token")
    want = _b64(hmac.new(SECRET, f"{head}.{payload}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(want, sig):
        raise TokenError("bad signature")
    claims = json.loads(_unb64(payload))
    if claims.get("iss") != ISSUER:
        raise TokenError("wrong issuer")
    if claims.get("exp", 0) < time.time():
        raise TokenError("token expired")
    return claims
