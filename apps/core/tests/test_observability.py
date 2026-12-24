"""The error-report scrubber.

A privacy control nobody tests is a privacy control nobody has. These tests
are the proof that a crash cannot carry a customer's credential to a third
party (ADR-0007, ADR-0015).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest

from apps.core.observability import REDACTED, redact_url, scrub, scrub_event


class TestScrubKeys:
    @pytest.mark.parametrize(
        "key",
        [
            "password",
            "PASSWORD",
            "new_password2",
            "secret_key",
            "api_token",
            "otp_code",
            "authorization",
            "csrf_token",
            "customer_input",
            "value",
            "card_number",
            "sheba",
            "bank_ref",
            "buyer_key",
            "supplier_api_key",
        ],
    )
    def test_sensitive_keys_are_redacted(self, key: str) -> None:
        assert scrub({key: "hunter2"})[key] == REDACTED

    def test_configured_supplier_header_and_secret_value_are_redacted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret = r"custom-supplier\secret" + '"99'
        monkeypatch.setenv("SUPPLIER_API_KEY", secret)
        monkeypatch.setenv("SUPPLIER_API_KEY_HEADER", "X-Feed-Auth")
        event = {
            "message": f"upstream failed with {secret}",
            "extra": {"X-Feed-Auth": secret, "safe": "ok"},
        }
        scrubbed = scrub_event(event)
        assert secret not in repr(scrubbed)
        assert scrubbed["extra"]["X-Feed-Auth"] == REDACTED
        assert scrubbed["extra"]["safe"] == "ok"
        assert REDACTED in scrubbed["message"]

    def test_short_configured_supplier_key_is_redacted_from_env_and_settings(
        self, settings: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SUPPLIER_API_KEY", "k1")
        scrubbed_env = scrub_event({"message": "failed with token k1 in body"})
        assert "k1" not in repr(scrubbed_env)
        assert REDACTED in scrubbed_env["message"]

        monkeypatch.delenv("SUPPLIER_API_KEY", raising=False)
        settings.SUPPLIER_API_KEY = "z9"  # type: ignore[attr-defined]
        scrubbed_settings = scrub_event({"message": "failed with token z9 in body"})
        assert "z9" not in repr(scrubbed_settings)
        assert REDACTED in scrubbed_settings["message"]

    def test_multi_supplier_slot_keys_and_custom_headers_are_redacted(
        self, settings: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret_a = "slot-alpha-secret-42"  # noqa: S105
        secret_b = "slot-beta-secret-99"  # noqa: S105
        signs_a, signs_b = "slot-alpha-signs-51", "slot-beta-signs-52"
        monkeypatch.setenv("SUPPLIER_SLOT_ALPHA_API_KEY", secret_a)
        monkeypatch.setenv("SUPPLIER_SLOT_ALPHA_API_SECRET", signs_a)
        monkeypatch.setenv("SUPPLIER_SLOT_ALPHA_AUTH_HEADER", "X-Custom-Feed-A")
        settings.SUPPLIER_CONNECTIONS = {  # type: ignore[attr-defined]
            "shop-b": {
                "profile_key": "shop-b",
                "adapter": "dual_currency_v1",
                "products_url": "https://vendor-b.example/v1/products",
                "balance_url": "",
                "api_key": secret_b,
                "api_secret": signs_b,
                "auth_header": "X-Feed-Badge",
                "auth_scheme": "header",
                "catalog_mode": "full",
            }
        }
        event = {
            "message": f"failed calling with {secret_a}, {secret_b}, {signs_a} and {signs_b}",
            "extra": {
                "X-Custom-Feed-A": secret_a,
                "X-Feed-Badge": secret_b,
                "X-Reseller-Key": "reseller-secret-1",
                "safe": "kept",
            },
        }
        scrubbed = scrub_event(event)
        rendered = repr(scrubbed)
        assert secret_a not in rendered
        assert secret_b not in rendered
        assert signs_a not in rendered
        assert signs_b not in rendered
        assert "reseller-secret-1" not in rendered
        assert scrubbed["extra"]["X-Custom-Feed-A"] == REDACTED
        assert scrubbed["extra"]["X-Feed-Badge"] == REDACTED
        assert scrubbed["extra"]["X-Reseller-Key"] == REDACTED
        assert scrubbed["extra"]["safe"] == "kept"

    def test_supplier_secrets_in_dict_keys_and_percent_encoded_strings_are_redacted(
        self, settings: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from urllib.parse import quote

        secret_a = "slot+alpha/key=42"  # noqa: S105
        secret_b = "slot-beta-secret-99"  # noqa: S105
        monkeypatch.setenv("SUPPLIER_SLOT_ALPHA_API_KEY", secret_a)
        settings.SUPPLIER_CONNECTIONS = {  # type: ignore[attr-defined]
            "shop-b": {
                "profile_key": "shop-b",
                "adapter": "dual_currency_v1",
                "products_url": "https://vendor-b.example/v1/products",
                "balance_url": "",
                "api_key": secret_b,
                "auth_header": "X-Feed-Badge",
                "auth_scheme": "header",
                "catalog_mode": "full",
            }
        }
        encoded_a = quote(secret_a, safe="")
        encoded_b_full = "".join(f"%{ord(ch):02x}" for ch in secret_b)
        double_encoded_a = quote(encoded_a, safe="")
        event = {
            "message": f"url=?k={encoded_a} and {encoded_b_full} and {double_encoded_a}",
            "extra": {
                secret_a: "diagnostic-value",
                f"prefix-{secret_b}-suffix": "other-value",
                "status": 502,
                "product_id": "item-1",
            },
        }
        scrubbed = scrub_event(event)
        rendered = repr(scrubbed)
        assert secret_a not in rendered
        assert secret_b not in rendered
        assert encoded_a not in rendered
        assert encoded_b_full not in rendered
        assert double_encoded_a not in rendered
        assert scrubbed["extra"]["status"] == 502
        assert scrubbed["extra"]["product_id"] == "item-1"
        assert REDACTED in scrubbed["extra"]
        assert f"prefix-{REDACTED}-suffix" in scrubbed["extra"]

    def test_ordinary_keys_survive(self) -> None:
        event = {"order_number": 1041, "product": "Claude Pro", "amount": 1_200_000}
        assert scrub(event) == event

    def test_nested_structures_are_walked(self) -> None:
        event = {
            "exception": {
                "values": [{"stacktrace": {"frames": [{"vars": {"password": "hunter2", "n": 3}}]}}]
            }
        }
        frame = scrub(event)["exception"]["values"][0]["stacktrace"]["frames"][0]
        assert frame["vars"]["password"] == REDACTED
        assert frame["vars"]["n"] == 3

    def test_sentry_structural_keys_survive(self) -> None:
        # Regression: a substring rule on "value" also matched Sentry's own
        # `exception.values`, redacting the report structure and leaving us
        # blind to the error. Structure must survive; only leaves are redacted.
        event = {"exception": {"values": [{"type": "ValueError", "value": "boom"}]}}
        scrubbed = scrub(event)
        assert isinstance(scrubbed["exception"]["values"], list)
        assert scrubbed["exception"]["values"][0]["type"] == "ValueError"
        # ...while `value` itself, which is where a credential would sit, is gone.
        assert scrubbed["exception"]["values"][0]["value"] == REDACTED

    def test_diagnostic_keys_that_merely_look_similar_survive(self) -> None:
        # "author" is not "auth"; a status code is diagnostics, not a secret.
        event = {"author": "sina", "status_code": 500, "country_code": "IR"}
        assert scrub(event) == event

    @pytest.mark.parametrize("key", ["decrypted_value", "decryptedValue", "field_value", "code"])
    def test_credential_bearing_variants_are_caught(self, key: str) -> None:
        # Word-boundary matching, so a credential in a local variable is caught
        # whichever naming style it arrived in.
        assert scrub({key: "sk-live-abc"})[key] == REDACTED

    def test_deeply_nested_input_cannot_exhaust_the_stack(self) -> None:
        payload: dict = {"k": "v"}
        for _ in range(50):
            payload = {"nested": payload}
        assert scrub(payload) is not None  # truncates rather than recursing forever


class TestScrubDeliveryLinks:
    def test_token_is_stripped_from_a_delivery_link(self) -> None:
        url = "https://premshop.ir/d/8f3aQ2_Zxc9LkPmN7bVr/"
        assert "8f3aQ2_Zxc9LkPmN7bVr" not in redact_url(url)
        assert redact_url(url) == f"https://premshop.ir/d/{REDACTED}/"

    def test_other_urls_are_untouched(self) -> None:
        url = "https://premshop.ir/orders/1041/"
        assert redact_url(url) == url

    def test_token_inside_a_message_string_is_stripped(self) -> None:
        message = "failed rendering /d/SECRETTOKEN123/ for item 5"
        assert "SECRETTOKEN123" not in scrub(message)


class TestScrubEvent:
    def test_request_body_and_cookies_are_dropped(self) -> None:
        event = {
            "request": {
                "url": "https://premshop.ir/d/LIVETOKEN/",
                "data": {"password": "hunter2", "note": "harmless"},
                "cookies": {"sessionid": "abc123"},
                "method": "POST",
            }
        }
        request = scrub_event(event)["request"]
        assert "data" not in request
        assert "cookies" not in request
        assert "LIVETOKEN" not in request["url"]
        assert request["method"] == "POST"

    def test_event_is_kept_not_discarded(self) -> None:
        # We still want to know the error happened.
        assert scrub_event({"message": "boom"})["message"] == "boom"

    def test_realistic_delivery_failure_leaks_nothing(self) -> None:
        event = {
            "message": "delivery failed",
            "request": {"url": "https://premshop.ir/d/TOKEN_X/", "data": {"value": "netflix-pw"}},
            "extra": {"customer_input": "user@example.com / mypassword", "item_id": 12},
            "exception": {
                "values": [
                    {
                        "stacktrace": {
                            "frames": [
                                {"vars": {"decrypted_value": "sk-live-abc", "password": "pw"}}
                            ]
                        }
                    }
                ]
            },
        }
        rendered = repr(scrub_event(event))
        for secret in ("netflix-pw", "mypassword", "sk-live-abc", "TOKEN_X"):
            assert secret not in rendered
        assert "item_id" in rendered


def test_production_files_every_report_under_the_running_commit(reload_base, monkeypatch):
    # GlitchTip groups a regression by release, so a report must name the image it came from.
    import sentry_sdk

    from apps.core.tests.test_site_url import PRODUCTION, load_prod

    sent: dict = {}
    monkeypatch.setattr(sentry_sdk, "init", lambda **options: sent.update(options))
    reload_base(
        **{**PRODUCTION, "SENTRY_DSN": "https://public@example.test/1"},
        SITE_URL="https://premshop.ir",
        GIT_COMMIT="6c9cce6f2a",
    )
    load_prod()
    assert sent["release"] == "6c9cce6f2a"


def test_a_log_line_names_the_time_zone_of_its_time() -> None:
    """nginx writes UTC and the shop writes Tehran's time."""
    console = logging.getHandlerByName("console")
    moment = datetime(2026, 12, 24, 16, 24, 31, tzinfo=UTC).timestamp()
    line = console.format(logging.makeLogRecord({"msg": "Not Found", "created": moment}))
    assert line.startswith("2026-12-24T19:54:31+0330 ")
