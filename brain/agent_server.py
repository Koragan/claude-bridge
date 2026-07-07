"""
Runs as claude-agent. Listens on a Unix socket that claude-mcp can connect
to but not inspect. Accepts new requests, decision-adjacent lookups, and
writes/reads the queue. No execution logic lives here -- that's executor.py.
"""
import difflib
import json
import socket
import os

import bridge_queue as queue
import protocol
import notify
import totp_flow

SOCK_PATH = os.environ.get("CLAUDE_BRIDGE_SOCK_PATH", "/data/agent.sock")
MAX_DIFF_PREVIEW_CHARS = 20_000


def _build_write_preview(path: str, new_content: str) -> str:
    try:
        with open(path, "r", errors="replace") as f:
            old_content = f.read()
        old_exists = True
    except FileNotFoundError:
        old_content = ""
        old_exists = False
    except Exception as e:
        return f"write {path}\n\n(could not read current contents to build a diff: {e})\n\nnew content:\n{new_content}"

    diff_lines = list(difflib.unified_diff(
        old_content.splitlines(keepends=True),
        new_content.splitlines(keepends=True),
        fromfile=path if old_exists else "/dev/null",
        tofile=path,
    ))
    diff = "".join(diff_lines) if diff_lines else "(no changes)"
    if len(diff) > MAX_DIFF_PREVIEW_CHARS:
        diff = diff[:MAX_DIFF_PREVIEW_CHARS] + "\n...[diff truncated]"
    return f"write {path}\n\n{diff}"


def handle_submit(payload: dict) -> dict:
    req = protocol.BridgeRequest(
        action=payload["action"],
        summary=payload["summary"],
        detail=payload.get("detail", ""),
        path=payload.get("path", ""),
        window_name=payload.get("window_name", ""),
        timeout_seconds=payload.get("timeout_seconds"),
    )
    queue.insert_request(req)

    body = None
    if req.action == "read":
        body = f"read file: {req.path}\n\nexpires in {int(req.expires_at - req.created_at)}s"
    elif req.action == "write":
        preview = _build_write_preview(req.path, req.detail)
        body = f"{preview}\n\nexpires in {int(req.expires_at - req.created_at)}s"
    elif req.action == "gui_type":
        # Deliberately never includes req.detail -- it may be a password or
        # other credential, and this body goes to a third-party push service.
        body = (f"type {len(req.detail)} characters into window matching {req.window_name!r}\n\n"
                f"(text redacted from this notification)\n\nexpires in {int(req.expires_at - req.created_at)}s")

    notify.notify_pending(req, body=body)
    return {"id": req.id, "status": "pending", "expires_at": req.expires_at}


def handle_list_pending() -> dict:
    return {"pending": queue.list_pending()}


def handle_cancel(payload: dict) -> dict:
    ok = queue.cancel(payload["id"])
    return {"ok": ok}


def handle_confirm_totp(payload: dict) -> dict:
    return totp_flow.confirm(payload["id"], str(payload["code"]))


def serve():
    queue.init_db()
    if os.path.exists(SOCK_PATH):
        os.remove(SOCK_PATH)

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK_PATH)
    # The native host-side executor (agent/executor.py) runs as a different
    # user than this container process, but reads the same bind-mounted
    # /data directory -- world-writable is broad, but /data is meant to be a
    # private directory on the host (not network-shared), so the real
    # boundary is host filesystem access, same as everything else in /data.
    os.chmod(SOCK_PATH, 0o777)
    srv.listen(5)
    print(f"listening on {SOCK_PATH}", flush=True)

    while True:
        conn, _ = srv.accept()
        try:
            data = conn.recv(65536)
            request = json.loads(data.decode())
            op = request.get("op")
            payload = request.get("payload", {})
            if op == "submit":
                result = handle_submit(payload)
            elif op == "status":
                result = queue.get_request(payload["id"])
                result = result if result else {"error": "not found"}
            elif op == "list_pending":
                result = handle_list_pending()
            elif op == "cancel":
                result = handle_cancel(payload)
            elif op == "confirm_totp":
                result = handle_confirm_totp(payload)
            else:
                result = {"error": "unknown op"}
            conn.sendall(json.dumps(result).encode())
        except Exception as e:
            try:
                conn.sendall(json.dumps({"error": str(e)}).encode())
            except Exception:
                pass
        finally:
            conn.close()


if __name__ == "__main__":
    serve()
