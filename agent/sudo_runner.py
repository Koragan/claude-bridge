#!/usr/bin/env python3
"""
Invoked ONLY via sudo, by the bridge agent user, via the exact sudoers
rule installed by install-agent.sh. Takes a single command string as
argv[1] and runs it via subprocess after a denylist check. This script is
the entire sudo attack surface -- nothing else on the host is reachable
via sudo from the agent user.
"""
import re
import subprocess
import sys

# Catastrophic patterns refused outright, regardless of who asked or why.
# This is a last-resort backstop for near-certain mistakes, not a general
# security boundary -- the real boundary is the approval + TOTP pipeline
# upstream of this script.
DENYLIST_PATTERNS = [
    r"rm\s+-rf\s+/(\s|$)",
    r"rm\s+-rf\s+/\*",
    r"rm\s+-rf\s+--no-preserve-root",
    r"\bdd\b.*of=/dev/(sd|nvme|vd|hd)",
    r"\bmkfs\b",
    r":\(\)\{.*:\|:.*\};:",   # classic fork bomb
    r">\s*/dev/(sd|nvme|vd|hd)",
    r"\bwipefs\b",
    r"\bshred\b.*/dev/",
]


def is_denied(command: str) -> str | None:
    for pattern in DENYLIST_PATTERNS:
        if re.search(pattern, command):
            return pattern
    return None


def main():
    if len(sys.argv) != 2:
        print("usage: sudo_runner.py '<command>'", file=sys.stderr)
        sys.exit(2)

    command = sys.argv[1]
    denied = is_denied(command)
    if denied:
        print(f"REFUSED: command matches denylist pattern: {denied}", file=sys.stderr)
        sys.exit(3)

    result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=120)
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
