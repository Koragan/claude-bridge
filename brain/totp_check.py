"""
Verifies a TOTP code against the stored secret.
"""
import json
import os
import pyotp

SECRET_PATH = os.environ.get("CLAUDE_BRIDGE_TOTP_SECRET_PATH", "/data/totp_secret.json")


def verify_code(code: str) -> bool:
    with open(SECRET_PATH) as f:
        secret = json.load(f)["totp_secret"]
    return pyotp.TOTP(secret).verify(code)
