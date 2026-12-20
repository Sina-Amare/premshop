"""Isolated stdlib HTTPS fetcher for the supplier product list.

Run as a short-lived subprocess by `apps.catalog.supplier_feed` so the parent
can enforce a hard wall-clock deadline across DNS, TLS, headers, and body reads.
Imports only Python's standard library and has no database or Django access.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import secrets
import ssl
import sys
import time
from urllib.parse import urlencode, urlsplit

CHUNK_SIZE = 16_384
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
ALLOWED_AUTH_PREFIXES = frozenset({"", "Bearer "})
ALLOWED_AUTH_SCHEMES = frozenset({"", "header", "bearer", "hmac_sha256"})
ALLOWED_QUERY_PARAMS = frozenset(
    {
        "page",
        "limit",
        "offset",
        "cursor",
        "lang",
        "currency",
        "in_stock",
        "purchasable",
        "include_note",
    }
)
_FORBIDDEN_PARAM_SUBSTRINGS = ("key", "token", "secret", "auth", "pass")


def sign_hmac_sha256_request(
    *,
    method: str,
    request_target: str,
    timestamp: str,
    nonce: str,
    body: bytes = b"",
    api_secret: str,
) -> str:
    """Compute canonical lowercase hex HMAC-SHA256 request signature."""
    body_sha = hashlib.sha256(body).hexdigest()
    canonical = "\n".join((method.upper(), request_target, timestamp, nonce, body_sha))
    return hmac.new(
        api_secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _emit(payload: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")))
    sys.stdout.flush()


def main() -> int:
    try:
        raw_in = sys.stdin.read()
        params = json.loads(raw_in)
        url = str(params["url"])
        header_name = str(params["header_name"])
        api_key = str(params["api_key"])
        auth_prefix = str(params.get("auth_prefix", ""))
        auth_scheme = str(params.get("auth_scheme", "")).strip().lower()
        api_secret = str(params.get("api_secret", ""))
        raw_query_params = params.get("query_params")
        max_bytes = int(params["max_bytes"])
        timeout = float(params["timeout"])
    except ValueError, KeyError, TypeError:
        _emit({"status": 0, "error_code": "invalid_config"})
        return 0

    if (
        auth_prefix not in ALLOWED_AUTH_PREFIXES
        or auth_scheme not in ALLOWED_AUTH_SCHEMES
        or not api_key
        or not header_name
    ):
        _emit({"status": 0, "error_code": "invalid_config"})
        return 0
    if auth_scheme == "hmac_sha256" and (not api_secret or auth_prefix):
        _emit({"status": 0, "error_code": "invalid_config"})
        return 0
    if (
        any(ch in header_name for ch in "\r\n: ")
        or any(ch in api_key for ch in "\r\n")
        or any(ch in api_secret for ch in "\r\n")
    ):
        _emit({"status": 0, "error_code": "invalid_config"})
        return 0

    clean_query: list[tuple[str, str]] = []
    if raw_query_params is not None:
        if not isinstance(raw_query_params, dict) or len(raw_query_params) > 16:
            _emit({"status": 0, "error_code": "invalid_config"})
            return 0
        for qk, qv in sorted(raw_query_params.items()):
            if not isinstance(qk, str) or qk not in ALLOWED_QUERY_PARAMS:
                _emit({"status": 0, "error_code": "invalid_config"})
                return 0
            if any(bad in qk.lower() for bad in _FORBIDDEN_PARAM_SUBSTRINGS):
                _emit({"status": 0, "error_code": "invalid_config"})
                return 0
            if isinstance(qv, bool) or not isinstance(qv, (str, int)):
                _emit({"status": 0, "error_code": "invalid_config"})
                return 0
            qval = str(qv)
            if (
                not qval
                or len(qval) > 256
                or any(ch in qval for ch in "\x00\r\n")
                or (api_key and api_key in qval)
                or (api_secret and api_secret in qval)
            ):
                _emit({"status": 0, "error_code": "invalid_config"})
                return 0
            clean_query.append((qk, qval))

    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.path
        or parsed.path == "/"
        or not parsed.path.startswith("/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        _emit({"status": 0, "error_code": "invalid_config"})
        return 0

    conn: http.client.HTTPSConnection | None = None
    try:
        context = ssl.create_default_context()
        conn = http.client.HTTPSConnection(
            parsed.hostname,
            parsed.port or 443,
            timeout=timeout,
            context=context,
        )
        target = f"{parsed.path}?{urlencode(clean_query)}" if clean_query else parsed.path
        headers = {
            header_name: f"{auth_prefix}{api_key}",
            "Accept": "application/json",
            "User-Agent": "PremShop/1.0",
            "Connection": "close",
        }
        if auth_scheme == "hmac_sha256":
            ts = str(int(time.time()))
            nonce = secrets.token_hex(16)
            headers["X-Timestamp"] = ts
            headers["X-Nonce"] = nonce
            headers["X-Signature"] = sign_hmac_sha256_request(
                method="GET",
                request_target=target,
                timestamp=ts,
                nonce=nonce,
                body=b"",
                api_secret=api_secret,
            )
        conn.request("GET", target, headers=headers)
        response = conn.getresponse()
        status = response.status
        if status in REDIRECT_STATUSES:
            _emit({"status": status, "error_code": "redirect_refused"})
            return 0
        if status in (401, 403):
            _emit({"status": status, "error_code": "auth_failed"})
            return 0
        if status == 429:
            retry_after = response.getheader("Retry-After") or ""
            _emit({"status": 429, "retry_after": retry_after, "error_code": "rate_limited"})
            return 0
        if status != 200:
            _emit({"status": status, "error_code": "upstream_error"})
            return 0

        declared_length: int | None = None
        transfer_encoding = (response.getheader("Transfer-Encoding") or "").lower()
        if "chunked" not in transfer_encoding:
            raw_lengths = response.headers.get_all("Content-Length") or []
            if raw_lengths:
                parsed_lengths: set[int] = set()
                for entry in raw_lengths:
                    for part in entry.split(","):
                        token = part.strip()
                        if not token.isascii() or not token.isdigit() or len(token) > 15:
                            _emit({"status": 200, "error_code": "invalid_payload"})
                            return 0
                        parsed_lengths.add(int(token))
                if len(parsed_lengths) != 1:
                    _emit({"status": 200, "error_code": "invalid_payload"})
                    return 0
                declared_length = next(iter(parsed_lengths))
                if declared_length > max_bytes:
                    _emit({"status": 200, "error_code": "invalid_payload"})
                    return 0

        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                _emit({"status": 200, "error_code": "invalid_payload"})
                return 0
            chunks.append(chunk)
        if declared_length is not None and total != declared_length:
            _emit({"status": 200, "error_code": "incomplete_feed"})
            return 0
        if getattr(response, "length", None) not in (None, 0):
            _emit({"status": 200, "error_code": "incomplete_feed"})
            return 0
        body = b"".join(chunks)
        _emit(
            {
                "status": 200,
                "body_b64": base64.b64encode(body).decode("ascii"),
                "error_code": "",
            }
        )
        return 0
    except TimeoutError:
        _emit({"status": 0, "error_code": "timeout"})
        return 0
    except http.client.IncompleteRead:
        _emit({"status": 200, "error_code": "incomplete_feed"})
        return 0
    except OSError, http.client.HTTPException, ssl.SSLError:
        _emit({"status": 0, "error_code": "upstream_error"})
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
