"""Production's headers, cookies and panel address, read from prod.py itself."""

from __future__ import annotations

import importlib
import os

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from django.urls import clear_url_caches, reverse

import config.urls
from apps.core.middleware import PANEL_COOKIE, PANEL_CSRF_COOKIE
from apps.core.tests.test_site_url import PRODUCTION, load_prod

PASSWORD = "a long enough passphrase"  # noqa: S105 — a fixture value, not a credential
# What nginx tells Django about the visitor's connection.
HTTPS = {"HTTP_X_FORWARDED_PROTO": "https"}


def route() -> None:
    importlib.reload(config.urls)
    clear_url_caches()


@pytest.fixture
def production(reload_base):
    """This test's settings switched to prod.py's security settings and panel path."""
    reload_base(**PRODUCTION, SITE_URL="https://premshop.ir")
    prod = load_prod()
    chosen = {
        name: getattr(prod, name)
        for name in dir(prod)
        if name.startswith(("SECURE_", "SESSION_COOKIE_", "CSRF_COOKIE_"))
        or name in {"X_FRAME_OPTIONS", "ADMIN_PATH"}
    }
    with override_settings(**chosen):
        route()
        yield prod
    route()


@pytest.mark.django_db
def test_security_headers_present(production, client, settings):
    page = client.get(reverse("home"), **HTTPS)

    assert page.status_code == 200
    # An hour while the shop is new, so a certificate mistake locks visitors out
    # for an hour rather than a year; the launch step raises it.
    assert page["Strict-Transport-Security"] == "max-age=3600; includeSubDomains"
    assert page["X-Content-Type-Options"] == "nosniff"
    assert page["Referrer-Policy"] == "same-origin"
    assert page["X-Frame-Options"] == "DENY"

    from apps.accounts import totp

    staff = get_user_model().objects.create_user(
        "panel@example.test", PASSWORD, phone="09127770008", is_staff=True
    )
    secret, _ = totp.provision_for_user(staff)
    form = client.get(reverse("admin:login"), **HTTPS)
    signed_in = client.post(
        reverse("admin:login"),
        {"username": "09127770008", "password": PASSWORD, "otp_code": totp.code_at(secret)},
        **HTTPS,
    )
    assert signed_in.status_code == 302
    for cookie in (
        form.cookies[PANEL_CSRF_COOKIE],
        signed_in.cookies[PANEL_COOKIE],
    ):
        assert cookie["secure"] and cookie["httponly"], cookie.key
        assert cookie["samesite"] == "Lax", cookie.key
    # The panel's own address, whatever ADMIN_PATH names it, so the browser sends it nowhere else.
    assert signed_in.cookies[PANEL_COOKIE]["path"] == reverse("admin:index") != "/admin/"


@pytest.mark.django_db
def test_admin_default_path_404(production, client):
    assert production.ADMIN_PATH != "admin/"
    assert client.get("/admin/", **HTTPS).status_code == 404
    assert client.get("/admin/login/", **HTTPS).status_code == 404

    assert reverse("admin:index") == f"/{production.ADMIN_PATH}"
    assert client.get(reverse("admin:index"), **HTTPS)["Location"].startswith(
        reverse("admin:login")
    )
    sign_in = client.get(reverse("admin:login"), **HTTPS)
    assert sign_in.status_code == 200
    assert 'name="password"' in sign_in.content.decode()


def test_the_launch_step_can_raise_hsts_from_the_environment(reload_base):
    reload_base(**PRODUCTION, SITE_URL="https://premshop.ir", SECURE_HSTS_SECONDS="31536000")
    assert load_prod().SECURE_HSTS_SECONDS == 31536000


@pytest.mark.parametrize("value", [None, ""])
def test_an_unset_or_empty_hsts_lifetime_means_an_hour(reload_base, value):
    reload_base(**PRODUCTION, SITE_URL="https://premshop.ir")
    os.environ.pop("SECURE_HSTS_SECONDS", None)
    if value is not None:
        os.environ["SECURE_HSTS_SECONDS"] = value
    assert load_prod().SECURE_HSTS_SECONDS == 3600


@pytest.mark.parametrize("value", ["0", "-5", "1h", "3600.5"])
def test_production_refuses_an_hsts_lifetime_that_is_not_a_positive_whole_number(
    reload_base, value
):
    """Django sends no header for 0 and an invalid max-age for a negative number."""
    reload_base(**PRODUCTION, SITE_URL="https://premshop.ir", SECURE_HSTS_SECONDS=value)
    with pytest.raises(ImproperlyConfigured, match="SECURE_HSTS_SECONDS"):
        load_prod()


@pytest.mark.parametrize("value", [None, "", "admin/", "Admin/", "/panel/", "panel", "a/b/"])
def test_production_refuses_to_start_without_a_non_default_admin_path(reload_base, value):
    reload_base(**PRODUCTION, SITE_URL="https://premshop.ir")
    if value is None:
        del os.environ["ADMIN_PATH"]
    else:
        os.environ["ADMIN_PATH"] = value
    with pytest.raises(ImproperlyConfigured, match="ADMIN_PATH"):
        load_prod()


def test_only_production_reads_the_panel_path_from_the_environment(reload_base):
    """A .env copied from production must not move the panel in development."""
    assert reload_base(**PRODUCTION, SITE_URL="https://premshop.ir").ADMIN_PATH == "admin/"
    assert load_prod().ADMIN_PATH == PRODUCTION["ADMIN_PATH"]
