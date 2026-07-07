"""
Shared message protocol between the claude-mcp listener and the
claude-agent executor. This module defines data shapes only —
it contains no execution logic and should never gain any.
"""
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Optional, Literal

ActionType = Literal["read", "write", "exec", "exec_sudo", "gui_type"]

# How long a request may sit pending before it's auto-denied.
# Sudo-tier requests get a shorter window deliberately. gui_type is short
# too -- it's meant to be acted on right after approval, not sit around
# with a live credential queued up.
DEFAULT_TTL_SECONDS = {
    "read": 600,
    "write": 600,
    "exec": 300,
    "exec_sudo": 300,
    "gui_type": 180,
}

# Default and max wall-clock time the executor lets a command run for.
# Only meaningful for exec/exec_sudo -- read/write don't shell out.
DEFAULT_COMMAND_TIMEOUT_SECONDS = {
    "exec": 60,
    "exec_sudo": 120,
}
MAX_COMMAND_TIMEOUT_SECONDS = 1800


@dataclass
class BridgeRequest:
    action: ActionType
    summary: str          # short human-readable description shown in the push notification
    detail: str = ""       # full command string (exec/exec_sudo), full new file content (write),
                            # or literal text to type (gui_type) -- see notify.py/agent_server.py
                            # for why gui_type's detail never gets echoed into the notification/audit log
    path: str = ""          # file path, used by read/write only
    window_name: str = ""   # gui_type only: substring match against the target window's title
    timeout_seconds: Optional[int] = None  # exec/exec_sudo only; clamped in __post_init__
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(init=False)
    content_hash: str = field(init=False)

    def __post_init__(self):
        self.expires_at = self.created_at + DEFAULT_TTL_SECONDS[self.action]
        default_timeout = DEFAULT_COMMAND_TIMEOUT_SECONDS.get(self.action)
        if default_timeout is not None:
            if self.timeout_seconds is None:
                self.timeout_seconds = default_timeout
            else:
                self.timeout_seconds = max(1, min(int(self.timeout_seconds), MAX_COMMAND_TIMEOUT_SECONDS))
        self.content_hash = self._compute_hash()

    def _compute_hash(self) -> str:
        canonical = json.dumps(
            {"action": self.action, "detail": self.detail, "path": self.path,
             "window_name": self.window_name, "id": self.id},
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def is_expired(self) -> bool:
        return time.time() > self.expires_at

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, s: str) -> "BridgeRequest":
        data = json.loads(s)
        obj = cls(
            action=data["action"], summary=data["summary"], detail=data.get("detail", ""),
            path=data.get("path", ""), window_name=data.get("window_name", ""),
            timeout_seconds=data.get("timeout_seconds"),
        )
        # Preserve original id/timestamps/hash rather than regenerating,
        # since this path is used to reconstruct a request that already exists.
        obj.id = data["id"]
        obj.created_at = data["created_at"]
        obj.expires_at = data["expires_at"]
        obj.content_hash = data["content_hash"]
        return obj


@dataclass
class BridgeResponse:
    request_id: str
    status: Literal["approved", "denied", "expired", "error"]
    output: Optional[str] = None
    error: Optional[str] = None

    def to_json(self) -> str:
        return json.dumps(asdict(self))
