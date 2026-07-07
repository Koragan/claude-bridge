"""
Subscribes to the ntfy control topic and processes Approve/Deny decisions
sent directly from the phone. This step only records the decision in the
queue -- it does not execute anything itself.
"""
import json
import os
import time

import requests
import bridge_queue as queue

CREDS_PATH = os.environ.get("CLAUDE_BRIDGE_NTFY_CREDS_PATH", "/data/ntfy_creds.json")


def _load_creds():
    with open(CREDS_PATH) as f:
        return json.load(f)


def process_line(line: str) -> None:
    if not line.strip():
        return
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return
    if event.get("event") != "message":
        return

    msg = event.get("message", "")
    parts = msg.split(":")
    if len(parts) != 3 or parts[0] not in ("approve", "deny"):
        print(f"ignoring malformed control message: {msg!r}", flush=True)
        return

    action, req_id, content_hash = parts
    ok = queue.decide(req_id, approved=(action == "approve"), content_hash=content_hash)
    if ok:
        print(f"decision recorded: {action} on {req_id}", flush=True)
    else:
        print(f"decision REJECTED (hash mismatch, unknown id, expired, or already decided): {action} on {req_id}", flush=True)


def run():
    creds = _load_creds()
    url = f"{creds['base_url']}/{creds['control_topic']}/sse"
    auth = (creds["username"], creds["password"])

    while True:
        try:
            print(f"connecting to control topic: {creds['control_topic']}", flush=True)
            # Read timeout must be finite: ntfy sends a keepalive roughly
            # every 45s, so a healthy stream always produces bytes well
            # within 90s. Without this, a connection that dies silently
            # (no FIN/RST reaching us) looks identical to a healthy idle
            # one and never triggers a reconnect.
            with requests.get(url, auth=auth, stream=True, timeout=(10, 90)) as resp:
                resp.raise_for_status()
                for raw_line in resp.iter_lines():
                    if raw_line:
                        decoded = raw_line.decode("utf-8")
                        if decoded.startswith("data: "):
                            process_line(decoded[len("data: "):])
        except Exception as e:
            print(f"control listener error, reconnecting in 5s: {e}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    run()
