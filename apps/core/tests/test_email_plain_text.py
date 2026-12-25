"""The plain-text half of an email is not HTML, so nothing in it is escaped.

Rendered with the HTML defaults, a link with a query string arrived as `?a=1&amp;b=2`, which no longer
works once copied out of a text-only client. The HTML half keeps its escaping.
"""

from __future__ import annotations

from datetime import UTC, datetime
from html import unescape

import pytest
from django.core import mail
from django.utils.html import strip_tags

from apps.core import support
from apps.core.email import render_email, send_templated_email
from apps.core.views import EMAIL_PREVIEWS

LINK = "https://premshop.ir/d/x?a=1&b=2"
PRODUCT = "Tom's AT&T <Plus>"


OPERATOR_ALERTS = {"customer_claim", "sms_budget", "panel_signin", "many_openings"}


@pytest.mark.parametrize("name", sorted(set(EMAIL_PREVIEWS) - OPERATOR_ALERTS))
def test_both_parts_point_to_telegram_support(name):
    details = support.details()
    _, text, html = render_email(name, EMAIL_PREVIEWS[name])

    assert details["telegram"] in text
    assert f'href="{details["telegram_url"]}"' in html


@pytest.mark.parametrize("name", sorted(OPERATOR_ALERTS))
def test_operator_alerts_omit_customer_support_footer(name):
    details = support.details()
    _, text, html = render_email(name, EMAIL_PREVIEWS[name])

    assert details["telegram"] not in text
    assert details["telegram_url"] not in html
    assert "premshop.ir" in text and "premshop.ir" in html


@pytest.mark.django_db(transaction=True)
def test_the_delivery_message_keeps_its_link_name_and_subject_intact(settings):
    settings.EMAIL_QUOTA_RESET_DATE = datetime.now(UTC).date().replace(day=1).isoformat()
    context = {
        **EMAIL_PREVIEWS["delivery_completed"],
        "order_number": "PS-1&2",
        "product_name": PRODUCT,
        "order_url": LINK,
    }

    send_templated_email("delivery_completed", to=["customer@example.test"], context=context)

    message = mail.outbox[0]
    assert "PS-۱&۲" in message.subject
    assert PRODUCT in message.body
    assert LINK in message.body
    html = message.alternatives[0][0]
    assert PRODUCT in unescape(strip_tags(html)).replace("\u200e", "").replace("\u200f", "")
    assert PRODUCT not in html
    assert 'href="https://premshop.ir/d/x?a=1&amp;b=2"' in html


ORDER_NOTICES = [
    "delivery_completed",
    "input_reminder",
    "input_final_warning",
    "payment_confirmed",
    "payment_undone",
    "input_requested",
    "supply_delayed",
    "replacement_rejected",
    "item_refunded",
    "refund_returned",
    "item_cancelled",
]


@pytest.mark.parametrize("name", ORDER_NOTICES)
def test_an_order_link_in_plain_text_is_named_by_a_line_before_it(name):
    _, text, _ = render_email(name, {**EMAIL_PREVIEWS[name], "order_url": LINK})
    lines = [line.strip() for line in text.splitlines()]
    assert lines[lines.index(LINK) - 1] == "مشاهده‌ی سفارش:"
