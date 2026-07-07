"""
TOTP confirmation logic for the exec_sudo second factor, exposed via the
confirm_totp MCP tool (see agent_server.py). Kept as its own module so the
state-transition + code-verification rules live in exactly one place.
"""
import bridge_queue as queue
import totp_check


def confirm(request_id: str, code: str) -> dict:
    """
    Returns {"ok": True, "id": ..., "status": "approved"} on success, or
    {"ok": False, "error": "..."} on any failure (unknown id, wrong state,
    bad code, or expired/changed in the meantime).
    """
    row = queue.get_request(request_id)
    if not row:
        return {"ok": False, "error": "unknown request id"}
    if row["status"] != "awaiting_totp":
        return {"ok": False, "error": f"request is not awaiting_totp (current status: {row['status']})"}
    if not totp_check.verify_code(code):
        return {"ok": False, "error": "invalid or expired TOTP code"}
    if queue.confirm_totp(request_id, content_hash=row["content_hash"]):
        return {"ok": True, "id": request_id, "status": "approved"}
    return {"ok": False, "error": "could not confirm (expired or state changed)"}
