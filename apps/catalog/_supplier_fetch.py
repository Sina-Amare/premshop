"""Isolated stdlib HTTPS fetcher for the supplier product list.

Run as a short-lived subprocess by `apps.catalog.supplier_feed` so the parent
can enforce a hard wall-clock deadline across DNS, TLS, headers, and body reads.
Imports only Python's standard library and has no database or Django access.
"""

from __future__ import annotations

import base64
import http.client
import json
import ssl
import sys
from urllib.parse import urlsplit

CHUNK_SIZE = 16_384
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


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
        max_bytes = int(params["max_bytes"])
        timeout = float(params["timeout"])
    except ValueError, KeyError, TypeError:
        _emit({"status": 0, "error_code": "invalid_config"})
        return 0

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
        conn.request(
            "GET",
            parsed.path,
            headers={
                header_name: api_key,
                "Accept": "application/json",
                "User-Agent": "PremShop/1.0",
                "Connection": "close",
            },
        )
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
