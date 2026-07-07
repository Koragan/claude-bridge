"""
Sends ntfy push notifications with tappable Approve/Deny buttons.
This module never touches execution -- it only describes a pending
request and lets the phone respond directly to ntfy's control topic
(never back through this container).
"""
import base64
import json
import os
import requests

CREDS_PATH = os.environ.get("CLAUDE_BRIDGE_NTFY_CREDS_PATH", "/data/ntfy_creds.json")


def _load_creds():
    with open(CREDS_PATH) as f:
        return json.load(f)


def notify_pending(req, body: str = None) -> None:
    creds = _load_creds()
    url = f"{creds['base_url']}/{creds['notify_topic']}"

    # Action buttons POST directly to the control topic on ntfy --
    # this host never has to accept an inbound connection for an approval
    # to happen. Since the server is auth-default-access deny-all, the
    # action itself must carry its own Basic Auth header -- it does not
    # inherit the phone app's login.
    control_url = f"{creds['base_url']}/{creds['control_topic']}"
    approve_body = f"approve:{req.id}:{req.content_hash}"
    deny_body = f"deny:{req.id}:{req.content_hash}"

    auth_raw = f"{creds['username']}:{creds['password']}"
    auth_b64 = base64.b64encode(auth_raw.encode()).decode()

    headers = {
        "Title": f"[{req.action}] {req.summary}",
        "Priority": "urgent" if req.action == "exec_sudo" else "default",
        "Actions": (
            f"http, Approve, {control_url}, method=POST, body={approve_body}, "
            f"headers.Authorization=Basic {auth_b64}; "
            f"http, Deny, {control_url}, method=POST, body={deny_body}, "
            f"headers.Authorization=Basic {auth_b64}"
        ),
    }

    if body is None:
        body = f"{req.detail}\n\nexpires in {int(req.expires_at - req.created_at)}s"

    resp = requests.post(
        url,
        data=body.encode("utf-8"),
        headers=headers,
        auth=(creds["username"], creds["password"]),
        timeout=10,
    )
    resp.raise_for_status()
