"""The shop's Content Security Policy: on every shop answer, its errors included, and on
none of the panel's, the styleguide's or the email previews'."""

import pytest
from django.urls import reverse

from apps.orders.tests.conftest import plan as plan

pytestmark = pytest.mark.django_db

POLICY = (
    "default-src 'self'; script-src 'self'; style-src-attr 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'self'; form-action 'self'; "
    "frame-ancestors 'none'"
)


def test_shop_pages_and_a_missing_one_carry_the_policy(client, plan):
    for path in (
        reverse("home"),
        reverse("product", args=[plan.product.slug]),
        reverse("login-code"),
        "/no-such-page/",
        # The tracking page draws its own errors (OrderPagePrivacy), the policy kept.
        "/track/not-a-token/",
    ):
        assert client.get(path).get("Content-Security-Policy") == POLICY, path


def test_a_server_error_carries_the_policy(client, monkeypatch):
    def fails(*args, **kwargs):
        raise RuntimeError("forced")

    monkeypatch.setattr("apps.catalog.views.render", fails)
    client.raise_request_exception = False
    response = client.get(reverse("faq"))
    assert response.status_code == 500
    assert response["Content-Security-Policy"] == POLICY


def test_the_panel_the_styleguide_and_the_email_previews_go_without(admin_client, settings):
    settings.DEBUG = True
    for path in (
        reverse("admin:index"),
        reverse("admin:login"),
        reverse("styleguide"),
        reverse("email-previews"),
    ):
        response = admin_client.get(path)
        assert response.status_code in (200, 302), path
        assert "Content-Security-Policy" not in response, path
