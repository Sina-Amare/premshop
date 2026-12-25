"""Tests for the email templates and the send helper.

Email is the login and delivery channel, so the failures worth guarding are the
quiet ones: a template that stops compiling, an HTML part that silently goes
missing (leaving customers a bare text mail), a newline reaching a header, and a
development-only preview route staying reachable in production.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from django.conf import settings
from django.core import mail

from apps.core.email import render_email, send_templated_email
from apps.core.views import EMAIL_PREVIEWS


def test_every_email_template_has_a_preview_entry():
    """Every guard below is parametrized over EMAIL_PREVIEWS, so a message missing
    from it is skipped by all of them without a word. That is how `signin_alert`
    shipped at S2 outside every leak check. A message is its `.subject.txt` file."""
    templates_dir = Path(settings.BASE_DIR) / "templates" / "email"
    messages = {
        path.name.removesuffix(".subject.txt") for path in templates_dir.glob("*.subject.txt")
    }

    assert messages == set(EMAIL_PREVIEWS), f"missing previews: {messages - set(EMAIL_PREVIEWS)}"


def test_payment_preview_describes_the_order_without_a_single_item():
    _, text, html = render_email("payment_confirmed", EMAIL_PREVIEWS["payment_confirmed"])
    for part in (text, html):
        assert "محصول:" not in part


@pytest.mark.parametrize("has_policies", [True, False])
def test_the_receipt_points_to_the_saved_terms_and_carries_none(has_policies):
    """The order page keeps the frozen terms; the receipt links there (owner, 2026-12-01)."""
    context = dict(EMAIL_PREVIEWS["purchase_confirmation"])
    if not has_policies:
        context["policies"] = []
    _, text, html = render_email("purchase_confirmation", context)
    for part in (text, html):
        assert "#order-conditions" in part
        assert "قوانین و راه‌های تماس هنگام خرید" not in part
        for page in EMAIL_PREVIEWS["purchase_confirmation"]["policies"]:
            assert page["body"] not in part


@pytest.mark.parametrize("name", sorted(EMAIL_PREVIEWS))
def test_every_template_renders_all_three_parts(name):
    """A typo in any template is a broken send; CI catches it here instead."""
    subject, text, html = render_email(name, EMAIL_PREVIEWS[name])

    assert subject.strip()
    assert text.strip()
    assert html.lstrip().startswith("<!doctype html>")
    assert 'dir="rtl"' in html


@pytest.mark.parametrize("name", sorted(EMAIL_PREVIEWS))
def test_a_subject_prints_its_numbers_in_persian_digits(name):
    subject, _, _ = render_email(name, EMAIL_PREVIEWS[name])
    # The delivery code is the one Latin number: it is typed or pasted exactly as sent.
    subject = subject.replace(str(EMAIL_PREVIEWS[name].get("code", "")), "", 1)
    assert not any(char in "0123456789" for char in subject), subject


@pytest.mark.parametrize(
    "name",
    [
        "payment_confirmed",
        "payment_undone",
        "input_requested",
        "delivery_completed",
        "replacement_rejected",
        "supply_delayed",
        "item_cancelled",
        "item_refunded",
        "refund_returned",
    ],
)
def test_an_order_notice_names_its_state(name):
    _, text, html = render_email(name, EMAIL_PREVIEWS[name])
    assert "\nوضعیت: " in text and "وضعیت: " in html


@pytest.mark.parametrize("name", sorted(EMAIL_PREVIEWS))
def test_email_does_not_request_google_fonts(name):
    _, _, html = render_email(name, EMAIL_PREVIEWS[name])
    assert "fonts.googleapis.com" not in html
    assert "fonts.gstatic.com" not in html


EMAIL_VARIANTS: dict[str, tuple[str, dict[str, object]]] = {
    **{name: (name, context) for name, context in EMAIL_PREVIEWS.items()},
    "telegram_changed_unlinked": (
        "telegram_changed",
        {**EMAIL_PREVIEWS["telegram_changed"], "state": "unlinked"},
    ),
    "telegram_changed_unlinked_no_handle": (
        "telegram_changed",
        {**EMAIL_PREVIEWS["telegram_changed"], "state": "unlinked", "telegram": ""},
    ),
    "telegram_changed_moved": (
        "telegram_changed",
        {**EMAIL_PREVIEWS["telegram_changed"], "state": "moved"},
    ),
    "payment_undone_closed_again": (
        "payment_undone",
        {**EMAIL_PREVIEWS["payment_undone"], "due_at": None, "pill_state": "expired"},
    ),
    "item_cancelled_unpaid_customer": (
        "item_cancelled",
        {
            "order_number": 14050217,
            "order_url": "https://premshop.ir/account/orders/14050217/",
            "amount": 0,
            "products": ["اشتراک یک‌ماهه‌ی ChatGPT Plus", "گیفت کارت ۱۰ دلاری Apple"],
            "cancel_reason": "customer_before_payment",
            "pill_state": "cancelled",
        },
    ),
    "item_cancelled_unpaid_operator": (
        "item_cancelled",
        {
            "order_number": 14050217,
            "order_url": "https://premshop.ir/account/orders/14050217/",
            "amount": 0,
            "products": ["اشتراک یک‌ماهه‌ی ChatGPT Plus", "گیفت کارت ۱۰ دلاری Apple"],
            "cancel_reason": "operator",
            "pill_state": "cancelled",
        },
    ),
    "item_cancelled_unpaid_expired": (
        "item_cancelled",
        {
            "order_number": 14050217,
            "order_url": "https://premshop.ir/account/orders/14050217/",
            "amount": 0,
            "products": ["اشتراک یک‌ماهه‌ی ChatGPT Plus", "گیفت کارت ۱۰ دلاری Apple"],
            "cancel_reason": "expired",
            "pill_state": "expired",
        },
    ),
    "item_cancelled_paid_supply_owed": (
        "item_cancelled",
        {
            **EMAIL_PREVIEWS["item_cancelled"],
            "cancel_reason": "supply_failure",
            "pill_state": "refund_owed",
        },
    ),
    "item_cancelled_paid_input_timeout": (
        "item_cancelled",
        {
            **EMAIL_PREVIEWS["item_cancelled"],
            "cancel_reason": "input_timeout",
            "pill_state": "refund_owed",
        },
    ),
    "item_cancelled_paid_warranty_owed": (
        "item_cancelled",
        {
            **EMAIL_PREVIEWS["item_cancelled"],
            "cancel_reason": "warranty_refund",
            "pill_state": "refund_owed",
        },
    ),
    "item_cancelled_paid_zero": (
        "item_cancelled",
        {
            **EMAIL_PREVIEWS["item_cancelled"],
            "amount": 0,
            "cancel_reason": "warranty_refund",
            "pill_state": "cancelled",
        },
    ),
}


@pytest.mark.browser
@pytest.mark.parametrize("case", sorted(EMAIL_VARIANTS))
@pytest.mark.parametrize("width", [320, 390, 1440])
def test_email_fallback_layout_remains_readable(browser, case, width, tmp_path):
    from playwright.sync_api import expect

    name, variant_context = EMAIL_VARIANTS[case]
    _, _, html = render_email(name, variant_context)
    context = browser.new_context(viewport={"width": width, "height": 1000})
    page = context.new_page()
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    try:
        page.set_content(html)
        expect(page.locator("h1")).to_be_visible()
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        assert not requests
        page.screenshot(path=str(tmp_path / f"email-{case}-{width}.png"), full_page=True)
        page.emulate_media(color_scheme="dark")
        expect(page.locator("h1")).to_be_visible()
        page.screenshot(path=str(tmp_path / f"email-{case}-{width}-dark.png"), full_page=True)
        # Client colour inversion has no common CSS API. This records a full inversion
        # while the real-client pass checks the transformations each inbox applies.
        page.add_style_tag(content="html { filter: invert(1); }")
        page.screenshot(path=str(tmp_path / f"email-{case}-{width}-inverted.png"), full_page=True)
    finally:
        context.close()


@pytest.mark.parametrize("name", sorted(EMAIL_PREVIEWS))
def test_no_template_leaks_an_unrendered_placeholder(name):
    """A misspelled context key renders as empty, not as an error. Catch the shape."""
    _, text, html = render_email(name, EMAIL_PREVIEWS[name])

    for part in (text, html):
        for token in ("{{", "}}", "{%", "%}", "{#", "#}"):
            assert token not in part, f"{token} survived rendering in {name}"


def test_the_message_is_multipart_with_both_halves():
    """HTML-only mail scores worse with spam filters and is unreadable to some clients."""
    sent = send_templated_email(
        "telegram_changed",
        to=["customer@example.test"],
        context=EMAIL_PREVIEWS["telegram_changed"],
    )

    assert sent == 1
    message = mail.outbox[0]
    assert message.body.strip(), "the plain-text part must not be empty"
    assert len(message.alternatives) == 1
    html, mimetype = message.alternatives[0]
    assert mimetype == "text/html"
    assert "<!doctype html>" in html.lower()


def test_replies_go_to_the_support_mailbox():
    send_templated_email(
        "telegram_changed",
        to=["customer@example.test"],
        context=EMAIL_PREVIEWS["telegram_changed"],
    )

    assert mail.outbox[0].reply_to == [settings.SUPPORT_EMAIL]


def test_a_newline_in_the_context_cannot_inject_a_header():
    """The classic header-injection vector: everything after a raw newline in a
    header is parsed as a new header. The subject is normalised before it can."""
    poisoned = {**EMAIL_PREVIEWS["sms_budget"], "sent": "100\nBcc: attacker@example.test"}

    subject, _, _ = render_email("sms_budget", poisoned)

    assert "\n" not in subject
    assert "\r" not in subject
    assert "Bcc:" in subject, "the text survives — flattened onto one line, not executed"


def test_order_delivery_never_carries_the_credentials_themselves():
    """ADR-0008: the link is the sanctioned convenience; values never travel by email."""
    _, text, html = render_email("delivery_completed", EMAIL_PREVIEWS["delivery_completed"])

    for part in (text, html):
        assert "password" not in part.lower()
        assert "رمز" not in part


@pytest.mark.parametrize("name", sorted(EMAIL_PREVIEWS))
def test_the_preview_route_is_unreachable_in_production(client, settings, name):
    settings.DEBUG = False

    assert client.get(f"/dev/emails/{name}/").status_code == 404


@pytest.mark.parametrize("name", sorted(EMAIL_PREVIEWS))
def test_the_preview_route_renders_in_development(client, settings, name):
    settings.DEBUG = True

    response = client.get(f"/dev/emails/{name}/")

    assert response.status_code == 200
    assert b"<!doctype html>" in response.content.lower()


def test_no_template_anywhere_uses_a_multiline_hash_comment():
    """Django's lexer compiles {# ... #} WITHOUT re.DOTALL.

    A comment that crosses a newline is therefore never recognised as one, and is
    emitted as literal text. Regression: this shipped in the site's base template
    from S1 and in the first email layout, putting an English implementation note
    into the page source and into a customer's inbox. The guard covers every
    template in the project, not just email, because that is where it bit.
    """
    import re
    from pathlib import Path

    templates = Path(settings.BASE_DIR, "templates")
    offenders = [
        f"{path.relative_to(templates)}: {match.group(0)[:60]!r}"
        for path in templates.rglob("*.html")
        for match in re.finditer(r"\{#.*?#\}", path.read_text(encoding="utf-8"), re.S)
        if "\n" in match.group(0)
    ]

    assert not offenders, "use {% comment %} for multi-line notes: " + " | ".join(offenders)


@pytest.mark.parametrize("name", sorted(EMAIL_PREVIEWS))
def test_every_font_stack_names_platform_faces_after_vazirmatn(name):
    """Installed Persian fonts lead, with verified fallbacks for each platform."""
    import re

    _, _, html = render_email(name, EMAIL_PREVIEWS[name])
    stacks = re.findall(r"font-family:([^;]+);", html)

    assert stacks, "no font-family declaration found at all"
    for stack in stacks:
        faces = [face.strip().strip("'\"") for face in stack.split(",")]
        assert faces[0] == "Vazirmatn", f"the brand face must be preferred: {stack}"
        assert faces[-1] in {"sans-serif", "serif"}, f"no generic family at the end: {stack}"
        assert len(faces) >= 5, f"too few fallbacks to cover every platform: {stack}"
        assert {"Vazir", "IRANSans", "-apple-system", "Segoe UI", "Tahoma", "Arial"} <= set(faces)
        # Without a Persian face installed, Apple's system face, then Segoe UI on Windows 10
        # and 11 (the owner's pick for desktop Gmail, 2026-12-01), then Tahoma draw Persian at
        # reading size; Arial and Microsoft Sans Serif draw it small and cramped.
        assert (
            faces.index("Vazir")
            < faces.index("-apple-system")
            < faces.index("Segoe UI")
            < faces.index("Tahoma")
            < faces.index("Arial")
        )
        assert "Microsoft Sans Serif" not in faces


@pytest.mark.parametrize("name", sorted(EMAIL_PREVIEWS))
def test_tracking_is_zero_everywhere(name):
    """Arabic is cursive: tracking breaks the joins, so letter-spacing is banned.

    The emailed code's spaced digits were the one exception, and codes go by SMS
    now. A stray letter-spacing on Persian prose is invisible in review and wrong
    on screen.
    """
    import re

    _, _, html = render_email(name, EMAIL_PREVIEWS[name])
    spaced = re.findall(r'letter-spacing:\s*([^;"\']+)', html)

    for value in spaced:
        assert value.strip() == "0", f"unexpected tracking on Persian text: {value}"


def test_the_delivery_notice_points_to_the_signed_in_order_page():
    context = EMAIL_PREVIEWS["delivery_completed"]
    _, text, html = render_email("delivery_completed", context)

    for part in (text, html):
        assert context["order_url"] in part
        assert "/d/preview-token" not in part


@pytest.mark.parametrize("name", ["telegram_changed"])
def test_security_notice_names_support_instead_of_denying_site_signin(name):
    from django.utils.html import strip_tags

    _, text, html = render_email(name, EMAIL_PREVIEWS[name])
    for body in (text, strip_tags(html)):
        assert "پشتیبانی PremShop هیچ‌وقت رمز عبور یا کد ورود شما را نمی‌خواهد." in body
        assert "کد شما را نمی‌پرسد" not in body


def test_sms_budget_covers_both_code_sms_kinds_with_count_ceiling_and_tehran_time():
    """SMS_DAILY_BUDGET counts and stops both sign-in and delivery-code SMS; the operator
    alert keeps the count and timestamp in the facts card without repeating them in prose."""
    subject, text, html = render_email("sms_budget", EMAIL_PREVIEWS["sms_budget"])
    assert "کد ورود" not in subject
    assert "۱۰۰" in subject
    for body in (text, html):
        assert "۱۰۰ از ۳۰۰" in body
        assert "۱۴:۳۲" in body
        assert "کد ورود و نمایش تحویل" in body
        assert body.count("۱۴:۳۲") == 1
        assert "—" not in body
    assert text.count("۱۰۰") == 2  # heading and facts card only, not prose
    body_html = html.split("<h1", 1)[1]
    assert body_html.count("۱۰۰") == 2  # heading and facts card only, not prose


@pytest.mark.parametrize(
    "state,handle,expected",
    [
        ("linked", "@premshop_customer", "به حساب کاربری شما وصل شد"),
        ("moved", "@premshop_customer", "به حساب کاربری دیگری در PremShop منتقل شد"),
        ("unlinked", "@premshop_customer", "از حساب کاربری شما جدا شد"),
        ("unlinked", "", "حساب تلگرامتان"),
    ],
)
def test_telegram_changed_variants_render_tehran_time_glossary_and_action(state, handle, expected):
    context = {**EMAIL_PREVIEWS["telegram_changed"], "state": state, "telegram": handle}
    subject, text, html = render_email("telegram_changed", context)
    assert "حساب کاربری" in subject
    for body in (text, html):
        assert expected in body
        assert "۱۴:۳۲" in body
        assert "پشتیبانی PremShop هیچ‌وقت رمز عبور یا کد ورود شما را نمی‌خواهد." in body
        assert "—" not in body
    if state == "linked":
        assert context["account_url"] in text and context["account_url"] in html


def test_customer_claim_has_preheader_facts_button_and_tehran_time():
    subject, text, html = render_email("customer_claim", EMAIL_PREVIEWS["customer_claim"])
    assert "۱۴۰۵۰۲۱۷" in subject
    assert EMAIL_PREVIEWS["customer_claim"]["product_name"] in html.split("</h1>", 1)[0]
    for body in (text, html):
        assert "۱۴۰۵۰۲۱۷" in body
        assert EMAIL_PREVIEWS["customer_claim"]["product_name"] in body
        assert EMAIL_PREVIEWS["customer_claim"]["reason"] in body
        assert "۱۴:۳۲" in body
        assert EMAIL_PREVIEWS["customer_claim"]["panel_url"] in body
    assert 'bgcolor="#2459D3"' in html
