"""
Read-only status dashboard for the whole bridge -- no auth, because it
can't take any action (no restart/approve/execute endpoints here, on
purpose).

Checks supervisord-managed process state for the in-container services
(server, listener, control), the agent.sock listener, ntfy reachability,
the public endpoint, queue counts, and tails the audit log for a live
activity feed. The native host-side executor (agent/executor.py) runs
outside this container entirely, so its liveness is inferred from a
heartbeat file it touches every poll cycle rather than a process check.
"""
import json
import os
import socket
import subprocess
import time
from pathlib import Path

import requests
from starlette.applications import Starlette
from starlette.responses import JSONResponse, HTMLResponse, FileResponse
from starlette.routing import Route, Mount
from starlette.staticfiles import StaticFiles
from starlette.requests import Request

import bridge_queue as queue

SOCK_PATH = os.environ.get("CLAUDE_BRIDGE_SOCK_PATH", "/data/agent.sock")
AUDIT_LOG = os.environ.get("CLAUDE_BRIDGE_AUDIT_LOG", "/data/audit.log")
HEARTBEAT_PATH = os.environ.get("CLAUDE_BRIDGE_HEARTBEAT_PATH", "/data/agent_heartbeat")
NTFY_HEALTH_URL = os.environ.get("CLAUDE_BRIDGE_NTFY_HEALTH_URL", "")
PUBLIC_URL = os.environ.get("CLAUDE_BRIDGE_PUBLIC_URL", "")
HEARTBEAT_STALE_AFTER = 10  # seconds; executor polls every 2s natively

DASHBOARD_HTML = Path(__file__).with_name("dashboard.html")
STATIC_DIR = Path(__file__).with_name("static")

PIPELINE_PROCESSES = [
    {"id": "server", "label": "OAuth + MCP Server", "process": "server"},
    {"id": "listener", "label": "Listener", "process": "listener"},
    {"id": "control", "label": "Control Listener", "process": "control"},
]

MAX_ERROR_EVENTS = 40


def _process_status(name: str) -> dict:
    try:
        out = subprocess.run(["supervisorctl", "status", name],
                              capture_output=True, text=True, timeout=3).stdout.strip()
        active = " RUNNING " in f" {out} "
        return {"active": active, "raw": out or "unknown"}
    except Exception as e:
        return {"active": False, "raw": "unknown", "error": str(e)}


def _agent_heartbeat() -> dict:
    try:
        age = time.time() - os.path.getmtime(HEARTBEAT_PATH)
        return {"active": age < HEARTBEAT_STALE_AFTER, "last_seen_seconds_ago": round(age, 1)}
    except FileNotFoundError:
        return {"active": False, "error": "no heartbeat yet -- has the native agent (agent/install-agent.sh) been installed and started?"}
    except Exception as e:
        return {"active": False, "error": str(e)}


def _socket_status() -> dict:
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(SOCK_PATH)
        s.close()
        return {"reachable": True}
    except Exception as e:
        return {"reachable": False, "error": str(e)}


def _http_check(url: str, timeout: float = 4) -> dict:
    if not url:
        return {"reachable": None, "error": "not configured"}
    t0 = time.time()
    try:
        r = requests.get(url, timeout=timeout)
        return {"reachable": r.status_code < 500, "status_code": r.status_code,
                "latency_ms": int((time.time() - t0) * 1000)}
    except Exception as e:
        return {"reachable": False, "error": str(e)}


def _queue_stats() -> dict:
    try:
        with queue._conn() as conn:
            rows = conn.execute("SELECT status, COUNT(*) as n FROM requests GROUP BY status").fetchall()
            counts = {r["status"]: r["n"] for r in rows}
            last = conn.execute(
                "SELECT decided_at FROM requests WHERE status='executed' ORDER BY decided_at DESC LIMIT 1"
            ).fetchone()
        return {"counts": counts, "last_executed_at": last["decided_at"] if last else None}
    except Exception as e:
        return {"counts": {}, "last_executed_at": None, "error": str(e)}


def _recent_events() -> list:
    events = []
    try:
        with open(AUDIT_LOG, "r", errors="replace") as f:
            lines = f.readlines()[-MAX_ERROR_EVENTS:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except FileNotFoundError:
        pass
    events.reverse()
    return events


async def api_status(request: Request):
    services = {}
    for item in PIPELINE_PROCESSES:
        services[item["id"]] = {"label": item["label"], **_process_status(item["process"])}
    services["agent"] = {"label": "Native Host Agent", **_agent_heartbeat()}

    metadata_url = f"{PUBLIC_URL.rstrip('/')}/.well-known/oauth-authorization-server" if PUBLIC_URL else ""

    payload = {
        "generated_at": time.time(),
        "services": services,
        "socket": _socket_status(),
        "ntfy": _http_check(NTFY_HEALTH_URL),
        "public_endpoint": _http_check(metadata_url),
        "queue": _queue_stats(),
        "recent_events": _recent_events(),
    }
    return JSONResponse(payload)


async def index(request: Request):
    return HTMLResponse(DASHBOARD_HTML.read_text())


async def favicon_ico(request: Request):
    # served at the conventional root path too, since browsers request
    # /favicon.ico directly regardless of any <link rel="icon"> tag
    return FileResponse(STATIC_DIR / "favicon.ico")


app = Starlette(routes=[
    Route("/", index),
    Route("/api/status", api_status),
    Route("/favicon.ico", favicon_ico),
    Mount("/static", StaticFiles(directory=STATIC_DIR), name="static"),
])

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("STATUS_PORT", "8092")))
