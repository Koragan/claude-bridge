"""
Runs natively on the host (installed by install-agent.sh) -- polls for
approved requests and executes them. This is the only piece of the whole
bridge that actually touches the host: everything else (OAuth/MCP/queue/
notifications) runs in the 'brain' Docker container and never needs host
access at all.

exec_sudo requests only reach 'approved' after both a phone tap AND a
correct TOTP code (see bridge_queue.decide/confirm_totp and the
confirm_totp MCP tool in the brain container's server.py).
"""
import json
import os
import subprocess
import time

import bridge_queue as queue
import protocol

AUDIT_LOG = os.environ.get("CLAUDE_BRIDGE_AUDIT_LOG", "/data/audit.log")
HEARTBEAT_PATH = os.environ.get("CLAUDE_BRIDGE_HEARTBEAT_PATH", "/data/agent_heartbeat")
POLL_INTERVAL = 2
SUDO_RUNNER = os.environ.get("CLAUDE_BRIDGE_SUDO_RUNNER", os.path.join(os.path.dirname(__file__), "sudo_runner.py"))
PYTHON_BIN = os.environ.get("CLAUDE_BRIDGE_AGENT_PYTHON", "python3")
MAX_READ_BYTES = 300_000

# Optional: set CLAUDE_BRIDGE_DISPLAY (e.g. ":0") if you want the `exec`
# tier to be able to launch GUI apps on a real desktop session. Requires
# `xhost +SI:localuser:<the user this agent runs as>` to have been run on
# that desktop session (see README's GUI section) -- without that grant,
# GUI apps will fail to connect to the display regardless of this setting.
_display = os.environ.get("CLAUDE_BRIDGE_DISPLAY")
GUI_ENV_OVERRIDES = {"DISPLAY": _display} if _display else {}
GUI_TYPE_TIMEOUT = 20


def audit(event: dict) -> None:
    event["logged_at"] = time.time()
    with open(AUDIT_LOG, "a") as f:
        f.write(json.dumps(event) + "\n")


def _heartbeat() -> None:
    with open(HEARTBEAT_PATH, "w") as f:
        f.write(str(time.time()))


def _timeout_for(req: dict) -> int:
    t = req.get("timeout_seconds")
    if t:
        return int(t)
    return protocol.DEFAULT_COMMAND_TIMEOUT_SECONDS.get(req["action"], 60)


def run_exec(req: dict) -> None:
    timeout = _timeout_for(req)
    try:
        result = subprocess.run(
            req["detail"],
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **GUI_ENV_OVERRIDES},
        )
        output = f"exit={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        audit({"id": req["id"], "action": req["action"], "detail": req["detail"],
               "result": "executed", "exit_code": result.returncode})
        queue.mark_executed(req["id"], output=output)
        print(f"executed {req['id']}: exit={result.returncode}", flush=True)
    except subprocess.TimeoutExpired:
        audit({"id": req["id"], "action": req["action"], "detail": req["detail"], "result": "timeout"})
        queue.mark_executed(req["id"], error=f"command timed out after {timeout}s")
        print(f"timeout on {req['id']}", flush=True)
    except Exception as e:
        audit({"id": req["id"], "action": req["action"], "detail": req["detail"],
               "result": "error", "error": str(e)})
        queue.mark_executed(req["id"], error=str(e))
        print(f"error on {req['id']}: {e}", flush=True)


def run_exec_sudo(req: dict) -> None:
    timeout = _timeout_for(req)
    try:
        result = subprocess.run(
            ["sudo", "-n", PYTHON_BIN, SUDO_RUNNER, req["detail"]],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = f"exit={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        audit({"id": req["id"], "action": req["action"], "detail": req["detail"],
               "result": "executed_sudo", "exit_code": result.returncode})
        queue.mark_executed(req["id"], output=output)
        print(f"executed (sudo) {req['id']}: exit={result.returncode}", flush=True)
    except subprocess.TimeoutExpired:
        audit({"id": req["id"], "action": req["action"], "detail": req["detail"], "result": "timeout_sudo"})
        queue.mark_executed(req["id"], error=f"sudo command timed out after {timeout}s")
        print(f"timeout (sudo) on {req['id']}", flush=True)
    except Exception as e:
        audit({"id": req["id"], "action": req["action"], "detail": req["detail"],
               "result": "error_sudo", "error": str(e)})
        queue.mark_executed(req["id"], error=str(e))
        print(f"error (sudo) on {req['id']}: {e}", flush=True)


def run_read(req: dict) -> None:
    path = req["path"]
    try:
        with open(path, "r", errors="replace") as f:
            content = f.read(MAX_READ_BYTES + 1)
        truncated = len(content) > MAX_READ_BYTES
        if truncated:
            content = content[:MAX_READ_BYTES] + "\n...[truncated]"
        audit({"id": req["id"], "action": "read", "path": path, "result": "read",
               "bytes": len(content), "truncated": truncated})
        queue.mark_executed(req["id"], output=content)
        print(f"read {req['id']}: {path} ({len(content)} bytes)", flush=True)
    except Exception as e:
        audit({"id": req["id"], "action": "read", "path": path, "result": "error", "error": str(e)})
        queue.mark_executed(req["id"], error=str(e))
        print(f"error reading {req['id']}: {e}", flush=True)


def run_write(req: dict) -> None:
    path = req["path"]
    content = req["detail"]
    try:
        with open(path, "w") as f:
            f.write(content)
        audit({"id": req["id"], "action": "write", "path": path, "result": "written", "bytes": len(content)})
        queue.mark_executed(req["id"], output=f"wrote {len(content)} bytes to {path}")
        print(f"wrote {req['id']}: {path} ({len(content)} bytes)", flush=True)
    except Exception as e:
        audit({"id": req["id"], "action": "write", "path": path, "result": "error", "error": str(e)})
        queue.mark_executed(req["id"], error=str(e))
        print(f"error writing {req['id']}: {e}", flush=True)


def run_gui_type(req: dict) -> None:
    """
    Types req["detail"] into the window whose title matches req["window_name"]
    (an xdotool --name substring match), via CLAUDE_BRIDGE_DISPLAY + whatever
    xhost grant has been set up for GUI apps in general.

    req["detail"] is never written to the audit log or included in any
    output/error stored back to the queue -- it may be a password or other
    credential, and both the audit log and check_status results are things
    other tools/people can end up reading later. Only its length is logged.

    Refuses outright if window_name is empty (no blind-type-into-whatever-
    has-focus), and re-checks focus right before typing since this is a
    live, shared desktop session, not an isolated display -- if something
    else grabbed focus in the meantime, this aborts rather than risk
    sending a credential to the wrong window.
    """
    window_name = req["window_name"]
    text_len = len(req["detail"])
    if not window_name:
        audit({"id": req["id"], "action": "gui_type", "result": "refused",
               "reason": "no window_name given -- refusing to type into whatever has focus"})
        queue.mark_executed(req["id"], error="gui_type requires window_name (won't type into an unspecified window)")
        return
    if not GUI_ENV_OVERRIDES:
        audit({"id": req["id"], "action": "gui_type", "result": "refused",
               "reason": "CLAUDE_BRIDGE_DISPLAY not configured"})
        queue.mark_executed(req["id"], error="gui_type requires CLAUDE_BRIDGE_DISPLAY to be set for this agent")
        return

    env = {**os.environ, **GUI_ENV_OVERRIDES}
    try:
        # A just-created window can take a beat to become visible to
        # `xdotool search` (its WM_NAME/mapping isn't necessarily settled
        # the instant the process starts) -- retry briefly before
        # concluding it really doesn't exist, rather than a single
        # point-in-time check that can lose this race.
        win_ids = []
        for _ in range(6):
            search = subprocess.run(
                ["xdotool", "search", "--name", window_name],
                capture_output=True, text=True, timeout=5, env=env,
            )
            win_ids = [w for w in search.stdout.split() if w]
            if win_ids:
                break
            time.sleep(0.5)
        if not win_ids:
            audit({"id": req["id"], "action": "gui_type", "window_name": window_name,
                   "result": "error", "error": "no matching window"})
            queue.mark_executed(req["id"], error=f"no window found matching {window_name!r}")
            return
        win_id = win_ids[-1]

        activate = subprocess.run(["xdotool", "windowactivate", "--sync", win_id],
                                   capture_output=True, text=True, timeout=5, env=env)
        if activate.returncode != 0:
            audit({"id": req["id"], "action": "gui_type", "window_name": window_name,
                   "result": "error", "error": "windowactivate failed"})
            queue.mark_executed(req["id"], error="could not activate target window")
            return
        time.sleep(0.2)

        active = subprocess.run(["xdotool", "getactivewindow"],
                                 capture_output=True, text=True, timeout=5, env=env)
        if active.stdout.strip() != win_id:
            audit({"id": req["id"], "action": "gui_type", "window_name": window_name,
                   "result": "refused", "reason": "focus changed before typing -- aborted for safety"})
            queue.mark_executed(req["id"], error="target window lost focus before typing; aborted for safety")
            return

        result = subprocess.run(
            ["xdotool", "type", "--clearmodifiers", "--", req["detail"]],
            capture_output=True, text=True, timeout=GUI_TYPE_TIMEOUT, env=env,
        )
        ok = result.returncode == 0
        audit({"id": req["id"], "action": "gui_type", "window_name": window_name,
               "result": "typed" if ok else "error", "chars": text_len, "exit_code": result.returncode})
        if ok:
            queue.mark_executed(req["id"], output=f"typed {text_len} characters into window matching {window_name!r}")
        else:
            queue.mark_executed(req["id"], error=f"xdotool type failed (exit {result.returncode})")
        print(f"gui_type {req['id']}: {'ok' if ok else 'failed'} ({text_len} chars)", flush=True)
    except subprocess.TimeoutExpired:
        audit({"id": req["id"], "action": "gui_type", "window_name": window_name, "result": "timeout"})
        queue.mark_executed(req["id"], error="gui_type timed out")
    except Exception as e:
        audit({"id": req["id"], "action": "gui_type", "window_name": window_name,
               "result": "error", "error": str(e)})
        queue.mark_executed(req["id"], error=str(e))


def run_request(req: dict) -> None:
    if req["action"] == "exec_sudo":
        run_exec_sudo(req)
    elif req["action"] == "exec":
        run_exec(req)
    elif req["action"] == "read":
        run_read(req)
    elif req["action"] == "write":
        run_write(req)
    elif req["action"] == "gui_type":
        run_gui_type(req)
    else:
        audit({"id": req["id"], "action": req["action"], "result": "refused",
               "reason": f"unsupported action type: {req['action']}"})
        queue.mark_executed(req["id"], error=f"unsupported action type: {req['action']}")


def run():
    queue.init_db()
    print("executor polling for approved requests...", flush=True)
    while True:
        _heartbeat()
        queue.expire_stale()
        for req in queue.list_approved_unexecuted():
            run_request(req)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run()
