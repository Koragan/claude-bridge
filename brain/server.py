"""
The public-facing side of claude-bridge: OAuth 2.1 + PKCE authorization
server and the MCP endpoint, merged into one ASGI app so there's no
reverse proxy to configure -- just point your tunnel/proxy of choice at
this one port.

Not a general-purpose IdP -- there is exactly one real user (you), gated
by a password generated on first boot (see entrypoint.sh) and stored in
the shared /data volume.

Endpoints:
  GET  /.well-known/oauth-authorization-server   (metadata discovery)
  GET  /.well-known/oauth-protected-resource      (resource metadata)
  POST /register                                  (dynamic client registration)
  GET  /authorize                                  (login form)
  POST /authorize                                  (verify password, issue code)
  POST /token                                       (exchange code -> JWT)
  *    /mcp                                         (the MCP endpoint itself)
"""
import base64
import hashlib
import json
import os
import secrets
import socket
import time
import uuid
from typing import Optional
from urllib.parse import urlencode, parse_qs, urlparse

import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse, HTMLResponse, RedirectResponse
from starlette.routing import Route, Mount
from starlette.requests import Request

CONFIG_PATH = os.environ.get("CLAUDE_BRIDGE_OAUTH_CONFIG_PATH", "/data/oauth_config.json")
SOCK_PATH = os.environ.get("CLAUDE_BRIDGE_SOCK_PATH", "/data/agent.sock")
PORT = int(os.environ.get("PORT", "8000"))

# The externally-reachable URL this whole thing is served at, e.g.
# https://mcp.example.com -- set this to whatever hostname your reverse
# proxy/tunnel puts in front of this container. No path suffix.
PUBLIC_URL = os.environ.get("CLAUDE_BRIDGE_PUBLIC_URL", f"http://localhost:{PORT}").rstrip("/")
_public_host = urlparse(PUBLIC_URL).netloc or f"localhost:{PORT}"

ISSUER = PUBLIC_URL
RESOURCE = PUBLIC_URL

# In-memory stores are fine here -- codes are short-lived, clients are few,
# and a restart just means users re-auth once.
_clients = {}
_auth_codes = {}   # code -> {client_id, redirect_uri, code_challenge, scope, expires_at}


def _load_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)


def _jwt_secret():
    return _load_config()["jwt_secret"]


def _login_password():
    return _load_config()["login_password"]


# ---------------------------------------------------------------- OAuth ----

async def protected_resource_metadata(request: Request):
    return JSONResponse({
        "resource": RESOURCE,
        "authorization_servers": [ISSUER],
        "scopes_supported": ["bridge:full"],
        "bearer_methods_supported": ["header"],
    })


async def authorization_server_metadata(request: Request):
    return JSONResponse({
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "registration_endpoint": f"{ISSUER}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["bridge:full"],
    })


async def register_client(request: Request):
    body = await request.json()
    client_id = f"client_{uuid.uuid4().hex[:16]}"
    _clients[client_id] = {
        "redirect_uris": body.get("redirect_uris", []),
        "client_name": body.get("client_name", "unknown"),
    }
    return JSONResponse({
        "client_id": client_id,
        "redirect_uris": body.get("redirect_uris", []),
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }, status_code=201)


LOGIN_FORM = """
<html><body style="font-family: sans-serif; max-width: 400px; margin: 80px auto;">
<h2>claude-bridge access</h2>
<form method="POST">
<input type="hidden" name="client_id" value="{client_id}">
<input type="hidden" name="redirect_uri" value="{redirect_uri}">
<input type="hidden" name="state" value="{state}">
<input type="hidden" name="code_challenge" value="{code_challenge}">
<input type="hidden" name="code_challenge_method" value="{code_challenge_method}">
<input type="password" name="password" placeholder="password" style="width:100%;padding:8px;margin-bottom:8px;" autofocus>
<button type="submit" style="width:100%;padding:8px;">Authorize</button>
</form>
{error}
</body></html>
"""


async def authorize_get(request: Request):
    q = request.query_params
    return HTMLResponse(LOGIN_FORM.format(
        client_id=q.get("client_id", ""),
        redirect_uri=q.get("redirect_uri", ""),
        state=q.get("state", ""),
        code_challenge=q.get("code_challenge", ""),
        code_challenge_method=q.get("code_challenge_method", "S256"),
        error="",
    ))


async def authorize_post(request: Request):
    form = await request.form()
    password = form.get("password", "")
    client_id = form.get("client_id")
    redirect_uri = form.get("redirect_uri")
    state = form.get("state")
    code_challenge = form.get("code_challenge")
    code_challenge_method = form.get("code_challenge_method", "S256")

    if not secrets.compare_digest(password, _login_password()):
        return HTMLResponse(LOGIN_FORM.format(
            client_id=client_id or "", redirect_uri=redirect_uri or "",
            state=state or "", code_challenge=code_challenge or "",
            code_challenge_method=code_challenge_method,
            error="<p style='color:red'>wrong password</p>",
        ), status_code=401)

    code = secrets.token_urlsafe(32)
    _auth_codes[code] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        "expires_at": time.time() + 120,
    }
    params = {"code": code}
    if state:
        params["state"] = state
    return RedirectResponse(f"{redirect_uri}?{urlencode(params)}", status_code=302)


def _verify_pkce(code_verifier: str, code_challenge: str) -> bool:
    digest = hashlib.sha256(code_verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return secrets.compare_digest(computed, code_challenge)


async def token(request: Request):
    form = await request.form()
    grant_type = form.get("grant_type")

    if grant_type == "authorization_code":
        code = form.get("code")
        code_verifier = form.get("code_verifier", "")
        entry = _auth_codes.pop(code, None)
        if not entry or time.time() > entry["expires_at"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        if not _verify_pkce(code_verifier, entry["code_challenge"]):
            return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)

        now = int(time.time())
        access_token = jwt.encode({
            "iss": ISSUER, "aud": RESOURCE, "sub": "user",
            "scope": "bridge:full", "iat": now, "exp": now + 3600,
        }, _jwt_secret(), algorithm="HS256")
        refresh_token = jwt.encode({
            "iss": ISSUER, "sub": "user", "type": "refresh", "iat": now, "exp": now + 30 * 86400,
        }, _jwt_secret(), algorithm="HS256")
        return JSONResponse({
            "access_token": access_token, "token_type": "bearer",
            "expires_in": 3600, "refresh_token": refresh_token, "scope": "bridge:full",
        })

    elif grant_type == "refresh_token":
        refresh_token = form.get("refresh_token")
        try:
            payload = jwt.decode(refresh_token, _jwt_secret(), algorithms=["HS256"])
            if payload.get("type") != "refresh":
                raise jwt.InvalidTokenError("not a refresh token")
        except jwt.InvalidTokenError:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)

        now = int(time.time())
        access_token = jwt.encode({
            "iss": ISSUER, "aud": RESOURCE, "sub": "user",
            "scope": "bridge:full", "iat": now, "exp": now + 3600,
        }, _jwt_secret(), algorithm="HS256")
        new_refresh = jwt.encode({
            "iss": ISSUER, "sub": "user", "type": "refresh", "iat": now, "exp": now + 30 * 86400,
        }, _jwt_secret(), algorithm="HS256")
        return JSONResponse({
            "access_token": access_token, "token_type": "bearer",
            "expires_in": 3600, "refresh_token": new_refresh, "scope": "bridge:full",
        })

    return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)


# ----------------------------------------------------------------- MCP -----

def _call_socket(payload: dict) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCK_PATH)
        s.sendall(json.dumps(payload).encode())
        return json.loads(s.recv(65536).decode())
    finally:
        s.close()


class LocalJWTVerifier(TokenVerifier):
    async def verify_token(self, token: str):
        try:
            payload = jwt.decode(
                token, _jwt_secret(), algorithms=["HS256"],
                audience=RESOURCE, issuer=ISSUER,
            )
        except jwt.InvalidTokenError:
            return None
        return AccessToken(
            token=token,
            client_id=payload.get("sub", "unknown"),
            scopes=[payload.get("scope", "")],
            expires_at=payload.get("exp"),
        )


mcp = FastMCP(
    "claude-bridge",
    json_response=True,
    token_verifier=LocalJWTVerifier(),
    auth=AuthSettings(
        issuer_url=ISSUER,
        required_scopes=["bridge:full"],
        resource_server_url=RESOURCE,
    ),
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[_public_host, f"127.0.0.1:{PORT}", f"localhost:{PORT}"],
        allowed_origins=[PUBLIC_URL, f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"],
    ),
)


@mcp.tool()
def run_command(action: str, summary: str, detail: str = "", path: str = "", window_name: str = "", timeout_seconds: Optional[int] = None) -> dict:
    """
    Request an action be performed on the host. Requires human approval
    (push notification) before anything happens -- nothing here ever runs
    without that tap, and exec_sudo additionally needs a TOTP code (see
    confirm_totp) after the tap.

    action must be one of:
    - 'read': view a file's contents. Set path to the file to read; detail
      is ignored. No shell involved -- this can only read, never execute.
    - 'write': create or overwrite a file. Set path to the target file and
      detail to the FULL new file content. The approval notification shows
      a unified diff against the file's current contents (or the full
      content if the file doesn't exist yet).
    - 'exec': run a shell command, non-privileged (the host agent's own
      permissions). Set detail to the full command string. Runs with
      DISPLAY set if configured, so ordinary desktop GUI apps can be
      launched too.
    - 'exec_sudo': like exec but as root, via a narrowly scoped sudo
      wrapper. Set detail to the full command string. Requires a TOTP
      code submitted afterwards via confirm_totp before it actually runs.
    - 'gui_type': type literal text (e.g. a password) into a specific,
      already-open GUI window -- for logging into an app that's showing a
      login prompt where typing is the only way in. Set detail to the
      exact text to type and window_name to a substring of the target
      window's title (required -- this refuses to type into whatever
      merely happens to have focus, since the host's desktop is a live
      shared session, not an isolated one). The typed text is never shown
      in the approval notification or written to any log -- only its
      length and the target window are ever recorded, to keep credentials
      from ending up in the push notification or on disk. Only use this
      after the target field is already focused/ready for input (e.g.
      right after launching the app that's prompting).

    summary is a short human-readable description shown in the approval
    notification.

    timeout_seconds optionally overrides how long exec/exec_sudo are
    allowed to run before being killed (default 60s / 120s, max 1800s).
    Ignored for read/write/gui_type.

    Returns a request id and status 'pending' -- use check_status to poll,
    or list_pending to see everything outstanding, or cancel_request to
    withdraw it.
    """
    if action not in ("read", "write", "exec", "exec_sudo", "gui_type"):
        return {"error": f"invalid action: {action}"}
    if action == "gui_type" and not window_name:
        return {"error": "gui_type requires window_name (refuses to type into an unspecified window)"}
    payload = {"action": action, "summary": summary, "detail": detail, "path": path, "window_name": window_name}
    if timeout_seconds is not None:
        payload["timeout_seconds"] = timeout_seconds
    return _call_socket({"op": "submit", "payload": payload})


@mcp.tool()
def check_status(request_id: str) -> dict:
    """
    Check the status of a previously submitted request by id. Status will
    be one of: pending (awaiting phone approval), awaiting_totp (approved
    on phone, exec_sudo tier waiting on a TOTP code -- see confirm_totp),
    denied, cancelled, expired, or executed (output/error fields will be
    populated).
    """
    return _call_socket({"op": "status", "payload": {"id": request_id}})


@mcp.tool()
def list_pending() -> dict:
    """
    List every request that's still outstanding (status pending or
    awaiting_totp), most recently created last. Useful for seeing what's
    still waiting on a phone tap or a TOTP code without already knowing
    its id.
    """
    return _call_socket({"op": "list_pending", "payload": {}})


@mcp.tool()
def cancel_request(request_id: str) -> dict:
    """
    Withdraw a request that hasn't executed yet (pending or
    awaiting_totp only -- already-decided or already-executed requests
    can't be cancelled). Use this instead of leaving something to expire
    on its own if you no longer want it to run.
    """
    return _call_socket({"op": "cancel", "payload": {"id": request_id}})


@mcp.tool()
def confirm_totp(request_id: str, code: str) -> dict:
    """
    Submit the TOTP code for an exec_sudo request currently sitting in
    'awaiting_totp' (i.e. already approved on the phone, but the sudo
    second factor hasn't been provided yet). code is the 6-digit code
    from the authenticator app. This is what lets a sudo-tier command be
    completed entirely from claude.ai/phone without needing to be near
    the host machine itself.
    """
    return _call_socket({"op": "confirm_totp", "payload": {"id": request_id, "code": code}})


# ------------------------------------------------------------- combined ----

# streamable_http_app() lazily creates mcp.session_manager as a side effect
# -- must be called before referencing session_manager below. Mounting a
# sub-app doesn't propagate its own `lifespan=` to the parent, so we have
# to wire the session manager's task group into OUR lifespan explicitly,
# or every request 500s with "Task group is not initialized".
_mcp_asgi_app = mcp.streamable_http_app()

app = Starlette(
    routes=[
        Route("/.well-known/oauth-authorization-server", authorization_server_metadata),
        Route("/.well-known/oauth-protected-resource", protected_resource_metadata),
        Route("/register", register_client, methods=["POST"]),
        Route("/authorize", authorize_get, methods=["GET"]),
        Route("/authorize", authorize_post, methods=["POST"]),
        Route("/token", token, methods=["POST"]),
        Mount("/", app=_mcp_asgi_app),
    ],
    lifespan=lambda app: mcp.session_manager.run(),
)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
