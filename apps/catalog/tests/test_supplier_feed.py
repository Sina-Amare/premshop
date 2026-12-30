"""Settings, model constraints, feed transport, concurrency, validation, CLI, and panel
tests for the read-only supplier catalog."""

from __future__ import annotations

import datetime
import io
import ipaddress
import json
import socket
import ssl
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, close_old_connections, transaction
from django.utils import timezone


def _drain_supplier_jobs() -> int:
    from apps.catalog import supplier_feed
    from apps.catalog.models import SupplierRefreshJob

    ran = 0
    for job in SupplierRefreshJob.objects.filter(status=SupplierRefreshJob.Status.QUEUED).order_by(
        "id"
    ):
        supplier_feed.run_supplier_refresh_job(job.pk)
        ran += 1
    return ran


def _synthetic_item(
    idx: int = 1,
    *,
    product_id: str | None = None,
    name: str | None = None,
    description: str = "Standard plan notes.",
    product_type: str = "account",
    amount: Any = 10.0,
    currency: str = "USD",
    available: Any = 5,
    include_available: bool = True,
    sold: int = 10,
    promotions: list[Any] | None = None,
    purchase_requirements: dict[str, Any] | None = None,
) -> dict[str, Any]:
    availability: dict[str, Any] = {"sold": sold}
    if include_available:
        availability["available"] = available
    return {
        "productId": product_id or f"item-{idx:03d}",
        "name": name or f"ChatGPT Plus 1 Month ({idx}) - 28D warranty",
        "description": description,
        "productType": product_type,
        "price": {"amount": amount, "currency": currency},
        "availability": availability,
        "promotions": promotions if promotions is not None else [],
        "purchaseRequirements": (
            purchase_requirements if purchase_requirements is not None else {}
        ),
    }


def _synthetic_payload(items: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "success": True,
        "lang": "en",
        "walletCurrency": "USD",
        "products": items if items is not None else [_synthetic_item(1)],
        **extra,
    }


def _make_local_tls_cert(
    tmp_path: Path,
    *,
    address: str = "127.0.0.1",
    lasts: datetime.timedelta = datetime.timedelta(hours=1),
) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + lasts)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address(address))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class TestSupplierSettings:
    @pytest.mark.parametrize(
        "raw",
        [
            "http://supplier.example/api/products",
            "https://supplier.example",
            "https://supplier.example/",
            "https://supplier.example/api/products?key=abc",
            "https://supplier.example/api/products#frag",
            "https://user:pass@supplier.example/api/products",
            "ftp://supplier.example/api/products",
        ],
    )
    def test_invalid_supplier_products_url_is_rejected(self, raw: str) -> None:
        from config.settings.base import supplier_products_url

        with pytest.raises(ImproperlyConfigured):
            supplier_products_url(raw)

    def test_valid_and_blank_supplier_products_url(self) -> None:
        from config.settings.base import supplier_products_url

        assert supplier_products_url("") == ""
        assert (
            supplier_products_url(" https://supplier.example/v1/products ")
            == "https://supplier.example/v1/products"
        )

    @pytest.mark.parametrize("raw", ["Bad Header", "X-Key\r\nInjected: 1", "X:Key", ""])
    def test_invalid_supplier_header_name_is_rejected(self, raw: str) -> None:
        from config.settings.base import supplier_header_name

        with pytest.raises(ImproperlyConfigured):
            supplier_header_name(raw)

    def test_valid_supplier_header_name(self) -> None:
        from config.settings.base import supplier_header_name

        assert supplier_header_name("X-Api-Key") == "X-Api-Key"

    def test_supplier_slots_keep_hyphen_and_underscore_profile_keys_distinct(self) -> None:
        from config.settings.base import parse_supplier_connections

        environ = {
            "SUPPLIER_SLOTS": "SLOT_HYPHEN,SLOT_UNDER",
            "SUPPLIER_SLOT_SLOT_HYPHEN_KEY": "shop-a",
            "SUPPLIER_SLOT_SLOT_HYPHEN_ADAPTER": "buyer_envelope_v2",
            "SUPPLIER_SLOT_SLOT_HYPHEN_PRODUCTS_URL": "https://a.example/v2/products",
            "SUPPLIER_SLOT_SLOT_HYPHEN_BALANCE_URL": "https://a.example/v2/balance",
            "SUPPLIER_SLOT_SLOT_HYPHEN_API_KEY": "key-hyphen",
            "SUPPLIER_SLOT_SLOT_HYPHEN_AUTH_HEADER": "X-Buyer-Key",
            "SUPPLIER_SLOT_SLOT_UNDER_KEY": "shop_a",
            "SUPPLIER_SLOT_SLOT_UNDER_ADAPTER": "dual_currency_v1",
            "SUPPLIER_SLOT_SLOT_UNDER_PRODUCTS_URL": "https://b.example/v1/products",
            "SUPPLIER_SLOT_SLOT_UNDER_API_KEY": "key-under",
            "SUPPLIER_SLOT_SLOT_UNDER_AUTH_SCHEME": "bearer",
        }
        connections = parse_supplier_connections(environ)
        assert set(connections.keys()) == {"shop-a", "shop_a"}
        assert connections["shop-a"]["api_key"] == "key-hyphen"
        assert connections["shop-a"]["auth_header"] == "X-Buyer-Key"
        assert connections["shop-a"]["auth_scheme"] == "header"
        assert connections["shop-a"]["balance_url"] == "https://a.example/v2/balance"
        assert connections["shop_a"]["api_key"] == "key-under"
        assert connections["shop_a"]["auth_header"] == "Authorization"
        assert connections["shop_a"]["auth_scheme"] == "bearer"

    @pytest.mark.parametrize(
        "extra_env",
        [
            {
                "SUPPLIER_SLOTS": "ONE,TWO",
                "SUPPLIER_SLOT_ONE_KEY": "dup-shop",
                "SUPPLIER_SLOT_ONE_ADAPTER": "buyer_envelope_v2",
                "SUPPLIER_SLOT_ONE_PRODUCTS_URL": "https://a.example/v2/products",
                "SUPPLIER_SLOT_ONE_API_KEY": "k1",
                "SUPPLIER_SLOT_TWO_KEY": "dup-shop",
                "SUPPLIER_SLOT_TWO_ADAPTER": "buyer_envelope_v2",
                "SUPPLIER_SLOT_TWO_PRODUCTS_URL": "https://b.example/v2/products",
                "SUPPLIER_SLOT_TWO_API_KEY": "k2",
            },
            {
                "SUPPLIER_PRODUCTS_URL": "https://legacy.example/v2/products",
                "SUPPLIER_API_KEY": "k-legacy",
                "SUPPLIER_SLOTS": "ONE",
                "SUPPLIER_SLOT_ONE_KEY": "primary",
                "SUPPLIER_SLOT_ONE_ADAPTER": "buyer_envelope_v2",
                "SUPPLIER_SLOT_ONE_PRODUCTS_URL": "https://a.example/v2/products",
                "SUPPLIER_SLOT_ONE_API_KEY": "k1",
            },
            {
                "SUPPLIER_SLOTS": "ONE",
                "SUPPLIER_SLOT_ONE_KEY": "shop-x",
                "SUPPLIER_SLOT_ONE_ADAPTER": "buyer_envelope_v2",
                "SUPPLIER_SLOT_ONE_PRODUCTS_URL": "https://a.example/v2/products",
                "SUPPLIER_SLOT_ONE_API_KEY": "k1",
                "SUPPLIER_SLOT_ONE_AUTH_SCHEME": "query",
            },
            {
                "SUPPLIER_SLOTS": "ONE",
                "SUPPLIER_SLOT_ONE_KEY": "shop-x",
                "SUPPLIER_SLOT_ONE_ADAPTER": "unknown_adapter",
                "SUPPLIER_SLOT_ONE_PRODUCTS_URL": "https://a.example/v2/products",
                "SUPPLIER_SLOT_ONE_API_KEY": "k1",
            },
            {
                "SUPPLIER_SLOTS": "ONE",
                "SUPPLIER_SLOT_ONE_KEY": "shop-x",
                "SUPPLIER_SLOT_ONE_ADAPTER": "buyer_envelope_v2",
                "SUPPLIER_SLOT_ONE_PRODUCTS_URL": "http://insecure.example/v2/products",
                "SUPPLIER_SLOT_ONE_API_KEY": "k1",
            },
            {
                "SUPPLIER_SLOTS": "ONE",
                "SUPPLIER_SLOT_ONE_KEY": "shop-x",
                "SUPPLIER_SLOT_ONE_ADAPTER": "buyer_envelope_v2",
                "SUPPLIER_SLOT_ONE_PRODUCTS_URL": "https://a.example/v2/products",
                "SUPPLIER_SLOT_ONE_API_KEY": "k1",
                "SUPPLIER_SLOT_ONE_AUTH_SCHEME": "bearer",
                "SUPPLIER_SLOT_ONE_AUTH_HEADER": "X-Wrong",
            },
        ],
    )
    def test_invalid_supplier_slot_configurations_fail_closed(
        self, extra_env: dict[str, str]
    ) -> None:
        from config.settings.base import parse_supplier_connections

        with pytest.raises(ImproperlyConfigured):
            parse_supplier_connections(extra_env)


@pytest.mark.django_db
class TestSupplierSnapshotModel:
    @pytest.mark.parametrize("rate", [Decimal("0"), Decimal("-5"), Decimal("100000001")])
    def test_usdt_rate_check_constraint_rejects_out_of_bounds(self, rate: Decimal) -> None:
        from apps.catalog.models import SupplierSnapshot

        with pytest.raises(IntegrityError), transaction.atomic():
            SupplierSnapshot.objects.create(key="primary", usdt_rate_toman=rate)

    @pytest.mark.parametrize("rate", [None, Decimal("1"), Decimal("100000000")])
    def test_usdt_rate_check_constraint_accepts_valid_values(self, rate: Decimal | None) -> None:
        from apps.catalog.models import SupplierSnapshot

        snap = SupplierSnapshot.objects.create(key=f"k-{rate}", usdt_rate_toman=rate)
        assert snap.usdt_rate_toman == rate


def _start_tls_server(cert_path: Path, key_path: Path, handler: Any) -> tuple[int, threading.Event]:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    raw_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    raw_sock.bind(("127.0.0.1", 0))
    port = raw_sock.getsockname()[1]
    raw_sock.listen(5)
    raw_sock.settimeout(0.2)
    stop = threading.Event()

    def serve() -> None:
        try:
            while not stop.is_set():
                try:
                    client_sock, _ = raw_sock.accept()
                except TimeoutError:
                    continue
                try:
                    with ctx.wrap_socket(client_sock, server_side=True) as tls_sock:
                        handler(tls_sock)
                except OSError:
                    pass
        finally:
            raw_sock.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return port, stop


class TestSubprocessTransport:
    def test_connection_close_header_auth_and_no_query_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.supplier_feed import fetch_upstream_products

        cert_path, key_path = _make_local_tls_cert(tmp_path)
        seen_request: list[str] = []
        body = json.dumps(_synthetic_payload([_synthetic_item(1)])).encode()

        def handle(conn: ssl.SSLSocket) -> None:
            raw = conn.recv(4096).decode("latin1")
            seen_request.append(raw)
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            conn.sendall(response)

        port, stop = _start_tls_server(cert_path, key_path, handle)
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
        try:
            res = fetch_upstream_products(
                url=f"https://127.0.0.1:{port}/api/products",
                header_name="X-Feed-Key",
                api_key="test-secret-001",
                timeout=5.0,
            )
        finally:
            stop.set()

        assert res.error_code == ""
        assert res.status == 200
        assert res.body == body
        assert seen_request
        head = seen_request[0]
        assert head.startswith("GET /api/products HTTP/1.1\r\n")
        assert "test-secret-001" not in head.splitlines()[0]
        assert "x-feed-key: test-secret-001" in head.lower()

    @pytest.mark.parametrize("direct", ["", "127.0.0.1"], ids=["relayed", "named as direct"])
    def test_a_supplier_is_reached_through_the_relay_unless_named_as_direct(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direct: str
    ) -> None:
        from apps.catalog.supplier_feed import fetch_upstream_products

        cert_path, key_path = _make_local_tls_cert(tmp_path)
        relay = socket.create_server(("127.0.0.1", 0))
        asked: list[bytes] = []

        def carry(source: socket.socket, target: socket.socket) -> None:
            while data := source.recv(65536):
                target.sendall(data)

        def tunnel() -> None:
            line, _ = relay.accept()
            asked.append(line.recv(4096))
            with line, socket.create_connection(("127.0.0.1", port)) as supplier:
                line.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                threading.Thread(target=carry, args=(line, supplier), daemon=True).start()
                carry(supplier, line)
                line.shutdown(socket.SHUT_RDWR)

        def handle(conn: ssl.SSLSocket) -> None:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{}")

        port, stop = _start_tls_server(cert_path, key_path, handle)
        threading.Thread(target=tunnel, daemon=True).start()
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
        for name in ("HTTPS_PROXY", "https_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{relay.getsockname()[1]}")
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(name, direct)
        try:
            res = fetch_upstream_products(
                url=f"https://127.0.0.1:{port}/api/products",
                header_name="X-Feed-Key",
                api_key="test-secret-001",
                timeout=5.0,
            )
        finally:
            stop.set()
            relay.close()

        assert (res.error_code, res.body) == ("", b"{}")
        if direct:
            assert not asked
        else:
            [line] = asked
            assert line.startswith(f"CONNECT 127.0.0.1:{port} ".encode())
            assert b"test-secret-001" not in line, "the relay's side of it is not encrypted"

    def test_redirects_are_refused_without_following(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.supplier_feed import fetch_upstream_products

        cert_path, key_path = _make_local_tls_cert(tmp_path)
        hits = 0

        def handle(conn: ssl.SSLSocket) -> None:
            nonlocal hits
            hits += 1
            conn.recv(4096)
            conn.sendall(
                b"HTTP/1.1 302 Found\r\n"
                b"Location: https://127.0.0.1/other\r\n"
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )

        port, stop = _start_tls_server(cert_path, key_path, handle)
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
        try:
            res = fetch_upstream_products(
                url=f"https://127.0.0.1:{port}/api/products",
                header_name="X-Feed-Key",
                api_key="test-secret-001",
                timeout=5.0,
            )
        finally:
            stop.set()

        assert hits == 1
        assert res.error_code == "redirect_refused"

    def test_slow_headers_exceeding_deadline_are_killed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.supplier_feed import fetch_upstream_products

        cert_path, key_path = _make_local_tls_cert(tmp_path)

        def handle(conn: ssl.SSLSocket) -> None:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\n")
            for idx in range(25):
                time.sleep(0.08)
                conn.sendall(f"X-Drip-{idx}: value\r\n".encode())
            conn.sendall(b"\r\n{}")

        port, stop = _start_tls_server(cert_path, key_path, handle)
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
        started = time.monotonic()
        try:
            res = fetch_upstream_products(
                url=f"https://127.0.0.1:{port}/api/products",
                header_name="X-Feed-Key",
                api_key="test-secret-001",
                timeout=0.5,
            )
        finally:
            stop.set()

        elapsed = time.monotonic() - started
        assert res.error_code == "timeout"
        assert elapsed < 2.0

    def test_slow_body_exceeding_deadline_are_killed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.supplier_feed import fetch_upstream_products

        cert_path, key_path = _make_local_tls_cert(tmp_path)

        def handle(conn: ssl.SSLSocket) -> None:
            conn.recv(4096)
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n"
            )
            for _ in range(25):
                time.sleep(0.08)
                conn.sendall(b" ")

        port, stop = _start_tls_server(cert_path, key_path, handle)
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
        started = time.monotonic()
        try:
            res = fetch_upstream_products(
                url=f"https://127.0.0.1:{port}/api/products",
                header_name="X-Feed-Key",
                api_key="test-secret-001",
                timeout=0.5,
            )
        finally:
            stop.set()

        elapsed = time.monotonic() - started
        assert res.error_code == "timeout"
        assert elapsed < 2.0

    @pytest.mark.django_db
    def test_truncated_content_length_response_is_rejected_and_preserves_cache(
        self, tmp_path: Path, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import SupplierFeedError, refresh_snapshot

        cert_path, key_path = _make_local_tls_cert(tmp_path)
        body = json.dumps(_synthetic_payload([_synthetic_item(1)])).encode()
        declared_length = len(body) + 32

        def handle(conn: ssl.SSLSocket) -> None:
            conn.recv(4096)
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {declared_length}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            conn.sendall(response)

        existing_fetched = timezone.now() - datetime.timedelta(hours=1)
        SupplierSnapshot.objects.create(
            key="primary",
            items=[{"product_id": "keep-1", "name": "Keep"}],
            item_count=1,
            currency="USD",
            fetched_at=existing_fetched,
        )

        port, stop = _start_tls_server(cert_path, key_path, handle)
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
        settings.SUPPLIER_PRODUCTS_URL = f"https://127.0.0.1:{port}/api/products"
        settings.SUPPLIER_API_KEY = "test-secret-001"
        try:
            with pytest.raises(SupplierFeedError) as exc:
                refresh_snapshot()
        finally:
            stop.set()

        assert exc.value.code == "incomplete_feed"
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.items == [{"product_id": "keep-1", "name": "Keep"}]
        assert snap.fetched_at == existing_fetched
        assert snap.last_error_code == "incomplete_feed"
        assert snap.refresh_token == ""


class TestRetryAfterAndParsing:
    def test_retry_after_honors_delta_and_http_date_up_to_an_hour_and_fallback(self) -> None:
        from apps.catalog.supplier_feed import parse_retry_after

        now = datetime.datetime(2026, 12, 13, 12, 0, 0, tzinfo=datetime.UTC)
        assert parse_retry_after("120", now=now) == 120
        assert parse_retry_after("43200", now=now) == 3600
        assert parse_retry_after("9" * 40, now=now) == 3600
        assert parse_retry_after("Sun, 13 Dec 2026 12:30:00 GMT", now=now) == 1800
        assert parse_retry_after("Sun, 13 Dec 2026 22:00:00 GMT", now=now) == 3600
        assert parse_retry_after("", now=now) == 60
        assert parse_retry_after("0", now=now) == 60
        assert parse_retry_after("nonsense", now=now) == 60
        assert parse_retry_after("Sun, 13 Dec 2026 11:00:00 GMT", now=now) == 60

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", None),
            ("   ", None),
            ("95000", 95000),
            ("95,000", 95000),
            ("۹۵۰۰۰", 95000),
            ("۹۵٬۰۰۰", 95000),
            ("٩٥٠٠٠", 95000),
            ("٩٥٬٠٠٠", 95000),
            ("1,000,000", 1_000_000),
        ],
    )
    def test_parse_toman_rate_valid(self, raw: str, expected: int | None) -> None:
        from apps.catalog.supplier_feed import parse_toman_rate

        assert parse_toman_rate(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "0",
            "-50",
            "1,5",
            "1 5",
            "95 000",
            "५०",
            "５０",
            "9" * 5000,
            "95,00",
            "1,,000",
            "100000001",
            "12.5",
            "abc",
        ],
    )
    def test_parse_toman_rate_invalid(self, raw: str) -> None:
        from apps.catalog.supplier_feed import parse_toman_rate

        with pytest.raises(ValidationError):
            parse_toman_rate(raw)

    def test_estimate_toman_exact_half_up_and_zero_rounding(self) -> None:
        from apps.catalog.supplier_feed import estimate_toman

        assert estimate_toman("0.29", 50) == 15
        assert estimate_toman("0.01", 10) == 0
        assert estimate_toman("10.01", 92000) == 920920
        assert estimate_toman("10.01", None) is None

    def test_warranty_extraction_separates_full_term_and_flags_conditional(self) -> None:
        from apps.catalog.supplier_feed import extract_warranty

        w1 = extract_warranty("ChatGPT Plus 1 Month (28D warranty)", "Full support for 1 month.")
        assert w1.bucket == "days_28_plus"
        assert "28D" in w1.summary

        w2 = extract_warranty("Claude API 1 Day - full warranty", "Valid for 1 day.")
        assert w2.bucket == "full_term"

        w3 = extract_warranty(
            "ChatGPT Plus 1 Month (28D warranty)",
            "- Warranty: 1 month\n- No warranty for Codex & tools",
        )
        assert w3.bucket == "conditional"
        assert "No warranty" in w3.summary or "28D" in w3.summary

        w4 = extract_warranty("Starter Plan 1 Month (No Warranty)", "")
        assert w4.bucket == "none"

        w5 = extract_warranty("Plan 1 Month (24H Warranty)", "24h replacement.")
        assert w5.bucket == "short"

    def test_warranty_conflicts_within_same_bucket_and_office_365_digits_preserved(self) -> None:
        from apps.catalog.supplier_feed import extract_warranty

        conflict = extract_warranty("Plan 1 Month (28D warranty)", "Warranty: 60 days replacement.")
        assert conflict.bucket == "conditional"
        assert "28D warranty" in conflict.summary
        assert "Warranty: 60 days" in conflict.summary
        assert conflict.min_days == 28

        excl = extract_warranty(
            "Business Suite 1 Month (28D warranty)",
            "- No warranty for Office 365",
        )
        assert excl.bucket == "conditional"
        assert "Office 365" in excl.summary
        assert excl.min_days == 28

        antigravity_like = extract_warranty(
            "Ultra Slot 30D - (warranty 28D)",
            "If an account using AI Credit affects the fam -> immediate kick + no warranty",
        )
        assert antigravity_like.bucket == "conditional"
        assert antigravity_like.min_days == 28
        assert "warranty 28D" in antigravity_like.summary
        assert "no warranty" in antigravity_like.summary.lower()

    @pytest.mark.django_db
    def test_oversized_warranty_numeral_does_not_break_panel_or_cli_readers(
        self, client: Any
    ) -> None:
        from django.core.management import call_command
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.core.admin_site import PASSWORD_BACKEND

        huge_desc = f"Guaranteed {'9' * 5000} days warranty on this plan."
        SupplierSnapshot.objects.create(
            key="primary",
            currency="USD",
            item_count=1,
            fetched_at=timezone.now(),
            items=[
                {
                    "product_id": "huge-w",
                    "source_index": 0,
                    "name": "Example Plan",
                    "description": huge_desc,
                    "product_type": "account",
                    "price_amount": "5",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 3,
                    "sold": 1,
                    "promotions": [],
                    "purchase_requirements": {},
                }
            ],
        )

        owner = User.objects.create_superuser("owner-hugew@example.test", phone="09120000189")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        resp = client.get(
            reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})
        )
        assert resp.status_code == 200

        out = io.StringIO()
        call_command("supplier_catalog", "read", "--json", stdout=out)
        data = json.loads(out.getvalue())
        assert data["items"][0]["warranty_bucket"] == "unknown"
        assert data["items"][0]["description"] == huge_desc

    @pytest.mark.django_db
    def test_days_28_plus_filter_includes_conditional_28d_and_excludes_downgrade_or_unqualified_full(
        self,
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import query_snapshot_items

        snap = SupplierSnapshot.objects.create(
            key="primary",
            currency="USD",
            item_count=6,
            fetched_at=timezone.now(),
            items=[
                {
                    "product_id": "clean-28",
                    "source_index": 0,
                    "name": "Clean Plan (28D warranty)",
                    "description": "Standard replacement.",
                    "product_type": "slot",
                    "price_amount": "10",
                    "price_currency": "USD",
                    "stock_status": "manual",
                    "available": None,
                    "sold": 10,
                    "promotions": [],
                    "purchase_requirements": {},
                },
                {
                    "product_id": "cond-28",
                    "source_index": 1,
                    "name": "Ultra Slot 30D - (warranty 28D)",
                    "description": "If you misuse credits -> immediate kick + no warranty",
                    "product_type": "slot",
                    "price_amount": "15.97",
                    "price_currency": "USD",
                    "stock_status": "manual",
                    "available": None,
                    "sold": 475,
                    "promotions": [],
                    "purchase_requirements": {},
                },
                {
                    "product_id": "outright-denied-28",
                    "source_index": 2,
                    "name": "Contradicted Plan (28D warranty)",
                    "description": "No warranty.",
                    "product_type": "account",
                    "price_amount": "9",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 5,
                    "sold": 1,
                    "promotions": [],
                    "purchase_requirements": {},
                },
                {
                    "product_id": "title-denied-desc-28",
                    "source_index": 3,
                    "name": "Basic Plan (No Warranty)",
                    "description": "Warranty: 28 days.",
                    "product_type": "account",
                    "price_amount": "7",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 5,
                    "sold": 1,
                    "promotions": [],
                    "purchase_requirements": {},
                },
                {
                    "product_id": "downgrade-28-to-24h",
                    "source_index": 4,
                    "name": "Mismatch Plan (28D warranty)",
                    "description": "Actual coverage: 24H warranty only.",
                    "product_type": "slot",
                    "price_amount": "8",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 5,
                    "sold": 2,
                    "promotions": [],
                    "purchase_requirements": {},
                },
                {
                    "product_id": "short-full",
                    "source_index": 5,
                    "name": "API 1 Day - full warranty",
                    "description": "Valid for 1 day.",
                    "product_type": "account",
                    "price_amount": "2",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 5,
                    "sold": 2,
                    "promotions": [],
                    "purchase_requirements": {},
                },
            ],
        )

        items_28, _ = query_snapshot_items(snap, warranty="days_28_plus")
        ids_28 = [item["product_id"] for item in items_28]
        assert ids_28 == ["clean-28", "cond-28"]
        by_id = {item["product_id"]: item for item in items_28}
        assert by_id["clean-28"]["warranty_bucket"] == "days_28_plus"
        assert by_id["cond-28"]["warranty_bucket"] == "conditional"

        cond_items, _ = query_snapshot_items(snap, warranty="conditional")
        cond_by_id = {item["product_id"]: item for item in cond_items}
        assert "outright-denied-28" in cond_by_id
        assert cond_by_id["outright-denied-28"]["warranty_min_days"] is None
        assert "28D warranty" in cond_by_id["outright-denied-28"]["warranty_summary"]
        assert "No warranty." in cond_by_id["outright-denied-28"]["warranty_summary"]
        assert "title-denied-desc-28" in cond_by_id
        assert cond_by_id["title-denied-desc-28"]["warranty_min_days"] is None

    def test_warranty_denial_and_scoped_exclusion_apply_symmetrically_across_title_and_description(
        self,
    ) -> None:
        from apps.catalog.supplier_feed import extract_warranty

        # Whole-product, generic, ambiguous, and self-referential denials must withhold
        # duration eligibility identically whether placed in the description OR the title.
        for name, desc in [
            ("ChatGPT Plus (28D warranty)", "No warranty for this product."),
            ("ChatGPT Plus (28D warranty, no warranty for this product)", ""),
            ("ChatGPT Plus (28D warranty)", "No warranty on this subscription."),
            ("ChatGPT Plus (28D warranty)", "No warranty for all accounts."),
            ("ChatGPT Plus (28D warranty)", "No warranty for ChatGPT Plus."),
            ("ChatGPT Plus (28D warranty, no warranty for ChatGPT)", ""),
            ("ChatGPT Plus (28D warranty)", "This product is not covered."),
            ("ChatGPT Plus (28D warranty)", "ChatGPT Plus is not covered under warranty."),
            ("ChatGPT Plus (28D warranty)", "No warranty if it stops working."),
            (
                "ChatGPT Plus (28D warranty)",
                "Violation voids warranty. No warranty for this product.",
            ),
        ]:
            info = extract_warranty(name, desc)
            assert info.bucket == "conditional", (name, desc)
            assert info.min_days is None, (name, desc)
            assert "28D warranty" in info.summary
            assert "no warranty" in info.summary.lower() or "not covered" in info.summary.lower()

        # Genuine scoped add-on exclusions must behave identically in title and description.
        for name, desc, token in [
            ("ChatGPT Plus 1 Month (28D warranty)", "No warranty for Codex", "Codex"),
            (
                "ChatGPT Plus 1 Month (28D warranty, no warranty for Codex)",
                "",
                "Codex",
            ),
            (
                "ChatGPT Plus 1 Month (28D warranty) - no warranty for Codex",
                "",
                "Codex",
            ),
            (
                "Business Suite 1 Month (28D warranty, no warranty for Office 365)",
                "",
                "Office 365",
            ),
            (
                "ChatGPT Plus 1 Month (28D warranty)",
                "Codex is not covered under warranty.",
                "Codex",
            ),
            (
                "ChatGPT Plus 1 Month (28D warranty, Codex is not covered)",
                "",
                "Codex",
            ),
        ]:
            info = extract_warranty(name, desc)
            assert info.bucket == "conditional", (name, desc)
            assert info.min_days == 28, (name, desc)
            assert "28D warranty" in info.summary, (name, desc)
            assert token in info.summary, (name, desc)


@pytest.mark.django_db
class TestFeedValidationAndPersistence:
    def test_valid_feed_with_decimal_promotions_persists_to_postgres(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import UpstreamResponse, refresh_snapshot

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret-key"
        # Existing snapshot replaced by a valid feed containing float promo amounts.
        SupplierSnapshot.objects.create(
            key="primary",
            items=[{"product_id": "old-1", "name": "Old"}],
            item_count=1,
            currency="USD",
            fetched_at=timezone.now() - datetime.timedelta(hours=1),
        )
        payload = _synthetic_payload(
            [
                _synthetic_item(
                    1,
                    amount=0.29,
                    available=12,
                    promotions=[
                        {"type": "bulk_discount", "minQty": 5, "percent": 3.5},
                        {"type": "bulk_price", "minQty": 10, "unitUsdPrice": 4.75},
                    ],
                ),
                _synthetic_item(2, amount=0.01, available=None),
                _synthetic_item(3, amount=5.0, available=0),
                _synthetic_item(4, amount=7.5, include_available=False),
            ]
        )
        raw = json.dumps(payload).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=raw),
        )

        snap = refresh_snapshot()
        snap.refresh_from_db()
        assert snap.item_count == 4
        assert snap.last_error_code == ""
        by_id = {item["product_id"]: item for item in snap.items}
        assert by_id["item-001"]["price_amount"] == "0.29"
        assert by_id["item-001"]["stock_status"] == "in_stock"
        assert by_id["item-001"]["promotions"][0]["percent"] == "3.5"
        assert by_id["item-001"]["promotions"][1]["unit_usd_price"] == "4.75"
        assert by_id["item-002"]["stock_status"] == "manual"
        assert by_id["item-003"]["stock_status"] == "out_of_stock"
        assert by_id["item-004"]["stock_status"] == "unknown"

    @pytest.mark.parametrize(
        ("payload", "expected_code"),
        [
            (_synthetic_payload([]), "empty_feed"),
            (_synthetic_payload([_synthetic_item(1)], nextCursor="abc"), "incomplete_feed"),
            (_synthetic_payload([_synthetic_item(1)], hasMore=True), "incomplete_feed"),
            (_synthetic_payload([_synthetic_item(1)], total=10), "incomplete_feed"),
            (
                _synthetic_payload([_synthetic_item(1, currency="VND")], walletCurrency="VND"),
                "invalid_payload",
            ),
            (
                _synthetic_payload(
                    [_synthetic_item(1, product_id="dup"), _synthetic_item(2, product_id="dup")]
                ),
                "invalid_payload",
            ),
            (_synthetic_payload([_synthetic_item(1, amount=1_000_001)]), "invalid_payload"),
        ],
    )
    def test_bad_feeds_preserve_previous_snapshot(
        self,
        settings: Any,
        monkeypatch: pytest.MonkeyPatch,
        payload: dict[str, Any],
        expected_code: str,
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import SupplierFeedError, UpstreamResponse, refresh_snapshot

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret-key"
        earlier = timezone.now() - datetime.timedelta(hours=2)
        SupplierSnapshot.objects.create(
            key="primary",
            items=[{"product_id": "keep-1", "name": "Keep"}],
            item_count=1,
            currency="USD",
            fetched_at=earlier,
        )
        raw = json.dumps(payload).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=raw),
        )

        with pytest.raises(SupplierFeedError) as exc:
            refresh_snapshot()
        assert exc.value.code == expected_code

        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.item_count == 1
        assert snap.items == [{"product_id": "keep-1", "name": "Keep"}]
        assert snap.fetched_at == earlier
        assert snap.last_error_code == expected_code

    @pytest.mark.parametrize("secret", [r'abc\def"quoted', "k1"])
    def test_echoed_secret_in_decoded_field_is_rejected(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch, secret: str
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import SupplierFeedError, UpstreamResponse, refresh_snapshot

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = secret
        payload = _synthetic_payload([_synthetic_item(1, description=f"oops {secret} leaked")])
        raw = json.dumps(payload).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=raw),
        )

        with pytest.raises(SupplierFeedError) as exc:
            refresh_snapshot()
        assert exc.value.code == "secret_echoed"
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.item_count == 0
        assert snap.items == []

    def test_suspicious_drop_is_blocked_unless_explicitly_confirmed(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import SupplierFeedError, UpstreamResponse, refresh_snapshot

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret-key"
        existing_items = [{"product_id": f"old-{i}", "name": f"Old {i}"} for i in range(24)]
        SupplierSnapshot.objects.create(
            key="primary",
            items=existing_items,
            item_count=24,
            currency="USD",
            fetched_at=timezone.now() - datetime.timedelta(hours=1),
        )
        shrunk = json.dumps(_synthetic_payload([_synthetic_item(i) for i in range(1, 6)])).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=shrunk),
        )

        with pytest.raises(SupplierFeedError) as exc:
            refresh_snapshot()
        assert exc.value.code == "suspicious_drop"
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.item_count == 24

        # After cooldown clears, explicit allow_drop=True replaces the snapshot.
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
        snap = refresh_snapshot(allow_drop=True)
        assert snap.item_count == 5

    def test_odd_count_over_half_drop_requires_confirmation(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import SupplierFeedError, UpstreamResponse, refresh_snapshot

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret-key"
        existing_items = [{"product_id": f"old-{i}", "name": f"Old {i}"} for i in range(371)]
        SupplierSnapshot.objects.create(
            key="primary",
            items=existing_items,
            item_count=371,
            currency="USD",
            fetched_at=timezone.now() - datetime.timedelta(hours=1),
        )
        shrunk_185 = json.dumps(
            _synthetic_payload([_synthetic_item(i) for i in range(1, 186)])
        ).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=shrunk_185),
        )

        with pytest.raises(SupplierFeedError) as exc:
            refresh_snapshot()
        assert exc.value.code == "suspicious_drop"
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.item_count == 371
        assert snap.refresh_token == ""

    @pytest.mark.parametrize(
        "case",
        [
            "oversized_json_int",
            "deeply_nested_metadata",
            "oversized_retry_after",
        ],
    )
    def test_malformed_upstream_data_returns_typed_error_preserves_cache_and_releases_claim(
        self, client: Any, settings: Any, monkeypatch: pytest.MonkeyPatch, case: str
    ) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import UpstreamResponse
        from apps.core.admin_site import PASSWORD_BACKEND

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret-key"
        existing_fetched = timezone.now() - datetime.timedelta(hours=1)
        SupplierSnapshot.objects.create(
            key="primary",
            items=[{"product_id": "keep-1", "name": "Keep"}],
            item_count=1,
            currency="USD",
            fetched_at=existing_fetched,
        )

        if case == "oversized_json_int":
            big_int = "9" * 5000
            raw = (
                b'{"success":true,"walletCurrency":"USD","lang":"en","extra":'
                + big_int.encode("ascii")
                + b',"products":['
                + json.dumps(_synthetic_item(1)).encode()
                + b"]}"
            )
            upstream = UpstreamResponse(status=200, body=raw)
            expected_code = "invalid_payload"
        elif case == "deeply_nested_metadata":
            depth = 1500
            nested = ("[" * depth) + "1" + ("]" * depth)
            raw = (
                b'{"success":true,"walletCurrency":"USD","lang":"en","meta":'
                + nested.encode("ascii")
                + b',"products":['
                + json.dumps(_synthetic_item(1)).encode()
                + b"]}"
            )
            upstream = UpstreamResponse(status=200, body=raw)
            expected_code = "invalid_payload"
        else:
            upstream = UpstreamResponse(
                status=429,
                retry_after="9" * 5000,
                error_code="rate_limited",
            )
            expected_code = "rate_limited"

        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: upstream,
        )

        owner = User.objects.create_superuser(f"owner-{case}@example.test", phone="09120000188")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        resp = client.post(
            reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"}),
            {"action": "refresh"},
        )
        assert resp.status_code == 302
        assert _drain_supplier_jobs() == 1

        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.items == [{"product_id": "keep-1", "name": "Keep"}]
        assert snap.fetched_at == existing_fetched
        assert snap.last_error_code == expected_code
        assert snap.refresh_token == ""
        assert snap.refresh_expires_at is None


@pytest.mark.django_db(transaction=True)
class TestRefreshConcurrencyAndCoexistence:
    def test_overlapping_refreshes_call_upstream_once_and_preserve_concurrent_rate_save(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import (
            SupplierRefreshInProgressError,
            UpstreamResponse,
            refresh_snapshot,
            save_usdt_rate,
        )

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret-key"
        entered_http = threading.Event()
        release_http = threading.Event()
        calls = 0
        raw = json.dumps(_synthetic_payload([_synthetic_item(1), _synthetic_item(2)])).encode()

        def slow_fetch(**kw: Any) -> UpstreamResponse:
            nonlocal calls
            calls += 1
            entered_http.set()
            assert release_http.wait(timeout=5.0)
            return UpstreamResponse(status=200, body=raw)

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", slow_fetch)
        errors: list[Exception] = []

        def worker() -> None:
            close_old_connections()
            try:
                refresh_snapshot()
            except Exception as err:  # noqa: BLE001
                errors.append(err)
            finally:
                close_old_connections()

        t1 = threading.Thread(target=worker)
        t1.start()
        assert entered_http.wait(timeout=5.0)

        # Competing refresh on another DB connection is rejected immediately.
        with pytest.raises(SupplierRefreshInProgressError):
            refresh_snapshot()
        assert calls == 1

        # Saving USDT rate during the in-flight refresh succeeds without clobbering refresh.
        save_usdt_rate(98_000)

        release_http.set()
        t1.join(timeout=5.0)
        assert not errors
        assert calls == 1

        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.item_count == 2
        assert snap.usdt_rate_toman == Decimal("98000")

    def test_expired_claim_refuses_to_publish_stale_result(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import (
            SupplierFeedError,
            UpstreamResponse,
            refresh_snapshot,
        )

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret-key"
        raw = json.dumps(_synthetic_payload([_synthetic_item(1)])).encode()

        def expiring_fetch(**kw: Any) -> UpstreamResponse:
            SupplierSnapshot.objects.filter(key="primary").update(
                refresh_expires_at=timezone.now() - datetime.timedelta(seconds=5)
            )
            return UpstreamResponse(status=200, body=raw)

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", expiring_fetch)
        with pytest.raises(SupplierFeedError) as exc:
            refresh_snapshot()
        assert exc.value.code == "claim_expired"
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.item_count == 0

    def test_claim_expiring_while_waiting_for_publish_lock_refuses_to_publish(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.db import transaction

        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import (
            SupplierFeedError,
            UpstreamResponse,
            refresh_snapshot,
        )

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret-key"
        monkeypatch.setattr("apps.catalog.supplier_feed.CLAIM_TTL_SECONDS", 0.25)

        SupplierSnapshot.objects.create(
            key="primary",
            items=[{"product_id": "keep-1", "name": "Keep"}],
            item_count=1,
            currency="USD",
            fetched_at=timezone.now() - datetime.timedelta(hours=1),
        )
        raw = json.dumps(_synthetic_payload([_synthetic_item(99)])).encode()
        lock_acquired = threading.Event()
        holder_errors: list[Exception] = []

        def hold_row_lock() -> None:
            close_old_connections()
            try:
                with transaction.atomic():
                    SupplierSnapshot.objects.select_for_update().get(key="primary")
                    lock_acquired.set()
                    time.sleep(0.45)
            except Exception as err:  # noqa: BLE001
                holder_errors.append(err)
            finally:
                close_old_connections()

        holder = threading.Thread(target=hold_row_lock)

        def fast_fetch(**kw: Any) -> UpstreamResponse:
            holder.start()
            assert lock_acquired.wait(timeout=5.0)
            return UpstreamResponse(status=200, body=raw)

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", fast_fetch)
        with pytest.raises(SupplierFeedError) as exc:
            refresh_snapshot()
        holder.join(timeout=5.0)
        assert not holder_errors
        assert exc.value.code == "claim_expired"
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.items == [{"product_id": "keep-1", "name": "Keep"}]


@pytest.mark.django_db
class TestSupplierCatalogCLI:
    def test_cli_read_makes_zero_supplier_http_calls_and_matches_rounding(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.models import SupplierSnapshot

        settings.SUPPLIER_PRODUCTS_URL = ""
        settings.SUPPLIER_API_KEY = ""

        def forbid_http(**kw: Any) -> Any:
            raise AssertionError("supplier HTTP must never run during read")

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", forbid_http)
        SupplierSnapshot.objects.create(
            key="primary",
            usdt_rate_toman=Decimal("50"),
            currency="USD",
            item_count=2,
            fetched_at=timezone.now(),
            items=[
                {
                    "product_id": "p-round",
                    "source_index": 0,
                    "name": "ChatGPT Plus 1 Month (28D warranty)",
                    "description": "Clean plan.",
                    "product_type": "account",
                    "price_amount": "0.29",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 3,
                    "sold": 10,
                    "promotions": [],
                    "purchase_requirements": {},
                },
                {
                    "product_id": "p-zero",
                    "source_index": 1,
                    "name": "Mini Plan 1 Month (No Warranty)",
                    "description": "",
                    "product_type": "account",
                    "price_amount": "0.01",
                    "price_currency": "USD",
                    "stock_status": "manual",
                    "available": None,
                    "sold": 0,
                    "promotions": [],
                    "purchase_requirements": {},
                },
            ],
        )

        out = io.StringIO()
        call_command("supplier_catalog", "read", "--json", stdout=out)
        data = json.loads(out.getvalue())
        assert data["item_count"] == 2
        assert data["usdt_rate_toman"] == 50
        by_id = {item["product_id"]: item for item in data["items"]}
        assert by_id["p-round"]["price_amount"] == "0.29"
        assert by_id["p-round"]["estimated_toman"] == 15

        out_zero = io.StringIO()
        call_command("supplier_catalog", "read", "--rate", "۱۰", "--json", stdout=out_zero)
        data_zero = json.loads(out_zero.getvalue())
        by_id_zero = {item["product_id"]: item for item in data_zero["items"]}
        assert by_id_zero["p-zero"]["estimated_toman"] == 0

    def test_cli_refresh_surfaces_sanitized_error_only(
        self, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from apps.catalog.supplier_feed import UpstreamResponse

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "top-secret-token"
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(
                status=401, body=b"raw upstream secret body", error_code="auth_failed"
            ),
        )
        out = io.StringIO()
        err = io.StringIO()
        with pytest.raises(CommandError) as exc:
            call_command("supplier_catalog", "refresh", stdout=out, stderr=err)
        assert "raw upstream secret body" not in str(exc.value)
        assert "top-secret-token" not in str(exc.value)
        assert "auth_failed" in str(exc.value)

    def test_cli_human_output_escapes_terminal_controls_while_json_preserves_content(self) -> None:
        from apps.catalog.models import SupplierSnapshot

        tricky_id = "id\r\nforged"
        tricky_name = "Plan\nfake | chatgpt | $0.01\x1b[31mRED"
        SupplierSnapshot.objects.create(
            key="primary",
            currency="USD",
            item_count=1,
            fetched_at=timezone.now(),
            items=[
                {
                    "product_id": tricky_id,
                    "source_index": 0,
                    "name": tricky_name,
                    "description": "Line 1\nLine 2",
                    "product_type": "account",
                    "price_amount": "5",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 1,
                    "sold": 0,
                    "promotions": [],
                    "purchase_requirements": {},
                }
            ],
        )

        human_out = io.StringIO()
        call_command("supplier_catalog", "read", stdout=human_out)
        lines = human_out.getvalue().splitlines()
        assert len(lines) == 2
        assert "\x1b" not in lines[1]
        assert "\\x1b" in lines[1]
        assert "\\n" in lines[1]

        json_out = io.StringIO()
        call_command("supplier_catalog", "read", "--json", stdout=json_out)
        data = json.loads(json_out.getvalue())
        assert data["items"][0]["product_id"] == tricky_id
        assert data["items"][0]["name"] == tricky_name

    def test_cli_json_output_survives_cp1252_windows_pipe_and_round_trips_unicode(self) -> None:
        from apps.catalog.models import SupplierSnapshot

        vietnamese_name = "G\u00f3i Si\u00eau C\u1ea5p B\u1ea3o h\u00e0nh 28 ng\u00e0y \U0001f680"
        SupplierSnapshot.objects.create(
            key="primary",
            currency="USD",
            item_count=1,
            fetched_at=timezone.now(),
            items=[
                {
                    "product_id": "vn-1",
                    "source_index": 0,
                    "name": vietnamese_name,
                    "description": "Ti\u1ebfng Vi\u1ec7t \u00b7 \u0641\u0627\u0631\u0633\u06cc",
                    "product_type": "account",
                    "price_amount": "4.5",
                    "price_currency": "USD",
                    "stock_status": "manual",
                    "available": None,
                    "sold": 3,
                    "promotions": [],
                    "purchase_requirements": {},
                }
            ],
        )

        raw_buf = io.BytesIO()
        pipe = io.TextIOWrapper(raw_buf, encoding="cp1252", errors="strict")
        call_command("supplier_catalog", "read", "--json", stdout=pipe)
        pipe.flush()
        decoded = json.loads(raw_buf.getvalue().decode("cp1252"))
        assert decoded["items"][0]["name"] == vietnamese_name
        assert (
            decoded["items"][0]["description"]
            == "Ti\u1ebfng Vi\u1ec7t \u00b7 \u0641\u0627\u0631\u0633\u06cc"
        )


@pytest.mark.django_db
class TestSupplierPanelView:
    def test_owner_can_open_empty_unconfigured_page_without_http(
        self, client: Any, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.core.admin_site import PASSWORD_BACKEND

        settings.SUPPLIER_PRODUCTS_URL = ""
        settings.SUPPLIER_API_KEY = ""
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: (_ for _ in ()).throw(AssertionError("GET must be cache-only")),
        )
        owner = User.objects.create_superuser("owner-sup@example.test", phone="09120000111")
        client.force_login(owner, backend=PASSWORD_BACKEND)

        url = reverse("admin:catalog_product_supplier")
        response = client.get(url)
        assert response.status_code == 200
        assert "no-store" in response.headers.get("Cache-Control", "")
        assert "private" in response.headers.get("Cache-Control", "")

        detail_url = reverse(
            "admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"}
        )
        detail_resp = client.get(detail_url)
        assert detail_resp.status_code == 200
        assert "no-store" in detail_resp.headers.get("Cache-Control", "")
        assert "private" in detail_resp.headers.get("Cache-Control", "")

        # Unknown supplier slug returns 404.
        missing_url = reverse(
            "admin:catalog_product_supplier_detail", kwargs={"supplier_key": "does-not-exist"}
        )
        assert client.get(missing_url).status_code == 404

    def test_non_superuser_staff_and_storefront_sessions_are_refused(self, client: Any) -> None:
        from django.contrib.auth.models import Permission
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.core.admin_site import PASSWORD_BACKEND

        editor = User.objects.create_user(phone="09120000112", is_staff=True)
        editor.user_permissions.set(
            Permission.objects.filter(codename__in=["view_product", "change_product"])
        )
        client.force_login(editor, backend=PASSWORD_BACKEND)
        url = reverse("admin:catalog_product_supplier")
        detail_url = reverse(
            "admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"}
        )
        assert client.get(url).status_code == 403
        assert (
            client.post(url, {"action": "add_supplier", "display_name": "Bot"}).status_code == 403
        )
        assert client.get(detail_url).status_code == 403
        assert (
            client.post(detail_url, {"action": "save_rate", "usdt_rate": "90000"}).status_code
            == 403
        )
        assert client.post(detail_url, {"action": "refresh"}).status_code == 403
        # Sidebar link is hidden for non-superusers too.
        index = client.get(reverse("admin:index"))
        assert url not in index.content.decode()

        # Storefront-authenticated staff session cannot enter panel views.
        client.logout()
        owner = User.objects.create_superuser("owner-code@example.test", phone="09120000113")
        client.force_login(owner, backend="apps.accounts.backends.CodeSignInBackend")
        for protected_url in (url, detail_url):
            resp = client.get(protected_url)
            assert resp.status_code == 302
            assert reverse("admin:login") in resp["Location"]

    def test_csrf_required_on_both_post_actions(self) -> None:
        from django.test import Client
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.core.admin_site import PASSWORD_BACKEND

        owner = User.objects.create_superuser("owner-csrf@example.test", phone="09120000114")
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(owner, backend=PASSWORD_BACKEND)
        dir_url = reverse("admin:catalog_product_supplier")
        url = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})
        assert (
            csrf_client.post(dir_url, {"action": "add_supplier", "display_name": "Bot"}).status_code
            == 403
        )
        assert csrf_client.post(url, {"action": "refresh"}).status_code == 403
        assert (
            csrf_client.post(url, {"action": "save_rate", "usdt_rate": "90000"}).status_code == 403
        )
        assert (
            csrf_client.post(url, {"action": "update_profile", "display_name": "Bot"}).status_code
            == 403
        )

    def test_save_rate_edge_cases_and_exact_toman_rendering(
        self, client: Any, settings: Any
    ) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierItem, SupplierSnapshot
        from apps.core.admin_site import PASSWORD_BACKEND

        owner = User.objects.create_superuser("owner-rate@example.test", phone="09120000115")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        SupplierSnapshot.objects.create(
            key="primary",
            currency="USD",
            item_count=2,
            fetched_at=timezone.now(),
            items=[
                {
                    "product_id": "p-29",
                    "source_index": 0,
                    "name": "Plan A (28D warranty)",
                    "description": "<script>window.__xss=1</script>",
                    "product_type": "account",
                    "price_amount": "0.29",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 4,
                    "sold": 12,
                    "promotions": [],
                    "purchase_requirements": {},
                },
                {
                    "product_id": "p-01",
                    "source_index": 1,
                    "name": "Plan B (No Warranty)",
                    "description": "",
                    "product_type": "slot",
                    "price_amount": "0.01",
                    "price_currency": "USD",
                    "stock_status": "manual",
                    "available": None,
                    "sold": 0,
                    "promotions": [],
                    "purchase_requirements": {"customer_email": True},
                },
            ],
        )
        url = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})

        # Save rate 50 using Arabic digits -> 0.29 * 50 = 15 toman.
        res = client.post(url, {"action": "save_rate", "usdt_rate": "٥٠"}, follow=True)
        assert res.status_code == 200
        body = res.content.decode()
        assert "۱۵ تومان" in body
        assert "<script>window.__xss=1</script>" not in body
        # The supplier's text is read on the offer's own page, where it is text and not markup.
        offer = SupplierItem.objects.get(product_id="p-29")
        offer_body = client.get(
            reverse("admin:catalog_product_supplier_offer", kwargs={"item_id": offer.pk})
        ).content.decode()
        assert "<script>window.__xss=1</script>" not in offer_body
        assert "&lt;script&gt;window.__xss=1&lt;/script&gt;" in offer_body

        # Malformed grouping (1,5), internal space (1 5), oversized paste, or missing field must leave rate=50 intact.
        for bad_value in ("1,5", "1 5", "9" * 5000):
            res_bad = client.post(url, {"action": "save_rate", "usdt_rate": bad_value}, follow=True)
            assert res_bad.status_code == 200
            assert SupplierSnapshot.objects.get(key="primary").usdt_rate_toman == Decimal("50")

        res_missing = client.post(url, {"action": "save_rate"}, follow=True)
        assert res_missing.status_code == 200
        assert SupplierSnapshot.objects.get(key="primary").usdt_rate_toman == Decimal("50")

        # Rate 10 -> 0.01 * 10 = 0 toman (numeric zero, never "رایگان" / "Free").
        ten = {"action": "save_rate", "usdt_rate": "10", "confirmed_usdt_rate": "10"}
        res_zero = client.post(url, ten, follow=True)
        body_zero = res_zero.content.decode()
        assert "۰ تومان" in body_zero
        assert "رایگان" not in body_zero

        # English mode renders Latin digits and "0 toman" (never "Free").
        client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        en_body = client.get(url).content.decode()
        assert "0 toman" in en_body
        assert "3 toman" in en_body

        # Explicitly submitted blank field clears the saved rate.
        client.cookies[settings.LANGUAGE_COOKIE_NAME] = "fa"
        res_clear = client.post(url, {"action": "save_rate", "usdt_rate": ""}, follow=True)
        assert res_clear.status_code == 200
        assert SupplierSnapshot.objects.get(key="primary").usdt_rate_toman is None

    def test_post_refresh_preserves_filters_and_shows_suspicious_drop_confirm(
        self, client: Any, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import UpstreamResponse
        from apps.core.admin_site import PASSWORD_BACKEND

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret"
        owner = User.objects.create_superuser("owner-ref@example.test", phone="09120000116")
        client.force_login(owner, backend=PASSWORD_BACKEND)

        raw = json.dumps(_synthetic_payload([_synthetic_item(i) for i in range(1, 25)])).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=raw),
        )
        url = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})
        res = client.post(f"{url}?section=chatgpt&sort=price_asc", {"action": "refresh"})
        assert res.status_code == 302
        assert "section=chatgpt" in res["Location"]
        assert "sort=price_asc" in res["Location"]
        assert _drain_supplier_jobs() == 1
        assert SupplierSnapshot.objects.get(key="primary").item_count == 24

        # Subsequent drop triggers confirmation banner without losing existing 24 items.
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
        shrunk = json.dumps(_synthetic_payload([_synthetic_item(1), _synthetic_item(2)])).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=shrunk),
        )
        res_queued = client.post(url, {"action": "refresh"})
        assert res_queued.status_code == 302
        assert _drain_supplier_jobs() == 1
        res_drop = client.get(url)
        assert SupplierSnapshot.objects.get(key="primary").item_count == 24
        drop_html = res_drop.content.decode()
        assert 'name="confirm_drop_token"' in drop_html
        assert 'name="allow_drop"' not in drop_html

    def test_stale_browser_drop_confirmation_cannot_replace_newer_snapshot(
        self, client: Any, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import re

        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import UpstreamResponse
        from apps.core.admin_site import PASSWORD_BACKEND

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret"
        owner = User.objects.create_superuser("owner-stale-drop@example.test", phone="09120000191")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        url = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})

        # Seed 24 items, then trigger a suspicious drop in Tab A to obtain its warning token.
        seed_24 = json.dumps(
            _synthetic_payload([_synthetic_item(i) for i in range(1, 25)])
        ).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=seed_24),
        )
        client.post(url, {"action": "refresh"})
        assert _drain_supplier_jobs() == 1
        assert SupplierSnapshot.objects.get(key="primary").item_count == 24
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)

        shrunk = json.dumps(_synthetic_payload([_synthetic_item(1)])).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=shrunk),
        )
        client.post(url, {"action": "refresh"})
        assert _drain_supplier_jobs() == 1
        res_warn = client.get(url)
        match = re.search(r'name="confirm_drop_token"\s+value="([^"]+)"', res_warn.content.decode())
        assert match is not None
        stale_token = match.group(1)

        # Tab B refreshes successfully with 30 items, clearing the warning.
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
        fresh_30 = json.dumps(
            _synthetic_payload([_synthetic_item(i) for i in range(1, 31)])
        ).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=fresh_30),
        )
        client.post(url, {"action": "refresh"})
        assert _drain_supplier_jobs() == 1
        assert SupplierSnapshot.objects.get(key="primary").item_count == 30

        # Submitting Tab A's stale confirmation must be refused without calling upstream.
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
        upstream_called = False

        def fail_if_called(**kw: Any) -> UpstreamResponse:
            nonlocal upstream_called
            upstream_called = True
            return UpstreamResponse(status=200, body=shrunk)

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", fail_if_called)
        res_stale = client.post(
            url,
            {"action": "refresh", "confirm_drop_token": stale_token},
            follow=True,
        )
        assert res_stale.status_code == 200
        assert _drain_supplier_jobs() == 0
        assert not upstream_called
        assert SupplierSnapshot.objects.get(key="primary").item_count == 30

        # A fresh drop warning issues a new token that DOES authorize replacement when current.
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=shrunk),
        )
        client.post(url, {"action": "refresh"})
        assert _drain_supplier_jobs() == 1
        res_warn_2 = client.get(url)
        match_2 = re.search(
            r'name="confirm_drop_token"\s+value="([^"]+)"', res_warn_2.content.decode()
        )
        assert match_2 is not None
        current_token = match_2.group(1)
        assert current_token != stale_token

        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)
        client.post(url, {"action": "refresh", "confirm_drop_token": current_token})
        assert _drain_supplier_jobs() == 1
        assert SupplierSnapshot.objects.get(key="primary").item_count == 1

    def test_non_ascii_drop_confirmation_token_is_rejected_without_500_or_fetch(
        self, client: Any, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import UpstreamResponse
        from apps.core.admin_site import PASSWORD_BACKEND

        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret"
        owner = User.objects.create_superuser("owner-nonascii@example.test", phone="09120000196")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        url = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})

        seed_24 = json.dumps(
            _synthetic_payload([_synthetic_item(i) for i in range(1, 25)])
        ).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=seed_24),
        )
        client.post(url, {"action": "refresh"})
        assert _drain_supplier_jobs() == 1
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)

        shrunk = json.dumps(_synthetic_payload([_synthetic_item(1)])).encode()
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: UpstreamResponse(status=200, body=shrunk),
        )
        client.post(url, {"action": "refresh"})
        assert _drain_supplier_jobs() == 1
        SupplierSnapshot.objects.filter(key="primary").update(last_attempted_at=None)

        fetched = False

        def fail_if_called(**kw: Any) -> UpstreamResponse:
            nonlocal fetched
            fetched = True
            return UpstreamResponse(status=200, body=shrunk)

        monkeypatch.setattr("apps.catalog.supplier_feed.fetch_upstream_products", fail_if_called)
        resp = client.post(
            url,
            {"action": "refresh", "confirm_drop_token": "تأیید-غیرمجاز"},
            follow=True,
        )
        assert resp.status_code == 200
        assert _drain_supplier_jobs() == 0
        assert not fetched
        snap = SupplierSnapshot.objects.get(key="primary")
        assert snap.item_count == 24
        assert snap.last_error_code == "suspicious_drop"

    def test_a_search_for_the_word_all_is_a_search_and_not_the_absence_of_one(
        self, client: Any
    ) -> None:
        from urllib.parse import quote

        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.core.admin_site import PASSWORD_BACKEND

        SupplierSnapshot.objects.create(
            key="primary",
            currency="USD",
            item_count=1,
            fetched_at=timezone.now(),
            items=[
                {
                    "product_id": "p-all",
                    "source_index": 0,
                    "name": "ChatGPT All-in-One Plan (28D warranty)",
                    "description": "All features included.",
                    "product_type": "account",
                    "price_amount": "12",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 3,
                    "sold": 5,
                    "promotions": [],
                    "purchase_requirements": {},
                }
            ],
        )
        owner = User.objects.create_superuser("owner-qall@example.test", phone="09120000192")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        url = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"})
        resp = client.get(f"{url}?q=all")
        assert resp.status_code == 200
        assert resp.context["filters"]["q"] == "all"
        assert resp.context["matched_count"] == 1
        # The search stays in the box, and the way back to it keeps it too.
        body = resp.content.decode()
        assert 'name="q" value="all"' in body
        assert quote(f"{url}?q=all", safe="") in body

    def test_directory_add_edit_avatar_and_non_primary_cannot_call_primary_api(
        self, client: Any, settings: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.urls import reverse
        from PIL import Image

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.core.admin_site import PASSWORD_BACKEND

        settings.MEDIA_ROOT = str(tmp_path / "media")
        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret"

        SupplierSnapshot.objects.create(
            key="primary",
            display_name="Primary Bot",
            kind=SupplierSnapshot.Kind.TELEGRAM_BOT,
            handle="@example_primary_bot",
            external_id="1234567890",
            language="EN",
            notes="Main automated supplier.",
            usdt_rate_toman=Decimal("95000"),
            currency="USD",
            item_count=1,
            fetched_at=timezone.now(),
            items=[
                {
                    "product_id": "p-keep",
                    "source_index": 0,
                    "name": "ChatGPT Plus 1 Month (28D warranty)",
                    "description": "Clean plan.",
                    "product_type": "account",
                    "price_amount": "10",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "available": 5,
                    "sold": 12,
                    "promotions": [],
                    "purchase_requirements": {},
                }
            ],
        )

        owner = User.objects.create_superuser("owner-dir@example.test", phone="09120000193")
        client.force_login(owner, backend=PASSWORD_BACKEND)

        dir_url = reverse("admin:catalog_product_supplier")
        dir_resp = client.get(dir_url)
        assert dir_resp.status_code == 200
        dir_html = dir_resp.content.decode()
        assert "Primary Bot" in dir_html
        assert "@example_primary_bot" in dir_html
        assert "1234567890" in dir_html

        # Add a second supplier with a valid PNG avatar stored privately (never in MEDIA_ROOT).
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), color=(36, 89, 211)).save(buf, format="PNG")
        avatar = SimpleUploadedFile("bot.png", buf.getvalue(), content_type="image/png")

        add_resp = client.post(
            dir_url,
            {
                "action": "add_supplier",
                "display_name": "Second Site Supplier",
                "kind": SupplierSnapshot.Kind.WEBSITE,
                "handle": "https://vendor.example",
                "external_id": "V-202",
                "language": "EN",
                "notes": "Backup website catalog.",
                "avatar": avatar,
            },
        )
        assert add_resp.status_code == 302
        second = SupplierSnapshot.objects.exclude(key="primary").get()
        assert second.display_name == "Second Site Supplier"
        assert second.kind == SupplierSnapshot.Kind.WEBSITE
        assert second.avatar_sha256
        assert second.avatar_mime == "image/png"
        # No file may touch public MEDIA_ROOT.
        media_dir = tmp_path / "media"
        assert not media_dir.exists() or not list(media_dir.rglob("*"))

        # Verify owner-only authorization on the avatar route itself.
        from django.contrib.auth.models import Permission
        from django.test import Client as DjangoClient

        avatar_url = reverse(
            "admin:catalog_product_supplier_avatar", kwargs={"supplier_key": second.key}
        )
        anon = DjangoClient()
        anon_resp = anon.get(avatar_url)
        assert anon_resp.status_code == 302
        assert reverse("admin:login") in anon_resp["Location"]

        storefront_client = DjangoClient()
        storefront_client.force_login(owner, backend="apps.accounts.backends.CodeSignInBackend")
        sf_resp = storefront_client.get(avatar_url)
        assert sf_resp.status_code == 302
        assert reverse("admin:login") in sf_resp["Location"]

        staff_editor = User.objects.create_user(phone="09120000195", is_staff=True)
        staff_editor.user_permissions.set(
            Permission.objects.filter(codename__in=["view_product", "change_product"])
        )
        staff_client = DjangoClient()
        staff_client.force_login(staff_editor, backend=PASSWORD_BACKEND)
        assert staff_client.get(avatar_url).status_code == 403

        owner_avatar_resp = client.get(avatar_url)
        assert owner_avatar_resp.status_code == 200
        assert owner_avatar_resp["Content-Type"] == "image/png"
        assert "no-store" in owner_avatar_resp.headers.get("Cache-Control", "")
        assert owner_avatar_resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert owner_avatar_resp.content.startswith(b"\x89PNG")

        # Clearing the avatar retires it immediately (404 even for owner).
        second_url = reverse(
            "admin:catalog_product_supplier_detail", kwargs={"supplier_key": second.key}
        )
        clear_resp = client.post(
            second_url,
            {
                "action": "update_profile",
                "display_name": "Second Site Supplier",
                "kind": SupplierSnapshot.Kind.WEBSITE,
                "clear_avatar": "1",
            },
        )
        assert clear_resp.status_code == 302
        assert client.get(avatar_url).status_code == 404

        # Hostile SVG upload is refused without changing stored avatar state.
        svg_bad = SimpleUploadedFile(
            "evil.svg", b"<svg onload='alert(1)'></svg>", content_type="image/svg+xml"
        )
        bad_resp = client.post(
            second_url,
            {
                "action": "update_profile",
                "display_name": "Second Site Supplier",
                "kind": SupplierSnapshot.Kind.WEBSITE,
                "avatar": svg_bad,
            },
        )
        assert bad_resp.status_code == 200
        assert not SupplierSnapshot.objects.get(key=second.key).avatar_sha256

        # Non-primary supplier must NEVER invoke upstream HTTP using primary credentials.
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: (_ for _ in ()).throw(
                AssertionError("non-primary must not call primary API")
            ),
        )
        ref_resp = client.post(second_url, {"action": "refresh"}, follow=True)
        assert ref_resp.status_code == 200
        assert SupplierSnapshot.objects.get(key=second.key).item_count == 0

        # Updating primary supplier profile preserves cached items and saved USDT rate.
        primary_url = reverse(
            "admin:catalog_product_supplier_detail", kwargs={"supplier_key": "primary"}
        )
        edit_resp = client.post(
            primary_url,
            {
                "action": "update_profile",
                "display_name": "Updated Primary Bot",
                "kind": SupplierSnapshot.Kind.TELEGRAM_BOT,
                "handle": "@updated_bot",
                "external_id": "987654321",
                "language": "EN",
                "notes": "Updated notes.",
            },
        )
        assert edit_resp.status_code == 302
        primary = SupplierSnapshot.objects.get(key="primary")
        assert primary.display_name == "Updated Primary Bot"
        assert primary.item_count == 1
        assert primary.usdt_rate_toman == Decimal("95000")
        assert primary.items[0]["product_id"] == "p-keep"

    def test_first_manual_supplier_never_claims_primary_slot_or_api_binding(
        self, client: Any, settings: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.catalog.supplier_feed import is_api_configured_for
        from apps.core.admin_site import PASSWORD_BACKEND

        owner = User.objects.create_superuser("owner-nopri@example.test", phone="09120000194")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        dir_url = reverse("admin:catalog_product_supplier")

        # Case 1: Empty DB with API credentials already configured.
        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret"
        resp = client.post(
            dir_url,
            {
                "action": "add_supplier",
                "display_name": "Primary",
                "kind": SupplierSnapshot.Kind.WEBSITE,
                "handle": "https://unrelated.example",
            },
        )
        assert resp.status_code == 302
        created = SupplierSnapshot.objects.get()
        assert created.key != "primary"
        assert not is_api_configured_for(created.key)
        assert not SupplierSnapshot.objects.filter(key="primary").exists()

        # Refreshing that manually added profile must not invoke upstream HTTP.
        monkeypatch.setattr(
            "apps.catalog.supplier_feed.fetch_upstream_products",
            lambda **kw: (_ for _ in ()).throw(AssertionError("manual supplier must not call API")),
        )
        detail_url = reverse(
            "admin:catalog_product_supplier_detail", kwargs={"supplier_key": created.key}
        )
        assert client.post(detail_url, {"action": "refresh"}).status_code == 302

        # Case 2: Empty DB with credentials blank first, then configured later.
        SupplierSnapshot.objects.all().delete()
        settings.SUPPLIER_PRODUCTS_URL = ""
        settings.SUPPLIER_API_KEY = ""
        resp2 = client.post(
            dir_url,
            {
                "action": "add_supplier",
                "display_name": "Later Site",
                "kind": SupplierSnapshot.Kind.WEBSITE,
                "handle": "https://later.example",
            },
        )
        assert resp2.status_code == 302
        later = SupplierSnapshot.objects.get()
        assert later.key != "primary"
        settings.SUPPLIER_PRODUCTS_URL = "https://supplier.example/api/products"
        settings.SUPPLIER_API_KEY = "valid-secret"
        assert not is_api_configured_for(later.key)
        assert is_api_configured_for("primary")

    def test_legacy_public_supplier_media_is_blocked_and_retired_safely(
        self, client: Any, settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib

        from django.core.files.storage import FileSystemStorage

        from apps.catalog.models import SupplierSnapshot

        # Anonymous request to a legacy orphan under /media/suppliers/ must 404.
        media_root = tmp_path / "media"
        orphan = media_root / "suppliers" / "orphan.png"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        public_img = media_root / "products" / "ok.png"
        public_img.parent.mkdir(parents=True, exist_ok=True)
        public_img.write_bytes(b"\x89PNG\r\n\x1a\npublic")
        sibling_img = media_root / "suppliers-public" / "ok.png"
        sibling_img.parent.mkdir(parents=True, exist_ok=True)
        sibling_img.write_bytes(b"\x89PNG\r\n\x1a\nsibling")
        settings.MEDIA_ROOT = str(media_root)

        # Test the real Django dev URLconf (DEBUG=True) via reloaded config.urls.
        from django.test import override_settings

        import config.urls as root_urls

        blocked_urls = (
            "/media/suppliers/orphan.png",
            "/media//suppliers/orphan.png",
            "/media///suppliers//orphan.png",
            "/media/Suppliers/orphan.png",
            "/media/SUPPLIERS/orphan.png",
            "/media/./suppliers/orphan.png",
            "/media/products/../suppliers/orphan.png",
            "/media/suppliers%5Corphan.png",
            "/media/suppliers",
            "/media/suppliers/",
        )
        try:
            with override_settings(DEBUG=True, MEDIA_ROOT=str(media_root)):
                importlib.reload(root_urls)
                with override_settings(ROOT_URLCONF=root_urls):
                    ok_resp = client.get("/media/products/ok.png")
                    assert ok_resp.status_code == 200
                    assert b"".join(ok_resp.streaming_content) == b"\x89PNG\r\n\x1a\npublic"
                    sib_resp = client.get("/media/suppliers-public/ok.png")
                    assert sib_resp.status_code == 200
                    assert b"".join(sib_resp.streaming_content) == b"\x89PNG\r\n\x1a\nsibling"
                    for blocked_url in blocked_urls:
                        blocked_resp = client.get(blocked_url)
                        assert blocked_resp.status_code == 404, (
                            blocked_url,
                            blocked_resp.status_code,
                        )
        finally:
            importlib.reload(root_urls)

        # Production nginx config must deny /media/suppliers (all case/slash forms) before /media/.
        nginx = Path(settings.BASE_DIR) / "deploy" / "nginx"
        nginx_conf = (nginx / "files.conf").read_text(encoding="utf-8")
        deny_pos = nginx_conf.find("location ~* ^/media/suppliers(?:/|$)")
        media_pos = nginx_conf.find("location /media/")
        assert deny_pos != -1 and media_pos != -1 and deny_pos < media_pos
        assert "return 404;" in nginx_conf[deny_pos:media_pos]
        for name in ("files.conf", "premshop.conf"):
            assert "merge_slashes off" not in (nginx / name).read_text(encoding="utf-8")

        # Migration 0055 retires every legacy/orphan file under suppliers/ cleanly,
        # and an injected failure mid-cleanup leaves committed DB avatars untouched.
        mig55 = importlib.import_module(
            "apps.catalog.migrations.0055_retire_legacy_supplier_avatars"
        )
        second_file = media_root / "suppliers" / "second.png"
        second_file.write_bytes(b"\x89PNG\r\n\x1a\nsecond")
        SupplierSnapshot.objects.create(
            key="primary",
            avatar_data=b"\x89PNG\r\n\x1a\ncommitted",
            avatar_mime="image/png",
            avatar_sha256="a" * 64,
        )
        fs = FileSystemStorage(location=str(media_root))
        monkeypatch.setattr(mig55, "default_storage", fs)

        orig_delete = fs.delete
        calls = 0

        def fail_on_second(name: str) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated unlink failure")
            orig_delete(name)

        monkeypatch.setattr(fs, "delete", fail_on_second)
        with pytest.raises(OSError):
            mig55._retire_legacy_supplier_media(None, None)

        # Committed DB avatar is unaffected even when post-commit cleanup fails midway.
        snap = SupplierSnapshot.objects.get(key="primary")
        assert bytes(snap.avatar_data) == b"\x89PNG\r\n\x1a\ncommitted"

        # Retry finishes deleting every remaining file under suppliers/.
        monkeypatch.setattr(fs, "delete", orig_delete)
        mig55._retire_legacy_supplier_media(None, None)
        assert not orphan.exists()
        assert not second_file.exists()


@pytest.mark.django_db(transaction=True)
def test_migration_0055_propagates_storage_errors_and_leaves_migration_unrecorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected storage error during 0055 must not record the migration as applied."""
    import importlib

    from django.core.files.storage import FileSystemStorage
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    from django.db.migrations.recorder import MigrationRecorder

    mig55 = importlib.import_module("apps.catalog.migrations.0055_retire_legacy_supplier_avatars")
    media_root = tmp_path / "media"
    orphan = media_root / "suppliers" / "orphan.png"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"\x89PNG\r\n\x1a\norphan")

    fs = FileSystemStorage(location=str(media_root))
    empty_fs = FileSystemStorage(location=str(tmp_path / "empty"))
    monkeypatch.setattr(mig55, "default_storage", fs)

    # Step back from 0055 -> 0054 (data-only noop reverse) so MigrationExecutor replays 0055.
    MigrationExecutor(connection).migrate([("catalog", "0054_supplier_private_avatar")])
    try:
        orig_listdir = fs.listdir

        def deny_listdir(_path: str) -> tuple[list[str], list[str]]:
            raise PermissionError("simulated permission denied")

        monkeypatch.setattr(fs, "listdir", deny_listdir)
        with pytest.raises(PermissionError):
            MigrationExecutor(connection).migrate(
                [("catalog", "0055_retire_legacy_supplier_avatars")]
            )

        assert orphan.exists()
        applied = MigrationRecorder(connection).applied_migrations()
        assert ("catalog", "0055_retire_legacy_supplier_avatars") not in applied

        # Once storage recovers, retrying 0055 deletes the orphan and records the migration.
        monkeypatch.setattr(fs, "listdir", orig_listdir)
        MigrationExecutor(connection).migrate([("catalog", "0055_retire_legacy_supplier_avatars")])
        assert not orphan.exists()
        applied = MigrationRecorder(connection).applied_migrations()
        assert ("catalog", "0055_retire_legacy_supplier_avatars") in applied

        # A missing suppliers/ directory (FileNotFoundError) is treated cleanly as already empty.
        MigrationExecutor(connection).migrate([("catalog", "0054_supplier_private_avatar")])
        monkeypatch.setattr(mig55, "default_storage", empty_fs)
        MigrationExecutor(connection).migrate([("catalog", "0055_retire_legacy_supplier_avatars")])
        applied = MigrationRecorder(connection).applied_migrations()
        assert ("catalog", "0055_retire_legacy_supplier_avatars") in applied
    finally:
        monkeypatch.setattr(mig55, "default_storage", empty_fs)
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.mark.django_db
class TestMultiSupplierPanelViews:
    def test_permissions_csrf_and_private_cache_headers(self, client: Any) -> None:
        from django.test import Client
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.core.admin_site import PASSWORD_BACKEND

        get_urls = [
            reverse("admin:catalog_product_supplier_offers"),
            reverse("admin:catalog_product_supplier_changes"),
            reverse("admin:catalog_product_supplier_status"),
        ]
        post_urls = [
            (reverse("admin:catalog_product_supplier_rate"), {"usdt_rate": "95000"}),
            (reverse("admin:catalog_product_supplier_refresh_all"), {}),
            (reverse("admin:catalog_product_supplier_retry_failed"), {}),
            (
                reverse(
                    "admin:catalog_product_supplier_refresh_one",
                    kwargs={"supplier_key": "primary"},
                ),
                {},
            ),
        ]

        # Anonymous redirects to panel login.
        for url in get_urls:
            assert client.get(url).status_code == 302
        for url, payload in post_urls:
            assert client.post(url, payload).status_code == 302

        # Storefront-authenticated superuser without panel password backend redirects to panel login.
        owner = User.objects.create_superuser("multi-owner@example.test", phone="09120000301")
        client.force_login(owner, backend="apps.accounts.backends.CodeSignInBackend")
        for url in get_urls:
            assert client.get(url).status_code == 302
        for url, payload in post_urls:
            assert client.post(url, payload).status_code == 302

        # Ordinary staff receives 403 on every multi-supplier view and action.
        staff = User.objects.create_user(
            "multi-staff@example.test", phone="09120000302", is_staff=True
        )
        client.force_login(staff, backend=PASSWORD_BACKEND)
        for url in get_urls:
            assert client.get(url).status_code == 403
        for url, payload in post_urls:
            assert client.post(url, payload).status_code == 403

        # CSRF check blocks forged owner POSTs.
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(owner, backend=PASSWORD_BACKEND)
        for url, payload in post_urls:
            assert csrf_client.post(url, payload).status_code == 403

        # Owner gets private/no-store responses.
        client.force_login(owner, backend=PASSWORD_BACKEND)
        for url in get_urls:
            resp = client.get(url)
            assert resp.status_code == 200
            cc = resp["Cache-Control"]
            assert "private" in cc and "no-store" in cc

    def test_reserved_route_words_never_shadow_supplier_slugs(self, client: Any) -> None:
        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierSnapshot
        from apps.core.admin_site import PASSWORD_BACKEND

        owner = User.objects.create_superuser("slug-owner@example.test", phone="09120000303")
        client.force_login(owner, backend=PASSWORD_BACKEND)
        for slug in ("offers", "changes", "status", "rate", "refresh-all"):
            SupplierSnapshot.objects.create(key=slug, display_name=f"Vendor {slug}")
            resp = client.get(
                reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": slug})
            )
            assert resp.status_code == 200
            assert f"Vendor {slug}" in resp.content.decode()

    def test_shared_rate_refresh_all_pagination_and_unverified_badge(
        self, client: Any, settings: Any
    ) -> None:
        from django.urls import reverse
        from huey.contrib.djhuey import HUEY

        from apps.accounts.models import User
        from apps.catalog import supplier_feed
        from apps.catalog.models import SupplierItem, SupplierSnapshot
        from apps.catalog.supplier_queue import SUPPLIER_HUEY
        from apps.core.admin_site import PASSWORD_BACKEND

        now = timezone.now()
        sup_a = SupplierSnapshot.objects.create(
            key="primary",
            display_name="Shop A",
            currency="USD",
            item_count=35,
            fetched_at=now,
            items_synced_at=now,
        )
        sup_b = SupplierSnapshot.objects.create(
            key="second",
            display_name="Shop B",
            currency="USD",
            item_count=30,
            fetched_at=now - datetime.timedelta(minutes=10),
            items_synced_at=now - datetime.timedelta(minutes=10),
            last_error_code="upstream_error",
            last_error_at=now - datetime.timedelta(minutes=1),
        )
        SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    supplier=sup_a if idx < 35 else sup_b,
                    product_id=f"item-{idx:03d}",
                    source_index=idx,
                    name=f"ChatGPT Plan {idx:03d}",
                    search_text=f"chatgpt plan {idx:03d} item-{idx:03d}",
                    product_type="account",
                    price_amount=Decimal(f"{idx + 1}.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal(f"{idx + 1}.00"),
                    stock_status="in_stock",
                    available=3,
                    section_key="chatgpt",
                )
                for idx in range(65)
            ]
        )

        owner = User.objects.create_superuser("panel-multi@example.test", phone="09120000304")
        client.force_login(owner, backend=PASSWORD_BACKEND)

        # Shared rate updates global setting cleanly.
        rate_resp = client.post(
            reverse("admin:catalog_product_supplier_rate"),
            {"usdt_rate": "98000", "next": reverse("admin:catalog_product_supplier_offers")},
        )
        assert rate_resp.status_code == 302
        assert supplier_feed.get_shared_usdt_rate() == 98_000

        # Refresh All queues strictly on SUPPLIER_HUEY and leaves main HUEY untouched.
        settings.SUPPLIER_PRODUCTS_URL = "https://supplier-a.example/api/products"
        settings.SUPPLIER_API_KEY = "slot-a-secret"
        main_before = HUEY.storage.queue_size()
        sup_before = SUPPLIER_HUEY.storage.queue_size()
        ra_resp = client.post(reverse("admin:catalog_product_supplier_refresh_all"))
        assert ra_resp.status_code == 302
        assert HUEY.storage.queue_size() == main_before
        assert SUPPLIER_HUEY.storage.queue_size() == sup_before + 1

        # Status JSON reports active job count cleanly.
        status_data = client.get(reverse("admin:catalog_product_supplier_status")).json()
        assert status_data["active_count"] == 1

        # Offers page 1 shows 60 items (verified sup_a first), page 2 shows remaining 5 from sup_b.
        p1 = client.get(reverse("admin:catalog_product_supplier_offers"))
        p2 = client.get(reverse("admin:catalog_product_supplier_offers"), {"page": 2})
        assert p1.status_code == 200 and p2.status_code == 200
        assert p1.context["page_obj"].object_list.__len__() == 60
        assert p2.context["page_obj"].object_list.__len__() == 5
        ids_p1 = {it["product_id"] for it in p1.context["offers"]}
        ids_p2 = {it["product_id"] for it in p2.context["offers"]}
        assert ids_p1.isdisjoint(ids_p2)
        assert len(ids_p1 | ids_p2) == 65
        assert "به‌روز نشد" in p1.content.decode()


class TestExpandedCategoriesAndMigration:
    @pytest.mark.parametrize(
        "title,upstream_cat,expected",
        [
            ("ChatGPT Plus 1 Month Private", "", "chatgpt"),
            ("Claude Pro 1M Account", "", "claude"),
            ("Gemini Pro 1 Year Student", "", "google_ai"),
            ("OpenAI API Key $100 Tier 3", "", "ai_api_credits"),
            ("Claude API Credit $50 Console", "", "ai_api_credits"),
            ("OpenRouter $25 Balance", "", "ai_api_credits"),
            ("Vertex AI Credit $300 Account", "", "ai_api_credits"),
            ("DeepSeek API Relay Key", "", "ai_api_credits"),
            ("Adobe Creative Cloud All Apps", "", "design_editing"),
            ("CapCut Pro 1 Month", "", "design_editing"),
            ("Canva Pro Team Invite", "", "design_editing"),
            ("Figma Professional Edu", "", "design_editing"),
            ("Netflix 4K UHD 1 Month", "", "streaming_media"),
            ("Spotify Premium Individual 12M", "", "streaming_media"),
            ("YouTube Premium Family Slot", "", "streaming_media"),
            ("Steam Wallet $20 Global Gift Card", "", "gaming_giftcards"),
            ("Xbox Game Pass Ultimate 3 Months", "", "gaming_giftcards"),
            ("PlayStation Plus Deluxe 12M", "", "gaming_giftcards"),
            ("Roblox 800 Robux Code", "", "gaming_giftcards"),
            ("Apple Gift Card $15 US iTunes", "", "gaming_giftcards"),
            ("SheerID Student Verification Link", "", "verification_student"),
            ("K12 Teacher Verify Service", "", "verification_student"),
            ("UNiDAYS Verified Student Account", "", "verification_student"),
            ("Edu Mail .edu Fresh Inbox", "", "verification_student"),
            # Generic item name falls back to upstream category.
            ("Starter Bundle 1M", "Gaming & Gift Cards", "gaming_giftcards"),
            ("Monthly Pass VIP", "Streaming Entertainment", "streaming_media"),
        ],
    )
    def test_classify_item_section_covers_new_categories(
        self, title: str, upstream_cat: str, expected: str
    ) -> None:
        from apps.catalog import supplier_feed

        assert supplier_feed.classify_item_section(title, upstream_cat) == expected
        assert expected in supplier_feed.SECTION_LABELS
        assert "editing_media" not in supplier_feed.SECTION_LABELS

    @pytest.mark.django_db
    def test_legacy_editing_media_section_filter_matches_split_sections(self, client: Any) -> None:
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.catalog import supplier_feed
        from apps.catalog.models import SupplierItem, SupplierItemChange, SupplierSnapshot

        User = get_user_model()
        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="legacy-sec",
            display_name="Shop Legacy",
            currency="USD",
            item_count=3,
            fetched_at=now,
            items_synced_at=now,
        )
        SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    supplier=snap,
                    product_id="cap-1",
                    source_index=0,
                    name="CapCut Pro 1M",
                    search_text="capcut pro 1m cap-1",
                    product_type="account",
                    price_amount=Decimal("2.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("2.00"),
                    stock_status="in_stock",
                    available=5,
                    section_key="design_editing",
                ),
                SupplierItem(
                    supplier=snap,
                    product_id="nf-1",
                    source_index=1,
                    name="Netflix 4K 1M",
                    search_text="netflix 4k 1m nf-1",
                    product_type="account",
                    price_amount=Decimal("3.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("3.00"),
                    stock_status="in_stock",
                    available=4,
                    section_key="streaming_media",
                ),
                SupplierItem(
                    supplier=snap,
                    product_id="vpn-1",
                    source_index=2,
                    name="NordVPN 1Y",
                    search_text="nordvpn 1y vpn-1",
                    product_type="account",
                    price_amount=Decimal("4.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("4.00"),
                    stock_status="in_stock",
                    available=2,
                    section_key="vpn_security",
                ),
            ]
        )
        SupplierItemChange.objects.bulk_create(
            [
                SupplierItemChange(
                    supplier=snap,
                    product_id="cap-1",
                    item_name="CapCut Pro 1M",
                    section_key="design_editing",
                    kind=SupplierItemChange.Kind.PRICE_DROP,
                ),
                SupplierItemChange(
                    supplier=snap,
                    product_id="nf-1",
                    item_name="Netflix 4K 1M",
                    section_key="streaming_media",
                    kind=SupplierItemChange.Kind.RESTOCKED,
                ),
                SupplierItemChange(
                    supplier=snap,
                    product_id="vpn-1",
                    item_name="NordVPN 1Y",
                    section_key="vpn_security",
                    kind=SupplierItemChange.Kind.ADDED,
                ),
            ]
        )

        qs, _counts = supplier_feed.query_supplier_items(section="editing_media", now=now)
        assert {it.product_id for it in qs} == {"cap-1", "nf-1"}

        chg_qs = supplier_feed.query_supplier_changes(section="editing_media")
        assert {c.product_id for c in chg_qs} == {"cap-1", "nf-1"}

        owner = User.objects.create_superuser("legacy-sec@example.test", phone="09120000399")
        from apps.core.admin_site import PASSWORD_BACKEND

        client.force_login(owner, backend=PASSWORD_BACKEND)
        offers_resp = client.get(
            reverse("admin:catalog_product_supplier_offers"), {"section": "editing_media"}
        )
        assert offers_resp.status_code == 200
        assert {o["product_id"] for o in offers_resp.context["offers"]} == {"cap-1", "nf-1"}

        changes_resp = client.get(
            reverse("admin:catalog_product_supplier_changes"), {"section": "editing_media"}
        )
        assert changes_resp.status_code == 200
        assert {c["product_id"] for c in changes_resp.context["changes"]} == {"cap-1", "nf-1"}

    @pytest.mark.django_db
    def test_reclassify_migration_forward_and_reverse_preserves_rows(self) -> None:
        import importlib

        from django.apps import apps as django_apps

        from apps.catalog.models import SupplierItem, SupplierItemChange, SupplierSnapshot

        mig = importlib.import_module("apps.catalog.migrations.0059_reclassify_supplier_sections")
        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="mig-sec",
            display_name="Shop Mig",
            currency="USD",
            item_count=5,
            fetched_at=now,
            items_synced_at=now,
        )
        items = SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    supplier=snap,
                    product_id="p-adobe",
                    source_index=0,
                    name="Adobe Photoshop CC",
                    search_text="adobe photoshop cc p-adobe",
                    product_type="account",
                    price_amount=Decimal("5.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("5.00"),
                    stock_status="in_stock",
                    section_key="editing_media",
                ),
                SupplierItem(
                    supplier=snap,
                    product_id="p-spotify",
                    source_index=1,
                    name="Spotify Premium 1M",
                    search_text="spotify premium 1m p-spotify",
                    product_type="account",
                    price_amount=Decimal("1.50"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("1.50"),
                    stock_status="in_stock",
                    section_key="editing_media",
                ),
                SupplierItem(
                    supplier=snap,
                    product_id="p-steam",
                    source_index=2,
                    name="Steam Gift Card $20",
                    search_text="steam gift card $20 p-steam",
                    product_type="code",
                    price_amount=Decimal("19.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("19.00"),
                    stock_status="in_stock",
                    section_key="other",
                ),
                SupplierItem(
                    supplier=snap,
                    product_id="p-api",
                    source_index=3,
                    name="OpenRouter API Credit $10",
                    search_text="openrouter api credit $10 p-api",
                    product_type="code",
                    price_amount=Decimal("10.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("10.00"),
                    stock_status="in_stock",
                    section_key="other",
                ),
                SupplierItem(
                    supplier=snap,
                    product_id="p-sheer",
                    source_index=4,
                    name="SheerID Student Verification",
                    search_text="sheerid student verification p-sheer",
                    product_type="manual",
                    price_amount=Decimal("3.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("3.00"),
                    stock_status="manual",
                    section_key="other",
                ),
            ]
        )
        assert len(items) == 5
        SupplierItemChange.objects.bulk_create(
            [
                SupplierItemChange(
                    supplier=snap,
                    product_id="p-adobe",
                    item_name="Adobe Photoshop CC",
                    section_key="editing_media",
                    kind=SupplierItemChange.Kind.ADDED,
                ),
                SupplierItemChange(
                    supplier=snap,
                    product_id="p-spotify",
                    item_name="Spotify Premium 1M",
                    section_key="editing_media",
                    kind=SupplierItemChange.Kind.ADDED,
                ),
                SupplierItemChange(
                    supplier=snap,
                    product_id="p-steam",
                    item_name="Steam Gift Card $20",
                    section_key="other",
                    kind=SupplierItemChange.Kind.ADDED,
                ),
            ]
        )

        # Forward
        mig._reclassify_forward(django_apps, None)
        by_pid = {
            row.product_id: row.section_key for row in SupplierItem.objects.filter(supplier=snap)
        }
        assert by_pid == {
            "p-adobe": "design_editing",
            "p-spotify": "streaming_media",
            "p-steam": "gaming_giftcards",
            "p-api": "ai_api_credits",
            "p-sheer": "verification_student",
        }
        chg_by_pid = {
            row.product_id: row.section_key
            for row in SupplierItemChange.objects.filter(supplier=snap)
        }
        assert chg_by_pid == {
            "p-adobe": "design_editing",
            "p-spotify": "streaming_media",
            "p-steam": "gaming_giftcards",
        }

        # Reverse -> back to pre-0058 keys cleanly (zero orphaned section keys)
        mig._reclassify_reverse(django_apps, None)
        rev_by_pid = {
            row.product_id: row.section_key for row in SupplierItem.objects.filter(supplier=snap)
        }
        assert rev_by_pid == {
            "p-adobe": "editing_media",
            "p-spotify": "editing_media",
            "p-steam": "other",
            "p-api": "other",
            "p-sheer": "other",
        }
        rev_chg = {
            row.product_id: row.section_key
            for row in SupplierItemChange.objects.filter(supplier=snap)
        }
        assert rev_chg == {
            "p-adobe": "editing_media",
            "p-spotify": "editing_media",
            "p-steam": "other",
        }

        # Forward again is idempotent
        mig._reclassify_forward(django_apps, None)
        again = {
            row.product_id: row.section_key for row in SupplierItem.objects.filter(supplier=snap)
        }
        assert again == by_pid


class TestPrePaginationOfferFiltersAndDirectoryOverview:
    @pytest.mark.django_db
    def test_currency_usd_range_and_fresh_only_filter_before_pagination(self, client: Any) -> None:
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.catalog import supplier_feed
        from apps.catalog.models import SupplierItem, SupplierSnapshot

        User = get_user_model()
        now = timezone.now()
        fresh_sup = SupplierSnapshot.objects.create(
            key="fresh-shop",
            display_name="Fresh Shop",
            currency="USD",
            item_count=3,
            fetched_at=now,
            items_synced_at=now,
        )
        stale_sup = SupplierSnapshot.objects.create(
            key="stale-shop",
            display_name="Stale Shop",
            currency="USDT",
            item_count=1,
            fetched_at=now - datetime.timedelta(hours=12),
            items_synced_at=now - datetime.timedelta(hours=12),
        )
        errored_sup = SupplierSnapshot.objects.create(
            key="err-shop",
            display_name="Errored Shop",
            currency="VND",
            item_count=1,
            fetched_at=now,
            items_synced_at=now,
            last_error_code="upstream_error",
            last_error_at=now,
        )
        SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    supplier=fresh_sup,
                    product_id="usd-5",
                    source_index=0,
                    name="ChatGPT Plus $5",
                    search_text="chatgpt plus $5 usd-5",
                    product_type="account",
                    price_amount=Decimal("5.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("5.00"),
                    stock_status="in_stock",
                    available=10,
                    section_key="chatgpt",
                    upstream_category="AI Tools",
                ),
                SupplierItem(
                    supplier=fresh_sup,
                    product_id="usd-25",
                    source_index=1,
                    name="Claude Pro $25",
                    search_text="claude pro $25 usd-25",
                    product_type="account",
                    price_amount=Decimal("25.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("25.00"),
                    stock_status="in_stock",
                    available=4,
                    section_key="claude",
                ),
                SupplierItem(
                    supplier=fresh_sup,
                    product_id="usdt-12-oos",
                    source_index=2,
                    name="ChatGPT Team $12",
                    search_text="chatgpt team $12 usdt-12-oos",
                    product_type="account",
                    price_amount=Decimal("12.00"),
                    price_currency="USDT",
                    usd_equivalent_price=Decimal("12.00"),
                    stock_status="out_of_stock",
                    available=0,
                    section_key="chatgpt",
                ),
                SupplierItem(
                    supplier=stale_sup,
                    product_id="usdt-8-stale",
                    source_index=0,
                    name="ChatGPT Stale $8",
                    search_text="chatgpt stale $8 usdt-8-stale",
                    product_type="account",
                    price_amount=Decimal("8.00"),
                    price_currency="USDT",
                    usd_equivalent_price=Decimal("8.00"),
                    stock_status="in_stock",
                    available=2,
                    section_key="chatgpt",
                ),
                SupplierItem(
                    supplier=errored_sup,
                    product_id="vnd-100k",
                    source_index=0,
                    name="Spotify VND",
                    search_text="spotify vnd vnd-100k",
                    product_type="account",
                    price_amount=Decimal("100000"),
                    price_currency="VND",
                    usd_equivalent_price=None,
                    stock_status="in_stock",
                    available=6,
                    section_key="streaming_media",
                ),
            ]
        )

        # USD range [4, 15] must match usd-5, usdt-12-oos, usdt-8-stale (excludes $25 & VND)
        qs, sec_counts = supplier_feed.query_supplier_items(
            min_usd=Decimal("4"),
            max_usd=Decimal("15"),
            now=now,
        )
        assert {it.product_id for it in qs} == {"usd-5", "usdt-12-oos", "usdt-8-stale"}
        assert sec_counts == {"chatgpt": 3}

        # Currency filter for exact VND
        qs_vnd, vnd_counts = supplier_feed.query_supplier_items(currency="VND", now=now)
        assert {it.product_id for it in qs_vnd} == {"vnd-100k"}
        assert vnd_counts == {"streaming_media": 1}

        # fresh_only must match strictly fresh + no error + in_stock + not inferred OOS
        qs_fresh, fresh_counts = supplier_feed.query_supplier_items(fresh_only=True, now=now)
        assert {it.product_id for it in qs_fresh} == {"usd-5", "usd-25"}
        assert fresh_counts == {"chatgpt": 1, "claude": 1}

        # End-to-end Offers view applies filters before pagination & tolerates malformed bounds.
        owner = User.objects.create_superuser("offers-filt@example.test", phone="09120000401")
        from apps.core.admin_site import PASSWORD_BACKEND

        client.force_login(owner, backend=PASSWORD_BACKEND)
        resp = client.get(
            reverse("admin:catalog_product_supplier_offers"),
            {"currency": "usd_group", "min_usd": "4", "max_usd": "10", "fresh": "1"},
        )
        assert resp.status_code == 200
        assert resp.context["matched_count"] == 1
        assert [o["product_id"] for o in resp.context["offers"]] == ["usd-5"]
        # The supplier's own category is one of the details, a press away on the offer itself.
        details = client.get(resp.context["offers"][0]["action"]["url"])
        assert "AI Tools" in details.content.decode()

        # Persian decimal separator (۱۲٫۵) and valid grouping filter accurately.
        fa_resp = client.get(
            reverse("admin:catalog_product_supplier_offers"),
            {"min_usd": "۷٫۵", "max_usd": "۱۲٫۵"},
        )
        assert fa_resp.status_code == 200
        assert not fa_resp.context["errors"]
        assert {o["product_id"] for o in fa_resp.context["offers"]} == {
            "usdt-8-stale",
            "usdt-12-oos",
        }

        # Invalid grouping (1,5) or malformed bounds must show validation error and NEVER widen.
        for bad_params, bad_field, echoed in (
            ({"max_usd": "1,5"}, "max_usd", "1,5"),
            ({"max_usd": "$"}, "max_usd", "$"),
            ({"min_usd": "not-a-number", "max_usd": "-5"}, "min_usd", "not-a-number"),
        ):
            bad_resp = client.get(
                reverse("admin:catalog_product_supplier_offers"),
                bad_params,
            )
            assert bad_resp.status_code == 200
            assert bad_resp.context["matched_count"] == 0
            assert bad_resp.context["offers"] == []
            assert bad_resp.context["errors"][bad_field]
            body = bad_resp.content.decode()
            assert "data-price-filter-error" in body
            assert 'aria-invalid="true"' in body
            assert echoed in body

    def test_parse_usd_bound_accepts_persian_decimals_and_rejects_bad_grouping(self) -> None:
        from django.core.exceptions import ValidationError

        from apps.catalog import supplier_feed

        assert supplier_feed.parse_usd_bound("") is None
        assert supplier_feed.parse_usd_bound("   ") is None
        assert supplier_feed.parse_usd_bound("0") == Decimal("0.0000")
        assert supplier_feed.parse_usd_bound("۱۲٫۵") == Decimal("12.5000")
        assert supplier_feed.parse_usd_bound("۱۲.۵") == Decimal("12.5000")
        assert supplier_feed.parse_usd_bound("$12.50") == Decimal("12.5000")
        assert supplier_feed.parse_usd_bound("1,250.75") == Decimal("1250.7500")
        assert supplier_feed.parse_usd_bound("۱٬۲۵۰٫۷۵") == Decimal("1250.7500")
        assert supplier_feed.parse_usd_bound("0.0005") == Decimal("0.0005")

        for bad in (
            "1,5",
            "۱٬۵",
            "1,23",
            "1,2345",
            "1,234٬567",
            ",500",
            "-5",
            "12.",
            "۱۲٫",
            ".5",
            "12.12345",
            "$",
            "$   ",
            "$$5",
            "abc",
            "1000001",
        ):
            with pytest.raises(ValidationError):
                supplier_feed.parse_usd_bound(bad)

    @pytest.mark.django_db
    def test_directory_overview_aggregates_kpis_and_wallet_balances_per_currency(
        self, client: Any, settings: Any
    ) -> None:
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.catalog.models import SupplierItem, SupplierSnapshot

        User = get_user_model()
        now = timezone.now()
        settings.SUPPLIER_CONNECTIONS = {
            "sup_a": {
                "profile_key": "sup_a",
                "adapter": "flat_catalog_v1",
                "products_url": "https://sup-a.example/v1/products",
                "balance_url": "",
                "api_key": "key-a",
                "auth_header": "X-API-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
            "sup_b": {
                "profile_key": "sup_b",
                "adapter": "flat_catalog_v1",
                "products_url": "https://sup-b.example/v1/products",
                "balance_url": "",
                "api_key": "key-b",
                "auth_header": "X-API-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
        }

        sup_a = SupplierSnapshot.objects.create(
            key="sup_a",
            display_name="Alpha Bot",
            currency="USD",
            item_count=2,
            fetched_at=now,
            items_synced_at=now,
            wallet_balance_amount=Decimal("12.50"),
            wallet_balance_currency="USD",
        )
        SupplierSnapshot.objects.create(
            key="sup_b",
            display_name="Beta Bot",
            currency="VND",
            item_count=0,
            fetched_at=now - datetime.timedelta(hours=1),
            last_error_code="upstream_error",
            last_error_at=now,
            wallet_balance_amount=Decimal("250000"),
            wallet_balance_currency="VND",
        )
        SupplierSnapshot.objects.create(
            key="manual_shop",
            display_name="Manual Shop",
            currency="USD",
            item_count=0,
        )
        SupplierItem.objects.create(
            supplier=sup_a,
            product_id="a-1",
            name="ChatGPT Plus",
            search_text="chatgpt plus a-1",
            product_type="account",
            price_amount=Decimal("5.00"),
            price_currency="USD",
            usd_equivalent_price=Decimal("5.00"),
            stock_status="in_stock",
            available=3,
            section_key="chatgpt",
        )

        owner = User.objects.create_superuser("dir-kpi@example.test", phone="09120000402")
        from apps.core.admin_site import PASSWORD_BACKEND

        client.force_login(owner, backend=PASSWORD_BACKEND)
        resp = client.get(reverse("admin:catalog_product_supplier"))
        assert resp.status_code == 200
        overview = resp.context["overview"]
        assert overview["total_suppliers"] == 3
        assert overview["connected_count"] == 2
        assert overview["fresh_count"] == 1
        assert overview["attention_count"] == 1
        assert overview["failed_connected_count"] == 1
        assert overview["total_offers"] == 1
        assert "$12.50" in overview["wallet_totals_display"]
        assert "250,000 VND" in overview["wallet_totals_display"]
        html = resp.content.decode()
        assert reverse("admin:catalog_product_supplier_retry_failed") in html
        assert (
            reverse("admin:catalog_product_supplier_refresh_one", kwargs={"supplier_key": "sup_a"})
            in html
        )

    @pytest.mark.django_db
    def test_type_and_currency_dropdowns_deduplicate_despite_model_ordering(
        self, client: Any
    ) -> None:
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.catalog.models import SupplierItem, SupplierSnapshot

        User = get_user_model()
        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="dedup-shop",
            display_name="Dedup Shop",
            currency="USD",
            item_count=4,
            fetched_at=now,
            items_synced_at=now,
        )
        SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    supplier=snap,
                    product_id=f"acc-{i}",
                    source_index=i,
                    name=f"ChatGPT Plan {i}",
                    search_text=f"chatgpt plan {i} acc-{i}",
                    product_type="account",
                    price_amount=Decimal("5.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("5.00"),
                    stock_status="in_stock",
                    available=3,
                    section_key="chatgpt",
                )
                for i in range(3)
            ]
            + [
                SupplierItem(
                    supplier=snap,
                    product_id="slot-1",
                    source_index=3,
                    name="Claude Slot",
                    search_text="claude slot slot-1",
                    product_type="slot",
                    price_amount=Decimal("4.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("4.00"),
                    stock_status="in_stock",
                    available=2,
                    section_key="claude",
                )
            ]
        )

        owner = User.objects.create_superuser("dedup-owner@example.test", phone="09120000405")
        from apps.core.admin_site import PASSWORD_BACKEND

        client.force_login(owner, backend=PASSWORD_BACKEND)

        detail_resp = client.get(
            reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": "dedup-shop"})
        )
        assert detail_resp.status_code == 200
        detail_options = detail_resp.context["options"]
        assert [k for k, _ in detail_options["type"]] == ["all", "account", "slot"]

        offers_resp = client.get(reverse("admin:catalog_product_supplier_offers"))
        assert offers_resp.status_code == 200
        offers_options = offers_resp.context["options"]
        assert [k for k, _ in offers_options["type"]] == ["all", "account", "slot"]
        assert [k for k, _ in offers_options["currency"]] == [
            "all",
            "usd_group",
            "USD",
        ]

    def test_brand_logo_resolver_maps_to_existing_static_svgs(self) -> None:
        from pathlib import Path

        from django.conf import settings

        from apps.catalog import supplier_feed

        static_root = Path(settings.BASE_DIR) / "static"
        for _, slug in supplier_feed._BRAND_LOGOS:
            svg_path = static_root / "img" / "supplier-brands" / f"{slug}.svg"
            assert svg_path.is_file(), f"Missing brand SVG: {svg_path}"
            body = svg_path.read_text(encoding="utf-8")
            assert "<script" not in body.lower()
            assert "style=" not in body.lower()

        assert supplier_feed.resolve_brand_logo("ChatGPT Plus 1M") == (
            "img/supplier-brands/openai.svg"
        )
        assert supplier_feed.resolve_brand_logo("Claude Pro Team") == (
            "img/supplier-brands/claude.svg"
        )
        assert supplier_feed.resolve_brand_logo("YTB Premium 12M") == (
            "img/supplier-brands/youtube.svg"
        )
        assert supplier_feed.resolve_brand_logo("Google One 12M") == (
            "img/supplier-brands/google-one.svg"
        )
        assert supplier_feed.resolve_brand_logo("GOOLGE ULLTRA 20X") == (
            "img/supplier-brands/google-one.svg"
        )
        assert supplier_feed.resolve_brand_logo("Unrecognized Service XYZ") == ""

    @pytest.mark.parametrize(
        ("title", "upstream_cat", "expected"),
        [
            ("Google One 12M", "", "google_ai"),
            ("Google AI Pro 1 Year", "", "google_ai"),
            ("Google Workspace Business 1M", "", "google_ai"),
            ("Google Flow Ultra 45K", "", "google_ai"),
            ("6k credit 3 Months", "GOOLGE ULLTRA 20X", "google_ai"),
            ("Veo4 Ultra 25k Credit 1M", "", "google_ai"),
            ("Admin MS365 12M", "", "social_messaging"),
            ("HiggField Starter 1M", "", "ai_video_image"),
            ("Fil Mora creative assets 3m", "", "design_editing"),
            ("YTB Premium Admin 1M", "", "streaming_media"),
            ("Railway Pro 12M", "", "ai_coding_writing"),
        ],
    )
    def test_refined_section_classifier_catches_common_variants(
        self, title: str, upstream_cat: str, expected: str
    ) -> None:
        from apps.catalog import supplier_feed

        assert supplier_feed.classify_item_section(title, upstream_cat) == expected


@pytest.mark.django_db
class TestSupplierDirectoryRecovery:
    def _configure_two_suppliers(self, settings: Any) -> None:
        settings.SUPPLIER_CONNECTIONS = {
            "shop_a": {
                "profile_key": "shop_a",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://shop-a.example/api/products",
                "balance_url": "",
                "api_key": "key-a",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
            "shop_b": {
                "profile_key": "shop_b",
                "adapter": "buyer_envelope_v2",
                "products_url": "https://shop-b.example/api/products",
                "balance_url": "",
                "api_key": "key-b",
                "auth_header": "X-Api-Key",
                "auth_scheme": "header",
                "catalog_mode": "full",
            },
        }

    def test_two_failed_suppliers_retrying_one_creates_one_job_and_preserves_other(
        self, client: Any, settings: Any, monkeypatch: Any
    ) -> None:
        from datetime import timedelta
        from decimal import Decimal
        from unittest.mock import MagicMock

        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog import supplier_queue
        from apps.catalog.models import SupplierItem, SupplierRefreshJob, SupplierSnapshot

        self._configure_two_suppliers(settings)
        owner = User.objects.create_superuser("recovery-owner@example.test")
        client.force_login(owner)
        now = timezone.now()
        old_fetch = now - timedelta(hours=2)
        old_attempt = now - timedelta(minutes=10)

        snap_a = SupplierSnapshot.objects.create(
            key="shop_a",
            display_name="Shop Alpha",
            item_count=1,
            fetched_at=old_fetch,
            last_attempted_at=old_attempt,
            last_error_code="timeout",
            last_error_at=old_attempt,
        )
        snap_b = SupplierSnapshot.objects.create(
            key="shop_b",
            display_name="Shop Beta",
            item_count=1,
            fetched_at=old_fetch,
            last_attempted_at=old_attempt,
            last_error_code="upstream_error",
            last_error_at=old_attempt,
        )
        SupplierItem.objects.create(
            supplier=snap_a,
            product_id="a-1",
            name="Alpha Plus",
            price_amount=Decimal("6.00"),
            usd_equivalent_price=Decimal("6.00"),
            stock_status="in_stock",
            available=5,
        )
        SupplierItem.objects.create(
            supplier=snap_b,
            product_id="b-1",
            name="Beta Plus",
            price_amount=Decimal("7.00"),
            usd_equivalent_price=Decimal("7.00"),
            stock_status="in_stock",
            available=3,
        )

        # Keep job in QUEUED state without running the external fetch.
        enqueue_mock = MagicMock()
        monkeypatch.setattr(supplier_queue, "execute_supplier_refresh_job", enqueue_mock)

        retry_url = reverse(
            "admin:catalog_product_supplier_refresh_one", kwargs={"supplier_key": "shop_a"}
        )
        first = client.post(
            retry_url,
            {"next": reverse("admin:catalog_product_supplier") + "?status=attention"},
            HTTP_ACCEPT="application/json",
        )
        assert first.status_code == 202
        payload = first.json()
        assert payload["ok"] is True
        assert payload["supplier_key"] == "shop_a"
        assert payload["job"]["status"] == SupplierRefreshJob.Status.QUEUED

        # Double-click / concurrent retry while queued is refused with 409 and no second job.
        second = client.post(retry_url, {}, HTTP_ACCEPT="application/json")
        assert second.status_code == 409
        assert second.json()["code"] == "refresh_in_progress"

        assert SupplierRefreshJob.objects.filter(supplier=snap_a).count() == 1
        assert SupplierRefreshJob.objects.filter(supplier=snap_b).count() == 0
        enqueue_mock.assert_called_once()

        snap_b.refresh_from_db()
        assert snap_b.last_error_code == "upstream_error"
        assert snap_b.fetched_at == old_fetch
        assert SupplierItem.objects.filter(supplier=snap_b, is_active=True).count() == 1

    def test_rate_limit_and_suspicious_drop_recovery_metadata_and_guards(
        self, client: Any, settings: Any
    ) -> None:
        from datetime import timedelta
        from decimal import Decimal

        from django.urls import reverse
        from django.utils.html import escape

        from apps.accounts.models import User
        from apps.catalog.models import SupplierItem, SupplierRefreshJob, SupplierSnapshot
        from apps.core.panel_links import with_return_to

        self._configure_two_suppliers(settings)
        owner = User.objects.create_superuser("recovery-states@example.test")
        client.force_login(owner)
        now = timezone.now()
        old_fetch = now - timedelta(hours=3)
        old_attempt = now - timedelta(minutes=2)

        snap_rl = SupplierSnapshot.objects.create(
            key="shop_a",
            display_name="Rate Limited Shop",
            item_count=1,
            fetched_at=old_fetch,
            last_attempted_at=now,
            last_error_code="rate_limited",
            last_error_at=now,
            retry_after_until=now + timedelta(minutes=5),
        )
        snap_drop = SupplierSnapshot.objects.create(
            key="shop_b",
            display_name="Drop Shop",
            item_count=2,
            fetched_at=old_fetch,
            last_attempted_at=old_attempt,
            last_error_code="suspicious_drop",
            last_error_at=old_attempt,
        )
        SupplierItem.objects.create(
            supplier=snap_rl,
            product_id="rl-1",
            name="Preserved RL Offer",
            price_amount=Decimal("5.00"),
            usd_equivalent_price=Decimal("5.00"),
            stock_status="in_stock",
            available=4,
        )
        SupplierItem.objects.create(
            supplier=snap_drop,
            product_id="dr-1",
            name="Preserved Drop Offer",
            price_amount=Decimal("8.00"),
            usd_equivalent_price=Decimal("8.00"),
            stock_status="in_stock",
            available=9,
        )

        # Early retry on rate-limited supplier returns 429 and creates no job.
        rl_resp = client.post(
            reverse(
                "admin:catalog_product_supplier_refresh_one", kwargs={"supplier_key": "shop_a"}
            ),
            {},
            HTTP_ACCEPT="application/json",
        )
        assert rl_resp.status_code == 429
        assert rl_resp.json()["code"] == "rate_limited"
        assert 1 <= rl_resp.json()["wait_seconds"] <= 60, "the owner waits a minute at the most"
        assert SupplierRefreshJob.objects.filter(supplier=snap_rl).count() == 0

        # Status JSON carries recovery metadata and overview counts.
        status_resp = client.get(reverse("admin:catalog_product_supplier_status"))
        assert status_resp.status_code == 200
        data = status_resp.json()
        by_key = {row["key"]: row for row in data["suppliers"]}
        assert data["overview"]["attention_count"] == 2
        assert by_key["shop_a"]["recovery_kind"] == "rate_limited"
        assert by_key["shop_a"]["next_action_kind"] == "wait"
        assert 1 <= by_key["shop_a"]["wait_seconds"] <= 60
        assert by_key["shop_a"]["fetched_at"] is not None
        assert by_key["shop_a"]["last_attempted_display"]

        assert by_key["shop_b"]["recovery_kind"] == "suspicious_drop"
        assert by_key["shop_b"]["next_action_kind"] == "drop_review"
        assert by_key["shop_b"]["drop_review_url"].endswith("#supplier-drop-review")
        assert SupplierItem.objects.filter(supplier=snap_drop, is_active=True).count() == 1

        # The directory has its own tab for what needs review, and a link to the drop review.
        body = client.get(reverse("admin:catalog_product_supplier")).content.decode()
        assert 'data-dir-status="attention"' in body
        # That link knows the way back to the supplier's row in this list.
        row_url = f"{reverse('admin:catalog_product_supplier')}#supplier-shop_b"
        review_url = with_return_to(by_key["shop_b"]["drop_review_url"], row_url)
        assert review_url.endswith("#supplier-drop-review") and escape(review_url) in body
        assert "بررسی و تأیید فهرست جدید" in body

    def test_status_endpoint_reads_consistent_job_snapshot_wallet_and_diff_chips(
        self, client: Any, settings: Any, django_assert_num_queries: Any
    ) -> None:
        from datetime import timedelta
        from decimal import Decimal

        from django.urls import reverse

        from apps.accounts.models import User
        from apps.catalog.models import SupplierRefreshJob, SupplierSnapshot

        self._configure_two_suppliers(settings)
        owner = User.objects.create_superuser("consistent-status@example.test")
        client.force_login(owner)
        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="shop_a",
            display_name="Wallet Shop",
            item_count=3,
            fetched_at=now,
            wallet_balance_amount=Decimal("42.50"),
            wallet_balance_currency="USD",
            wallet_balance_updated_at=now,
            wallet_error_code="wallet_timeout",
            last_diff_summary={"price_drops": 2, "restocked": 1},
        )
        old_job = SupplierRefreshJob.objects.create(
            supplier=snap,
            token="tok-old",  # noqa: S106
            status=SupplierRefreshJob.Status.FAILED,
            error_code="timeout",
            queued_at=now - timedelta(minutes=10),
            finished_at=now - timedelta(minutes=9),
        )
        new_job = SupplierRefreshJob.objects.create(
            supplier=snap,
            token="tok-new",  # noqa: S106
            status=SupplierRefreshJob.Status.SUCCEEDED,
            queued_at=now - timedelta(minutes=1),
            finished_at=now,
        )

        # Single atomic SQL query fetches snapshots + latest job together (plus session/auth + batch check).
        # The last one asks whether the connected supplier without a list was deleted.
        with django_assert_num_queries(5):
            resp = client.get(reverse("admin:catalog_product_supplier_status"))
        assert resp.status_code == 200
        payload = resp.json()
        row = next(item for item in payload["suppliers"] if item["key"] == "shop_a")
        assert row["job"]["id"] == new_job.pk
        assert row["job"]["id"] != old_job.pk
        assert row["job"]["status"] == SupplierRefreshJob.Status.SUCCEEDED
        assert row["wallet_balance_display"] == "$42.50"
        assert row["wallet_error_code"] == "wallet_timeout"
        assert row["wallet_balance_updated_at_display"]
        assert payload["overview"]["wallet_totals_display"] == "$42.50"
        assert len(row["diff_chips"]) == 2
        assert any("کاهش قیمت" in chip["label"] for chip in row["diff_chips"])
        assert any("دوباره موجود شد" in chip["label"] for chip in row["diff_chips"])
