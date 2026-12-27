"""Where to reach a person is defined once and read everywhere.

The Telegram handle was typed into five templates and the hours into three.
A shop that sends a buyer to a stale handle sends them to a stranger, so
the details live in `apps.core.support` and no template spells them out.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest import mock

import pytest
from django.conf import settings
from django.urls import reverse

from apps.core import support
from apps.core.email import render_email
from apps.core.views import EMAIL_PREVIEWS

pytestmark = pytest.mark.django_db

TEMPLATES = Path(settings.BASE_DIR) / "templates"


def test_no_template_spells_out_a_support_detail():
    details = support.details()
    literals = {
        details["telegram"],
        details["telegram_url"].split("//", 1)[1],
        details["email"],
        details["hours_range"],
    }
    found = [
        f"{path.relative_to(TEMPLATES).as_posix()}: {literal}"
        for path in TEMPLATES.rglob("*")
        if path.suffix in {".html", ".txt"}
        for literal in literals
        if literal in path.read_text(encoding="utf-8")
    ]
    assert not found


def test_the_scan_would_see_a_typed_handle():
    """The control: the literal is what a template would contain."""
    assert support.details()["telegram"] == "@premshop_support"
    assert "@premshop_support" in '<bdi class="latin">@premshop_support</bdi>'


@pytest.mark.parametrize("url", ["/", "/faq/", "/search/?q=x", "/no-such-page/"])
def test_every_page_reaches_the_same_person(client, url):
    details = support.details()

    body = client.get(url).content.decode()

    assert f'href="{details["telegram_url"]}"' in body, "the header's support link"
    assert details["telegram"] in body, "the footer's handle"
    assert details["hours"] in body
    # Any other hours range means a second literal crept back in. A range
    # followed by «ساعت» is a delivery window, which is a different fact.
    ranges = set(re.findall(r"[۰-۹]+ تا [۰-۹]+(?![۰-۹])(?! ساعت)", body))
    assert ranges <= {details["hours_range"]}, ranges


def test_the_support_link_has_a_name_at_every_width(client):
    """The name includes visible hours and survives an icon-only layout."""
    body = client.get(reverse("home")).content.decode()

    name = f'پشتیبانی {support.details()["hours"]} در تلگرام'
    assert re.search(r'class="v-support"[^>]*aria-label="' + re.escape(name) + '"', body)


def test_every_email_gets_the_same_details():
    captured = {}

    def capture(name, context):
        captured.update(context)
        return "x"

    with mock.patch("apps.core.email.render_to_string", side_effect=capture):
        render_email("sms_budget", EMAIL_PREVIEWS["sms_budget"])

    assert captured["support"] == support.details()
    assert captured["support"]["email"] == settings.SUPPORT_EMAIL


def test_the_support_address_uses_the_shop_domain():
    assert support.details()["email"] == "support@premshop.ir"


def test_storefront_telegram_links_open_a_new_tab():
    telegram_href = re.compile(
        r"""\bhref=["'](?:https://(?:t\.me|telegram\.me)/|{{\s*(?:support\.(?:telegram_url|channel_url)|telegram_bot_url|telegram\.deep_link)\b)"""
    )
    links = [
        (path.relative_to(TEMPLATES), tag)
        for path in TEMPLATES.rglob("*.html")
        if path.relative_to(TEMPLATES).parts[0] not in {"admin", "email", "unfold"}
        for tag in re.findall(r"<a\b[^>]*>", path.read_text(encoding="utf-8"))
        if telegram_href.search(tag)
    ]
    assert links
    assert not [path for path, tag in links if 'target="_blank"' not in tag]


@pytest.mark.parametrize("url", ["/", "/faq/", "/no-such-page/"])
def test_every_page_with_the_telegram_contact_also_offers_the_address(client, url):
    address = support.details()["email"]

    body = client.get(url).content.decode()

    assert f'<a href="mailto:{address}"' in body
    assert f'<bdi dir="ltr">{address}</bdi>' in body


def test_the_faq_support_line_names_the_address_beside_telegram(client):
    body = client.get(reverse("faq")).content.decode()
    intro = body.split('page-head__intro">', 1)[1].split("</p>", 1)[0]

    assert support.details()["telegram_url"] in intro
    assert f'href="mailto:{support.details()["email"]}"' in intro


def test_the_account_page_lists_the_address_with_the_telegram_handle(client, django_user_model):
    user = django_user_model.objects.create_user("buyer@example.com")
    client.force_login(user)

    body = client.get(reverse("account")).content.decode()

    assert f'href="mailto:{support.details()["email"]}"' in body
    assert f'<bdi dir="ltr">{support.details()["email"]}</bdi>' in body
