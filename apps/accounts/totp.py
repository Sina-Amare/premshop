"""RFC 6238 TOTP and indexed single-use backup codes for panel sign-in."""

from __future__ import annotations

import base64
import binascii
import hmac
import re
import secrets
import time
from typing import TYPE_CHECKING
from urllib.parse import quote

from django.contrib.auth.hashers import check_password, make_password

from apps.core.formatting import to_latin_digits

if TYPE_CHECKING:
    from apps.accounts.models import StaffTotp, User

STEP_SECONDS = 30
TOTP_DIGITS = 6
WINDOW_STEPS = 1
SECRET_BYTES = 20

BACKUP_CODE_COUNT = 10
BACKUP_SECRET_DIGITS = 12
BACKUP_CODE_DIGITS = 2 + BACKUP_SECRET_DIGITS
_WHITESPACE_OR_HYPHEN = re.compile(r"[\s-]+")


def generate_secret() -> str:
    """Return a 160-bit uppercase Base32 secret without padding."""
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii").rstrip("=")


def decode_secret(secret_b32: str) -> bytes:
    """Decode a Base32 TOTP secret; raise ValueError if empty or malformed."""
    cleaned = secret_b32.strip().replace(" ", "").upper()
    if not cleaned:
        raise ValueError("Empty TOTP secret.")
    pad = (-len(cleaned)) % 8
    try:
        raw = base64.b32decode(cleaned + "=" * pad, casefold=False)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Malformed Base32 TOTP secret.") from exc
    if not raw:
        raise ValueError("Empty decoded TOTP secret.")
    return raw


def code_for_step(
    secret: bytes, step: int, *, digits: int = TOTP_DIGITS, digest: str = "sha1"
) -> str:
    """Compute one HOTP/TOTP value per RFC 4226 / RFC 6238."""
    mac = hmac.new(secret, step.to_bytes(8, "big"), digest).digest()
    offset = mac[-1] & 0x0F
    binary = int.from_bytes(mac[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{binary % (10**digits):0{digits}d}"


def code_at(secret_b32: str, at: float | None = None) -> str:
    """Return the 6-digit TOTP code for `secret_b32` at Unix time `at` (default now)."""
    step = int((time.time() if at is None else at) // STEP_SECONDS)
    return code_for_step(decode_secret(secret_b32), step)


def normalize_code(raw: str) -> str:
    """Convert Persian/Arabic digits to ASCII and drop spaces and hyphens."""
    return _WHITESPACE_OR_HYPHEN.sub("", to_latin_digits(raw or ""))


def matching_step(
    secret_b32: str,
    normalized: str,
    *,
    last_used_step: int | None,
    at: float | None = None,
) -> int | None:
    """Return the matched time step inside [-1, 0, +1] if unused, else None."""
    if not (normalized.isascii() and normalized.isdigit() and len(normalized) == TOTP_DIGITS):
        return None
    raw_secret = decode_secret(secret_b32)
    current = int((time.time() if at is None else at) // STEP_SECONDS)
    matched: int | None = None
    for step in range(current - WINDOW_STEPS, current + WINDOW_STEPS + 1):
        expected = code_for_step(raw_secret, step)
        if hmac.compare_digest(normalized, expected):
            matched = step
    if matched is None:
        return None
    if last_used_step is not None and matched <= last_used_step:
        return None
    return matched


def format_secret(secret_b32: str) -> str:
    """Group a Base32 secret in blocks of four for manual entry into an authenticator app."""
    cleaned = secret_b32.strip().replace(" ", "").upper()
    return " ".join(cleaned[i : i + 4] for i in range(0, len(cleaned), 4))


def provisioning_uri(secret_b32: str, label: str, *, issuer: str = "PremShop") -> str:
    """Build a standard otpauth:// URI for authenticator apps."""
    encoded_label = quote(f"{issuer}:{label}", safe=":")
    encoded_issuer = quote(issuer, safe="")
    return (
        f"otpauth://totp/{encoded_label}"
        f"?secret={secret_b32}&issuer={encoded_issuer}"
        f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={STEP_SECONDS}"
    )


def generate_backup_codes() -> tuple[list[str], dict[str, str]]:
    """Generate ten numbered digit-only backup codes and their hashes keyed by slot."""
    formatted: list[str] = []
    hashed: dict[str, str] = {}
    for index in range(1, BACKUP_CODE_COUNT + 1):
        slot = f"{index:02d}"
        secret_part = f"{secrets.randbelow(10**BACKUP_SECRET_DIGITS):0{BACKUP_SECRET_DIGITS}d}"
        formatted.append(f"{slot}-{secret_part[0:4]}-{secret_part[4:8]}-{secret_part[8:12]}")
        hashed[slot] = make_password(secret_part)
    return formatted, hashed


def parse_backup_code(normalized: str) -> tuple[str, str] | None:
    """Parse a normalized backup code into (slot, secret_part) when it has valid shape."""
    if not (
        normalized.isascii() and normalized.isdigit() and len(normalized) == BACKUP_CODE_DIGITS
    ):
        return None
    slot = normalized[:2]
    if not ("01" <= slot <= f"{BACKUP_CODE_COUNT:02d}"):
        return None
    return slot, normalized[2:]


def verify_backup_code(backup_codes: dict[str, str | None], normalized: str) -> str | None:
    """Verify one indexed backup code (at most one hash check). Returns the matched slot or None."""
    parsed = parse_backup_code(normalized)
    if parsed is None:
        return None
    slot, secret_part = parsed
    stored_hash = (backup_codes or {}).get(slot)
    if not stored_hash:
        return None
    return slot if check_password(secret_part, stored_hash) else None


def provision_for_user(user: User) -> tuple[str, list[str]]:
    """Create or replace a staff user's TOTP secret and ten backup codes without reading the old secret."""
    from django.utils import timezone

    from apps.accounts.models import StaffTotp

    secret = generate_secret()
    formatted, hashed = generate_backup_codes()
    # UPDATE replaces the stored ciphertext without selecting or decrypting the old row, so a
    # damaged value or retired encryption key can always be recovered.
    updated = StaffTotp.objects.filter(user=user).update(
        secret=secret,
        last_used_step=None,
        backup_codes=hashed,
        updated_at=timezone.now(),
    )
    if not updated:
        StaffTotp.objects.create(
            user=user,
            secret=secret,
            last_used_step=None,
            backup_codes=hashed,
        )
    return secret, formatted


def consume_code(record: StaffTotp, raw_code: str, *, at: float | None = None) -> tuple[bool, bool]:
    """Verify and consume a TOTP or backup code on a locked StaffTotp row.

    Returns `(matched, used_backup_code)`. Raises `ValueError` if the stored secret is malformed.
    """
    normalized = normalize_code(raw_code)
    # Always validate that the secret is intact so a damaged key never lets a backup code bypass detection.
    decode_secret(record.secret)

    step = matching_step(record.secret, normalized, last_used_step=record.last_used_step, at=at)
    if step is not None:
        record.last_used_step = step
        record.save(update_fields=["last_used_step", "updated_at"])
        return True, False

    slot = verify_backup_code(record.backup_codes or {}, normalized)
    if slot is not None:
        updated = dict(record.backup_codes)
        updated[slot] = None
        record.backup_codes = updated
        record.save(update_fields=["backup_codes", "updated_at"])
        return True, True

    return False, False
