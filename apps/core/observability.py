"""Error-report scrubbing.

This module holds the last line of defence before an error report leaves the
process (ADR-0007, ADR-0015): no credential, token, or customer input may
appear in it. Pure Python with no Django imports, so settings can use it
before the app registry is ready.

Data minimisation is the principle: never send a third party more than it
needs. The scrubber walks the whole event, so a secret nested three levels
deep in a local variable is redacted the same as one in a form field.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import traceback
from copy import copy
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Type-checking only, so this module stays importable from settings before
    # anything else is loaded — and remains a plain, independently testable
    # function at runtime.
    from sentry_sdk.types import Event, Hint

REDACTED = "[redacted]"

#: Any key whose name *contains* one of these (case-insensitive) is redacted.
#: Only unambiguous words belong here — a substring match is greedy.
SENSITIVE_KEY_PARTS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "otp",
    "totp",
    "backup_code",
    "recovery_code",
    "authorization",
    "cookie",
    "csrf",
    "api_key",
    "apikey",
    "buyer_key",
    "reseller_key",
    "supplier_api_key",
    "credential",
    "customer_input",
    "bank_ref",
    "delivery_field",
    "card_number",
    "cvv",
    "sheba",
    "iban",
)

#: Words matched at key *boundaries* (`decrypted_value` hits, `values` does not).
#: Sentry nests every exception under `exception.values`, so a plain substring
#: rule on "value" would shred the report and leave us blind to the error —
#: while a credential really does arrive in keys like `decrypted_value`.
SENSITIVE_KEY_WORDS: frozenset[str] = frozenset(
    {
        "value",  # DeliveryField.value — the credential itself
        "auth",
        "session",
        "sessionid",
        "pin",
    }
)

#: Matched only as the entire key. "code" alone is an OTP; `status_code` and
#: `country_code` are diagnostics worth keeping.
SENSITIVE_KEY_EXACT: frozenset[str] = frozenset({"code"})

_WORD_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

#: Single-use delivery links are bearer capabilities (ADR-0008): a full URL in
#: an error report would let anyone holding the report open the credential view.
_PRIVATE_LINK_RE = re.compile(r"((?:/|%2f)(?:d|track)(?:/|%2f))[^/\s?\"'&#]+", re.IGNORECASE)
# A Telegram bot token, `<bot id>:<secret>`; the Bot API puts it in every request URL.
_BOT_TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")

_MAX_DEPTH = 12


def _key_words(key: str) -> set[str]:
    """Split a key into its words: `decryptedValue` and `decrypted_value` alike."""
    spaced = _CAMEL_BOUNDARY_RE.sub("_", key)
    return {word for word in _WORD_SPLIT_RE.split(spaced.lower()) if word}


_SLOT_SECRET_RE = re.compile(r"^SUPPLIER_SLOT_[A-Z0-9_]+_API_(?:KEY|SECRET)$")
_SLOT_AUTH_HEADER_RE = re.compile(r"^SUPPLIER_SLOT_[A-Z0-9_]+_AUTH_HEADER$")


def _configured_supplier_secrets() -> tuple[set[str], set[str]]:
    """Return configured supplier header names (lowercased) and live secret values."""
    headers: set[str] = set()
    values: set[str] = set()
    env_header = os.environ.get("SUPPLIER_API_KEY_HEADER", "").strip().lower()
    if env_header:
        headers.add(env_header)
    env_key = os.environ.get("SUPPLIER_API_KEY", "").strip()
    if env_key:
        values.add(env_key)
    for name, raw_val in os.environ.items():
        if _SLOT_SECRET_RE.fullmatch(name):
            cleaned = raw_val.strip()
            if cleaned:
                values.add(cleaned)
        elif _SLOT_AUTH_HEADER_RE.fullmatch(name):
            cleaned = raw_val.strip().lower()
            if cleaned:
                headers.add(cleaned)
    # Read Django settings only if already configured, preserving zero top-level Django imports.
    django_conf = sys.modules.get("django.conf")
    if django_conf is not None:
        settings_obj = getattr(django_conf, "settings", None)
        if settings_obj is not None and getattr(settings_obj, "configured", False):
            hdr = str(getattr(settings_obj, "SUPPLIER_API_KEY_HEADER", "") or "").strip().lower()
            if hdr:
                headers.add(hdr)
            key = str(getattr(settings_obj, "SUPPLIER_API_KEY", "") or "").strip()
            if key:
                values.add(key)
            connections = getattr(settings_obj, "SUPPLIER_CONNECTIONS", None)
            if isinstance(connections, dict):
                for entry in connections.values():
                    if not isinstance(entry, dict):
                        continue
                    slot_hdr = str(entry.get("auth_header", "") or "").strip().lower()
                    if slot_hdr:
                        headers.add(slot_hdr)
                    for name in ("api_key", "api_secret"):
                        secret = str(entry.get(name, "") or "").strip()
                        if secret:
                            values.add(secret)
    return headers, values


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in SENSITIVE_KEY_EXACT:
        return True
    normalized = lowered.replace("-", "_")
    if any(part in normalized for part in SENSITIVE_KEY_PARTS):
        return True
    headers, _ = _configured_supplier_secrets()
    if lowered in headers:
        return True
    return bool(_key_words(key) & SENSITIVE_KEY_WORDS)


def _secret_encoded_pattern(secret: str) -> re.Pattern[str]:
    """Match a configured secret verbatim or with single/double URL percent-encoding."""
    parts: list[str] = []
    for ch in secret:
        raw_bytes = ch.encode("utf-8")
        encoded = "".join(f"%(?:25)?{b:02x}" for b in raw_bytes)
        if ch == " ":
            parts.append(rf"(?: |\+|(?i:{encoded}))")
        else:
            parts.append(rf"(?:{re.escape(ch)}|(?i:{encoded}))")
    return re.compile("".join(parts))


def redact_url(text: str) -> str:
    """Remove delivery and tracking tokens, including encoded return links, bot tokens,
    and any live configured supplier key (raw or URL-percent-encoded)."""

    def unescape(match: re.Match[str]) -> str:
        character = chr(int(match[1], 16))
        return (
            character
            if character.isascii() and (character.isalnum() or character in "/_-%")
            else match[0]
        )

    decoded = text
    for _ in range(2):
        decoded = re.sub(r"%([0-9a-f]{2})", unescape, decoded, flags=re.IGNORECASE)
    source = decoded if _PRIVATE_LINK_RE.search(decoded) else text
    redacted = _BOT_TOKEN_RE.sub(REDACTED, _PRIVATE_LINK_RE.sub(r"\1" + REDACTED, source))
    _, secrets = _configured_supplier_secrets()
    for secret in sorted(secrets, key=len, reverse=True):
        if secret in redacted:
            redacted = redacted.replace(secret, REDACTED)
        if "%" in redacted or "+" in redacted:
            redacted = _secret_encoded_pattern(secret).sub(REDACTED, redacted)
    return redacted


class PrivateLinkFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        sanitized = copy(record)
        sanitized.msg = redact_url(record.getMessage())
        sanitized.args = ()
        if record.exc_info:
            sanitized.exc_text = redact_url("".join(traceback.format_exception(*record.exc_info)))
        elif record.exc_text:
            sanitized.exc_text = redact_url(record.exc_text)
        if record.stack_info:
            sanitized.stack_info = redact_url(record.stack_info)
        return sanitized


def scrub(data: Any, *, _depth: int = 0) -> Any:
    """Recursively redact sensitive keys and delivery-link tokens."""
    if _depth > _MAX_DEPTH:
        return REDACTED
    if isinstance(data, dict):
        scrubbed_dict: dict[Any, Any] = {}
        for key, value in data.items():
            key_str = str(key)
            clean_key: Any = redact_url(key) if isinstance(key, str) else key
            if _is_sensitive_key(key_str):
                scrubbed_dict[clean_key] = REDACTED
            else:
                scrubbed_dict[clean_key] = scrub(value, _depth=_depth + 1)
        return scrubbed_dict
    if isinstance(data, (list, tuple)):
        scrubbed = [scrub(item, _depth=_depth + 1) for item in data]
        return tuple(scrubbed) if isinstance(data, tuple) else scrubbed
    if isinstance(data, str):
        return redact_url(data)
    return data


def sentry_options(*, dsn: str, environment: str, release: str = "") -> dict[str, Any]:
    """The one definition of how error reports are sent (prod.py passes it to
    `sentry_sdk.init`). Tests initialise the SDK from this same function, so what
    they prove about an error report is what production would actually send.

    Worth knowing: the SDK's default logging integration turns a log record at
    ERROR or above into an event, and anything below into a breadcrumb only —
    context attached to some other error, never an issue of its own.
    """
    return {
        "dsn": dsn,
        "environment": environment,
        # The image's commit; None lets the SDK fall back to its own detection.
        "release": release or None,
        # Never attach user identity or request bodies (ADR-0007).
        "send_default_pii": False,
        "include_local_variables": False,
        "max_request_body_size": "never",
        "before_send": scrub_event,
        "traces_sample_rate": 0.0,
    }


def scrub_event(event: Event, hint: Hint | None = None) -> Event:
    """`before_send` hook: scrub an error event and drop request bodies entirely.

    Returning the event (rather than None) keeps the report — we want to know
    the error happened, just never what secret was in flight when it did.
    """
    scrubbed: Any = scrub(event)
    request = scrubbed.get("request")
    if isinstance(request, dict):
        # Belt and braces: max_request_body_size="never" should already prevent
        # this, but a body here would be the single worst leak in the system.
        request.pop("data", None)
        request.pop("cookies", None)
        if isinstance(request.get("url"), str):
            request["url"] = redact_url(request["url"])
    return scrubbed
