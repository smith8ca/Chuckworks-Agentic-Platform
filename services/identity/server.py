"""Layer 2, Experience & Access: identity service (thin slice).

Issues signed bearer tokens for demo users (password grant) and for platform
services (client credentials). Every other service verifies these tokens.
Deepen later: replace with a real OIDC provider such as Keycloak.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from caplib import http, token  # noqa: E402

# Demo identities. Passwords are test values for local use only.
USERS = {
    "analyst.1": {"password": "demo", "role": "analyst", "entitlements": ["*"], "name": "Analyst One"},
    "analyst.2": {"password": "demo", "role": "analyst", "entitlements": ["*"], "name": "Analyst Two"},
    "approver.1": {"password": "demo", "role": "approver", "entitlements": ["*"], "name": "Approver One"},
    "contractor.1": {"password": "demo", "role": "analyst", "entitlements": ["knowledge-assistant"], "name": "Contractor One"},
    "admin.1": {"password": "demo", "role": "platform-admin", "entitlements": ["*"], "name": "Platform Admin"},
}
CLIENTS = {
    "control-plane": {"secret": os.environ.get("CAP_CLIENT_SECRET", "cap-dev-client-secret"), "role": "service", "entitlements": ["*"]},
    "scheduler": {"secret": os.environ.get("CAP_CLIENT_SECRET", "cap-dev-client-secret"), "role": "service", "entitlements": ["*"]},
    "knowledge": {"secret": os.environ.get("CAP_CLIENT_SECRET", "cap-dev-client-secret"), "role": "service", "entitlements": ["*"]},
}


def issue_token(req):
    b = req.json or {}
    if b.get("grant_type") == "client_credentials":
        c = CLIENTS.get(b.get("client_id"))
        if not c or c["secret"] != b.get("client_secret"):
            raise http.HTTPError(401, "invalid client")
        claims = {"sub": b["client_id"], "role": c["role"], "entitlements": c["entitlements"], "kind": "service"}
    else:
        u = USERS.get(b.get("username"))
        if not u or u["password"] != b.get("password"):
            raise http.HTTPError(401, "invalid username or password")
        claims = {"sub": b["username"], "role": u["role"], "entitlements": u["entitlements"], "name": u["name"], "kind": "user"}
    return {"access_token": token.issue(claims), "token_type": "Bearer", "expires_in": 3600, "claims": claims}


def users(req):
    return {u: {k: v for k, v in d.items() if k != "password"} for u, d in USERS.items()}


def introspect(req):
    try:
        return {"active": True, **token.verify(req.bearer() or "")}
    except token.TokenError as e:
        return {"active": False, "reason": str(e)}


if __name__ == "__main__":
    http.serve("cap-identity", int(os.environ.get("PORT", 8101)), {
        ("POST", "/token"): issue_token,
        ("GET", "/users"): users,
        ("GET", "/introspect"): introspect,
        ("GET", "/health"): lambda r: {"status": "ok", "service": "identity", "users": len(USERS)},
    })
