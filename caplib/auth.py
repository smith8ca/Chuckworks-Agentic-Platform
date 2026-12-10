"""Shared helpers for verifying callers and getting a service token."""
import os
import threading
import time

from . import http, token

_svc = {"token": None, "exp": 0}
_lock = threading.Lock()


def require(req, roles=None):
    """Verify the caller's bearer token; optionally require one of the roles."""
    tok = req.bearer()
    if not tok:
        raise http.HTTPError(401, "missing bearer token", "denied")
    try:
        claims = token.verify(tok)
    except token.TokenError as e:
        raise http.HTTPError(401, str(e), "denied")
    if roles and claims.get("role") not in roles:
        raise http.HTTPError(403, f"role '{claims.get('role')}' may not do this", "denied")
    return claims


def service_token(client_id):
    """Client-credentials token for service-to-service calls, cached until near expiry."""
    with _lock:
        if _svc["token"] and _svc["exp"] > time.time() + 60:
            return _svc["token"]
        url = http.env_url("CAP_IDENTITY_URL", "http://127.0.0.1:8101")
        r = http.call("POST", url + "/token", {"grant_type": "client_credentials", "client_id": client_id,
                                               "client_secret": os.environ.get("CAP_CLIENT_SECRET", "cap-dev-client-secret")},
                      span_name="identity client_credentials")
        _svc.update(token=r["access_token"], exp=time.time() + r["expires_in"])
        return _svc["token"]
