"""SITE_URL is the base of every absolute address the shop prints, so production needs it.

A canonical link, a preview image or an email link built on the request's Host
header points wherever the client said it was; built on a missing setting it
points at a development address, and nothing on the page looks broken.
"""

from __future__ import annotations

import importlib

import pytest
from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured

# Every other check in prod.py, satisfied, so a failure here can only be the one a
# test breaks and not whichever variable the machine lacks.
PRODUCTION = {
    "PANEL_URL": "https://panel.premshop.ir",
    "EMAIL_HOST_USER": "relay-user",
    "EMAIL_HOST_PASSWORD": "relay-pass",
    "DEFAULT_FROM_EMAIL": "PremShop <support@premshop.ir>",
    "FIELD_ENCRYPTION_KEY": Fernet.generate_key().decode(),
    "FIELD_ENCRYPTION_KEY_FALLBACKS": "",
    "SENTRY_DSN": "",
    "ADMIN_PATH": "ops-7c2f/",
    "SMS_BACKEND": "smsir",
    "SMS_IR_API_KEY": "sms-key",
    "SMS_IR_LINE_NUMBER": "500032685089846",
    "SMS_IR_TEMPLATE_ID": "",
}


def load_prod():
    import config.settings.prod as prod

    return importlib.reload(prod)


@pytest.mark.parametrize(
    "broken",
    [
        {"FIELD_ENCRYPTION_KEY": ""},
        {"FIELD_ENCRYPTION_KEY": "not-a-fernet-key"},
        {"FIELD_ENCRYPTION_KEY_FALLBACKS": "not-a-fernet-key"},
        {"FIELD_ENCRYPTION_KEY_FALLBACKS": PRODUCTION["FIELD_ENCRYPTION_KEY"]},
    ],
)
def test_production_refuses_to_boot_without_usable_field_keys(reload_base, broken):
    reload_base(**{**PRODUCTION, **broken}, SITE_URL="https://premshop.ir")
    with pytest.raises(ImproperlyConfigured, match="FIELD_ENCRYPTION_KEY"):
        load_prod()


def test_production_boots_with_a_distinct_fallback_during_a_rotation(reload_base):
    fallback = Fernet.generate_key().decode()
    reload_base(
        **{**PRODUCTION, "FIELD_ENCRYPTION_KEY_FALLBACKS": fallback},
        SITE_URL="https://premshop.ir",
    )
    assert load_prod().field_keys == [PRODUCTION["FIELD_ENCRYPTION_KEY"], fallback]


def test_production_refuses_to_boot_without_site_url(reload_base):
    reload_base(**PRODUCTION, SITE_URL="")
    with pytest.raises(ImproperlyConfigured, match="SITE_URL"):
        load_prod()


def test_production_refuses_a_site_url_that_is_not_https(reload_base):
    reload_base(**PRODUCTION, SITE_URL="http://premshop.ir")
    with pytest.raises(ImproperlyConfigured, match="https"):
        load_prod()


def test_production_boots_with_one_and_keeps_scheme_and_host_only(reload_base):
    reload_base(**PRODUCTION, SITE_URL="https://PremShop.ir/")

    assert load_prod().SITE_URL == "https://premshop.ir"


@pytest.mark.parametrize(
    "value", ["premshop.ir", "https://premshop.ir/shop/", "https://premshop.ir/?a=1", "ftp://x.ir"]
)
def test_a_site_url_with_a_path_or_no_scheme_is_refused_at_startup(reload_base, value):
    """A path after the host would be doubled or lost in every link built on it."""
    with pytest.raises(ImproperlyConfigured, match="SITE_URL"):
        reload_base(SITE_URL=value)


def test_development_has_an_address_without_being_told_one(reload_base):
    base = reload_base(SITE_URL="", PANEL_URL="")
    assert base.SITE_URL == "http://127.0.0.1:8000"
    # The panel then answers wherever the shop does.
    assert base.PANEL_URL == ""


@pytest.mark.parametrize("value", ["", "http://panel.premshop.ir", "panel.premshop.ir"])
def test_production_refuses_to_boot_without_an_https_panel_address(reload_base, value):
    with pytest.raises(ImproperlyConfigured, match="PANEL_URL"):
        reload_base(**{**PRODUCTION, "PANEL_URL": value}, SITE_URL="https://premshop.ir")
        load_prod()


@pytest.mark.parametrize("value", ["https://premshop.ir", "https://PREMSHOP.ir:8443/"])
def test_the_panels_address_is_a_host_of_its_own(reload_base, value):
    """Another port is no wall either: a browser sends a host's cookies to all its ports."""
    with pytest.raises(ImproperlyConfigured, match="PANEL_URL needs a host of its own"):
        reload_base(SITE_URL="https://premshop.ir", PANEL_URL=value)


def test_production_answers_to_its_two_addresses_and_no_other(reload_base):
    """Neither list is typed a second time, so none can disagree with the addresses."""
    reload_base(
        **PRODUCTION,
        SITE_URL="https://premshop.ir",
        ALLOWED_HOSTS="*",
        CSRF_TRUSTED_ORIGINS="https://premshop.ir",
    )
    prod = load_prod()
    assert prod.ALLOWED_HOSTS == ["premshop.ir", "panel.premshop.ir"]
    # Each address takes forms from its own pages alone (test_panel_host.py).
    assert not hasattr(prod, "CSRF_TRUSTED_ORIGINS")
