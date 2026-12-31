"""
TOTP (Time-based One-Time Password, RFC 6238) and OTP security utility.
Built with 100% Python standard library (hashlib, hmac, base64, secrets, struct).
Fully compatible with Google Authenticator, Microsoft Authenticator, Authy, Apple Passwords.
"""

import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
from urllib.parse import quote


def generate_secret(length: int = 20) -> str:
    """Generates a random base32 encoded secret for Authenticator apps."""
    random_bytes = os.urandom(length)
    return base64.b32encode(random_bytes).decode("utf-8").replace("=", "")


def format_secret_display(secret: str) -> str:
    """Formats secret into 4-character chunks for easy manual entry by users."""
    clean = secret.replace(" ", "").upper()
    return " ".join(clean[i : i + 4] for i in range(0, len(clean), 4))


def generate_totp_code(secret: str, timestamp: float = None, time_step: int = 30) -> str:
    """Calculates 6-digit TOTP code matching RFC 6238 specifications."""
    if timestamp is None:
        timestamp = time.time()
    clean_secret = secret.strip().replace(" ", "").upper()
    padding = (8 - (len(clean_secret) % 8)) % 8
    key = base64.b32decode(clean_secret + ("=" * padding), casefold=True)
    counter = int(timestamp // time_step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{code_int % 1000000:06d}"


def verify_totp_code(secret: str, code: str, window: int = 1, time_step: int = 30) -> bool:
    """
    Verifies a 6-digit code with window drift tolerance (default ±1 step = ±30 seconds).
    """
    if not secret or not code:
        return False
    code_clean = str(code).strip().replace(" ", "")
    if len(code_clean) != 6 or not code_clean.isdigit():
        return False

    now = time.time()
    for offset in range(-window, window + 1):
        test_time = now + (offset * time_step)
        expected = generate_totp_code(secret, test_time, time_step)
        if hmac.compare_digest(expected, code_clean):
            return True
    return False


def get_totp_uri(secret: str, email: str, issuer: str = "Google Workspace Migration") -> str:
    """Returns standard otpauth:// URI for QR code generation."""
    clean_secret = secret.strip().replace(" ", "").upper()
    label = f"{issuer}:{email}"
    return f"otpauth://totp/{quote(label)}?secret={clean_secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def generate_totp_qr_data_uri(uri: str, scale: int = 5) -> str:
    """Generate an inline SVG data URI locally for the TOTP QR code without external API calls."""
    import segno
    qr = segno.make(uri)
    return qr.svg_data_uri(scale=scale)


def generate_email_otp() -> str:
    """Generates a secure 6-digit numeric OTP for email authentication."""
    return f"{secrets.randbelow(1000000):06d}"
