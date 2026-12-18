"""TOTP enrollment, authenticated secret storage and one-time recovery codes."""
import base64
import hashlib
import hmac
import os
import re
import struct
import time
from urllib.parse import quote, urlencode

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import settings

TOTP_PERIOD_SECONDS = 30
TOTP_DIGITS = 6
TOTP_VALID_WINDOW = 1
_SECRET_AAD = b"igrulya-staff-totp-secret:v1"


def generate_totp_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode("ascii").rstrip("=")


def _totp_key(secret: str) -> bytes:
    padded = secret.upper() + "=" * ((8 - len(secret) % 8) % 8)
    return base64.b32decode(padded, casefold=True)


def _totp_for_counter(secret: str, counter: int) -> str:
    digest = hmac.new(_totp_key(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10 ** TOTP_DIGITS)).zfill(TOTP_DIGITS)


def matching_totp_step(secret: str, code: str, *, now: float | None = None) -> int | None:
    if not re.fullmatch(r"\d{6}", code or ""):
        return None
    current_step = int((time.time() if now is None else now) // TOTP_PERIOD_SECONDS)
    for step in range(current_step - TOTP_VALID_WINDOW, current_step + TOTP_VALID_WINDOW + 1):
        if step >= 0 and hmac.compare_digest(_totp_for_counter(secret, step), code):
            return step
    return None


def _encryption_key() -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"igrulya-staff-mfa-key-derivation:v1",
        info=b"totp-secret-encryption",
    ).derive((settings.mfa_encryption_key or settings.jwt_secret_key).encode("utf-8"))


def encrypt_totp_secret(secret: str) -> str:
    nonce = os.urandom(12)
    encrypted = AESGCM(_encryption_key()).encrypt(nonce, secret.encode("ascii"), _SECRET_AAD)
    return base64.urlsafe_b64encode(nonce + encrypted).decode("ascii")


def decrypt_totp_secret(ciphertext: str) -> str:
    payload = base64.urlsafe_b64decode(ciphertext.encode("ascii"))
    if len(payload) < 12 + 16:
        raise ValueError("Invalid encrypted TOTP secret")
    plaintext = AESGCM(_encryption_key()).decrypt(payload[:12], payload[12:], _SECRET_AAD)
    return plaintext.decode("ascii")


def provisioning_uri(secret: str, account_name: str) -> str:
    label = quote(f"IGRULYA:{account_name}", safe="")
    query = urlencode({
        "secret": secret,
        "issuer": "IGRULYA",
        "algorithm": "SHA1",
        "digits": str(TOTP_DIGITS),
        "period": str(TOTP_PERIOD_SECONDS),
    })
    return f"otpauth://totp/{label}?{query}"


def generate_recovery_codes(count: int = 10) -> list[str]:
    codes = []
    for _ in range(count):
        raw = os.urandom(10).hex().upper()
        codes.append("-".join(raw[i:i + 4] for i in range(0, 20, 4)))
    return codes


def recovery_code_digest(staff_id: object, code: str) -> str:
    normalized = re.sub(r"[^A-Fa-f0-9]", "", code).upper()
    message = f"staff-mfa-recovery:{staff_id}:{normalized}".encode("utf-8")
    recovery_key = (settings.mfa_encryption_key or settings.jwt_secret_key).encode("utf-8")
    return hmac.new(recovery_key, message, hashlib.sha256).hexdigest()
