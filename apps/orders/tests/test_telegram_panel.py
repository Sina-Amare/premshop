import json
import re
from datetime import timedelta
from urllib.parse import urlencode

import pytest
from django.conf import settings as django_settings
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.telegram import account_label
from apps.accounts.tests.test_telegram_link import framed
from apps.core import support
from apps.core import telegram_emoji as emoji
from apps.core.formatting import to_persian_digits
from apps.core.templatetags.fa import jalali, jalali_numeric
from apps.orders import services as orders
from apps.orders import status as order_status
from apps.orders import telegram_panel
from apps.orders.models import Order, OrderItem
from apps.orders.selectors import customer_orders, customer_summary, order_lead
from apps.orders.tests.test_delivery import NOTE, VALUE, deliver, queued
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel
from apps.payments.models import Refund
from apps.payments.services import record_manual_payment
from apps.payments.tests.test_refund_execution import execute

pytestmark = pytest.mark.django_db

S = OrderItem.Status
LISTS = ["l:unpaid", "l:current", "l:delivered", "l:cancelled"]
SUPPORT = {
    "text": f"{emoji.SUPPORT} پیام به پشتیبانی",
    "url": support.details()["telegram_url"],
    "style": "primary",
}
BACK_HOME = [{"text": f"{emoji.BACK} بازگشت", "callback_data": "p:home"}]


def share_url(site):
    return "https://t.me/share/url?" + urlencode({"url": site + reverse("home")})


def all_orders(site):
    return [{"text": f"{emoji.WEB} همه‌ی سفارش‌ها در سایت", "url": site + reverse("order-list")}]


def placed(user, plan):
    return orders.place_order(user=user, lines=[orders.OrderLine(plan, 1)])


def paid(order, operator):
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref=f"REF-{order.pk}"
    )
    return order


def targets(buttons):
    return [b.get("callback_data") or b.get("url") for row in buttons for b in row]


def shown_orders(buttons):
    return [t.removeprefix("p:o:") for t in targets(buttons) if t.startswith("p:o:")]


def links_in(text, buttons):
    hrefs = re.findall(r'(?:href|url)="([^"]+)"', text)
    return hrefs + [b["url"] for row in buttons for b in row if "url" in b]


def test_home_is_a_grid_counting_each_kind_of_order(buyer, plan, operator, settings):
    paid(placed(buyer, plan), operator)
    placed(buyer, plan)
    placed(User.objects.create_user("stranger@example.test"), plan)
    text, buttons = telegram_panel.render(buyer, "home")
    assert (
        f"<th>{emoji.ACCOUNT} حساب کاربری</th><td><code>{account_label(buyer)}</code></td>" in text
    )
    assert "<mark>۲ سفارش</mark>، ۱ در جریان، ۱ در انتظار پرداخت" in text
    framed(text, buttons)
    site = settings.SITE_URL
    assert buttons == [
        [
            {"text": f"{emoji.UNPAID} در انتظار پرداخت ۱", "callback_data": "p:l:unpaid"},
            {"text": f"{emoji.ACTIVE} در جریان ۱", "callback_data": "p:l:current"},
        ],
        [
            {"text": f"{emoji.DELIVERED} تحویل‌شده ۰", "callback_data": "p:l:delivered"},
            {"text": f"{emoji.CLOSED} لغوشده ۰", "callback_data": "p:l:cancelled"},
        ],
        # Buying is the home's one main action, so it alone is coloured.
        [{"text": f"{emoji.BUY} خرید از سایت", "url": site + reverse("home"), "style": "primary"}],
        [
            {"text": f"{emoji.ACCOUNT} حساب کاربری", "url": site + reverse("account")},
            {"text": f"{emoji.SUPPORT} پشتیبانی", "url": "https://t.me/premshop_support"},
        ],
        [{"text": f"{emoji.SHARE} معرفی به دوستان", "url": share_url(site)}],
    ]


def test_the_bot_files_every_order_where_the_sites_order_list_does(buyer, plan, operator):
    """The three orders the bot once filed by raw status: a lapsed window not yet swept, a refund
    still owed, and a delivered product beside one. The site files each by its lead state."""
    plan.input_type, plan.telegram_required, plan.max_quantity = "none", False, 2
    plan.save()
    # An open unpaid order blocks the next one, so the paid orders come first.
    queue = paid(placed(buyer, plan), operator)
    owed = paid(placed(buyer, plan), operator)
    cancel(owed.items.get(), operator)
    mixed = paid(orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 2)]), operator)
    first, second = mixed.items.order_by("pk")
    deliver(first, operator, note=NOTE)
    cancel(second, operator)
    delivered = paid(placed(buyer, plan), operator)
    deliver(delivered.items.get(), operator, note=NOTE)
    refunded = paid(placed(buyer, plan), operator)
    cancel(refunded.items.get(), operator)
    execute(refunded, list(Refund.objects.filter(order_item__order=refunded)), operator)
    withdrawn = placed(buyer, plan)
    orders.cancel_unpaid_order(order_id=withdrawn.pk, actor=buyer)
    # Last: placing another order would sweep it, and the open unpaid group has its own test.
    lapsed = placed(buyer, plan)
    Order.objects.filter(pk=lapsed.pk).update(
        unpaid_expires_at=timezone.now() - timedelta(minutes=1)
    )
    assert lapsed.items.get().status == S.PENDING_PAYMENT, "positive control: not yet swept"
    expected: dict[str, set[Order]] = {
        "unpaid": set(),
        "current": {queue, owed, mixed},
        "delivered": {delivered},
        "cancelled": {lapsed, withdrawn, refunded},
    }
    now = timezone.now()
    for key, members in expected.items():
        numbers = {str(order.order_number) for order in members}
        site = {
            str(order.order_number)
            for order in customer_orders(buyer)
            if order_status.tab_of(order_lead(order, now)) == key
        }
        shown = set(shown_orders(telegram_panel.render(buyer, f"l:{key}")[1]))
        assert shown == site == numbers, key
        text = telegram_panel.render(buyer, f"l:{key}")[0]
        assert order_status.TABS[key][0] in text


def test_every_order_shows_in_its_list_alone_and_is_counted_there(buyer, plan, operator):
    delivered, item = queued(buyer, plan, operator)
    deliver(item, operator, note=NOTE)
    active = paid(placed(buyer, plan), operator)
    closed = placed(buyer, plan)
    orders.cancel_unpaid_order(order_id=closed.pk, actor=buyer)
    unpaid = placed(buyer, plan)
    expected = {
        "l:delivered": [str(delivered.order_number)],
        "l:current": [str(active.order_number)],
        "l:cancelled": [str(closed.order_number)],
        "l:unpaid": [str(unpaid.order_number)],
    }
    assert {screen: shown_orders(telegram_panel.render(buyer, screen)[1]) for screen in LISTS} == (
        expected
    )
    grid = telegram_panel.render(buyer, "home")[1][:2]
    assert [b["text"][-1] for row in grid for b in row] == ["۱", "۱", "۱", "۱"]


def test_a_list_shows_the_customers_own_recent_orders(buyer, plan, operator, settings):
    stranger = paid(placed(User.objects.create_user("other@example.test"), plan), operator)
    mine = [paid(placed(buyer, plan), operator) for _ in range(telegram_panel.RECENT + 1)]
    text, buttons = telegram_panel.render(buyer, "l:current")
    framed(text, buttons)
    expected = [str(order.order_number) for order in reversed(mine[1:])]
    assert shown_orders(buttons) == expected
    assert f"سفارش {to_persian_digits(stranger.order_number)}" not in text
    assert buttons[-2:] == [all_orders(settings.SITE_URL), BACK_HOME]


def test_a_list_row_shows_the_order_its_product_status_and_date(buyer, plan, operator):
    order = paid(placed(buyer, plan), operator)
    text, _ = telegram_panel.render(buyer, "l:current")
    _header, row = re.findall(r"<tr>(.+?)</tr>", text)
    assert re.findall(r"<td>(.*?)</td>", row) == [
        f"{emoji.OTHER_PRODUCT} {to_persian_digits(order.order_number)}",
        "سرویس نمونه",
        "در حال آماده‌سازی",
        jalali_numeric(order.created_at),
    ]


def test_each_order_carries_its_products_emoji(buyer, plan):
    plan.product.name = "ChatGPT Plus"
    plan.product.save(update_fields=["name"])
    order = placed(buyer, plan)
    text, buttons = telegram_panel.render(buyer, "l:unpaid")
    number = to_persian_digits(order.order_number)
    assert buttons[0][0]["text"] == f"{emoji.PRODUCTS['chatgpt']} سفارش {number}"
    assert f"<td>{emoji.PRODUCTS['chatgpt']} {number}</td>" in text
    text, _ = telegram_panel.render(buyer, f"o:{order.order_number}")
    assert f"<h2>{emoji.PRODUCTS['chatgpt']} سفارش {number}</h2>" in text


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("ChatGPT Plus", "chatgpt"),
        ("Apple Music", "apple-music"),
        ("Apple Gift Card", "apple"),
        ("Google Play Gift Card", "google-play"),
        ("Google AI Pro", "google-ai"),
        ("Disney+", "disney"),
        ("GitHub Copilot", "github"),
    ],
)
def test_a_product_takes_the_emoji_of_its_narrowest_name(name, key):
    assert emoji.for_product(name) == emoji.PRODUCTS[key]


@pytest.mark.parametrize("name", ["Poetry Box", "سرویس نمونه", ""])
def test_an_unknown_product_takes_the_plain_box(name):
    # «Poetry» holds «poe», which must not make it the Poe chat app.
    assert emoji.for_product(name) == emoji.OTHER_PRODUCT


def test_an_order_screen_shows_its_facts_and_returns_to_its_list(buyer, plan, settings):
    order = placed(buyer, plan)
    text, buttons = telegram_panel.render(buyer, f"o:{order.order_number}")
    framed(text, buttons)
    assert f"سفارش {to_persian_digits(order.order_number)}</h2>" in text
    rows = dict(re.findall(r"<tr><th>(.+?)</th><td>(.+?)</td></tr>", text))
    assert rows[f"{emoji.STATUS} وضعیت"] == "<mark><b>در انتظار پرداخت</b></mark>"
    assert f"{emoji.DEADLINE} مهلت پرداخت" in rows
    assert "<tg-time " in rows[f"{emoji.DEADLINE} مهلت پرداخت"]
    assert rows[f"{emoji.PRODUCT} سرویس"] == "سرویس نمونه، یک ماهه"
    assert rows[f"{emoji.AMOUNT} مبلغ"] == "<b>۲۰۰,۰۰۰ تومان</b>"
    assert rows[f"{emoji.DATE} تاریخ ثبت"].startswith(f"{jalali(order.created_at)}، ساعت ")
    order_url = settings.SITE_URL + reverse("order-detail", args=[order.order_number])
    assert f'<tg-button type="copy_text" text="{order.order_number}">' in text
    assert f'<tg-button type="url" style="primary" url="{order_url}">' in text
    assert buttons == [[{"text": f"{emoji.BACK} بازگشت", "callback_data": "p:l:unpaid"}]]


def test_latin_product_names_and_support_handle_are_bidi_isolated(buyer, plan, operator):
    plan.product.name = "Apple Gift Card"
    plan.product.save(update_fields=["name"])
    plan.title = "۱۰ دلاری"
    plan.save(update_fields=["title"])
    order, item = queued(buyer, plan, operator)
    cancel(item, operator)
    text, buttons = telegram_panel.render(buyer, f"o:{order.order_number}")
    framed(text, buttons)
    assert "\u2068Apple Gift Card\u2069، ۱۰ دلاری" in text
    assert f"\u2066{support.details()['telegram']}\u2069" in text
    # Support button is primary in the keyboard, so the in-message page button stays neutral.
    assert 'type="url" style="primary"' not in text


# The bot names the one account a customer's message should go to, isolated left to right.
HANDLE = f"\u2066{support.details()['telegram']}\u2069"


@pytest.mark.parametrize(
    ("state", "card", "sentence"),
    [
        ("awaiting_input", {}, "روش ارسال اطلاعات فعال‌سازی را در صفحه‌ی سفارش ببینید."),
        (
            "refund_owed",
            {},
            f"شماره‌ی کارت یا شبای حسابی به نام خودتان را همراه شماره‌ی سفارش برای {HANDLE} بفرستید.",
        ),
        ("late", {}, f"برای پیگیری تحویل به {HANDLE} پیام بدهید."),
        ("replacement", {}, "فعلاً نیازی نیست کاری انجام دهید."),
        ("queued", {}, "فعلاً نیازی نیست کاری انجام دهید."),
        ("delivered", {"contact": False}, None),
        ("delivered", {"in_warranty": True}, f"مشکلی هست؟ به {HANDLE} پیام بدهید."),
        ("refunded", {"refund": 200_000}, "۲۰۰,۰۰۰ تومان به حسابتان واریز شد."),
        ("expired", {}, "مهلت ۲۴ ساعته‌ی پرداخت تمام شده است."),
        (
            "cancelled",
            {"reason": "customer_before_payment"},
            f"این سفارش را پیش از ثبت پرداخت لغو کردید. اگر مبلغی واریز کرده‌اید، شماره‌ی سفارش را برای {HANDLE} بفرستید.",
        ),
        (
            "cancelled",
            {"reason": ""},
            f"این سفارش پیش از ثبت پرداخت لغو شد. اگر مبلغی واریز کرده‌اید یا درباره‌ی لغو سؤالی دارید، شماره‌ی سفارش را برای {HANDLE} بفرستید.",
        ),
        (
            "cancelled",
            {"reason": "operator"},
            f"پشتیبانی سفارش را پیش از ثبت پرداخت لغو کرد. اگر مبلغی واریز کرده‌اید یا می‌خواهید دلیل لغو را بدانید، شماره‌ی سفارش را برای {HANDLE} بفرستید.",
        ),
    ],
)
def test_every_state_names_its_next_step_as_the_order_page_does(buyer, plan, state, card, sentence):
    summary = customer_summary(placed(buyer, plan))
    summary["card"] = {**summary["card"], **order_status.pill(state), **card}
    context = {**summary, "support": support.details(), "order_url": "/"}
    text = render_to_string("telegram/panel_order.html", context)
    assert "تماس بگیرید" not in text
    if sentence is None:
        assert "<aside>" not in text
    else:
        assert sentence in text


def test_mixed_unpaid_cancellation_reasons_do_not_blame_the_buyer(buyer, plan, operator):
    plan.max_quantity = 2
    plan.save(update_fields=["max_quantity"])
    order = orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 2)])
    first_item = order.items.order_by("pk").first()
    OrderItem.objects.filter(pk=first_item.pk).update(
        status=OrderItem.Status.CANCELLED,
        cancel_reason=OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT,
    )
    orders.cancel_unpaid_order(order_id=order.pk, actor=operator, note="لغو باقی سفارش")
    text, buttons = telegram_panel.render(buyer, f"o:{order.order_number}")
    framed(text, buttons)
    assert "لغو کردید" not in text
    assert "این سفارش پیش از ثبت پرداخت لغو شد." in text
    assert f"شماره‌ی سفارش را برای {HANDLE} بفرستید." in text


@pytest.mark.parametrize(
    ("state", "contact", "offered"),
    [
        ("awaiting_input", True, True),
        ("refund_owed", True, True),
        ("late", True, True),
        ("delivered", True, True),
        ("cancelled", True, True),
        # Writing to support is how an unpaid order is paid, and the bot never offers a payment.
        ("unpaid", True, False),
        ("queued", False, False),
        ("delivered", False, False),
    ],
)
def test_the_order_screen_offers_support_where_the_order_page_does(
    buyer, plan, monkeypatch, state, contact, offered
):
    order = placed(buyer, plan)
    summary = telegram_panel.customer_summary

    def forced(order):
        found = summary(order)
        found["card"] = {**found["card"], **order_status.pill(state), "contact": contact}
        return found

    monkeypatch.setattr(telegram_panel, "customer_summary", forced)
    text, buttons = telegram_panel.render(buyer, f"o:{order.order_number}")
    framed(text, buttons)
    assert ([SUPPORT] in buttons) is offered
    assert buttons[-1][0]["callback_data"].startswith("p:l:")


def test_a_refund_owed_screen_offers_support(buyer, plan, operator):
    order, item = queued(buyer, plan, operator)
    cancel(item, operator)
    _, buttons = telegram_panel.render(buyer, f"o:{order.order_number}")
    assert [SUPPORT] in buttons
    assert buttons[-1] == [{"text": f"{emoji.BACK} بازگشت", "callback_data": "p:l:current"}]


def test_the_bot_writes_the_shop_as_premshop():
    # The wordmark is «PremShop» in Latin everywhere (design-language, Email); the Persian
    # spelling belongs to search aliases only.
    base = django_settings.BASE_DIR
    sources = [base / "apps/accounts/telegram.py", *(base / "templates/telegram").glob("*.html")]
    for path in sources:
        assert "پرم‌شاپ" not in path.read_text(encoding="utf-8"), path


@pytest.mark.parametrize(
    "screen",
    [
        "o:{other}",
        "o:x",
        "o:",
        "o:-1",
        "o:" + "9" * 30,
        "o:²",
        "l:",
        "l:all",
        # The lists' names before they took the site's: an old button lands on the home.
        "l:active",
        "l:closed",
        "orders",
        "nonsense",
    ],
)
def test_a_screen_naming_no_order_or_list_of_the_customers_shows_the_home(buyer, plan, screen):
    other = placed(User.objects.create_user("other@example.test"), plan)
    text, _ = telegram_panel.render(buyer, screen.format(other=other.order_number))
    assert text == telegram_panel.render(buyer, "home")[0]


def screens(order):
    return ["home", *LISTS, f"o:{order.order_number}"]


def test_no_screen_carries_input_or_a_way_to_pay(buyer, plan, settings):
    order = placed(buyer, plan)
    OrderItem.objects.filter(order=order).update(customer_input="SECRET-INPUT")
    allowed = {
        settings.SITE_URL + reverse("home"),
        settings.SITE_URL + reverse("account"),
        settings.SITE_URL + reverse("order-list"),
        settings.SITE_URL + reverse("order-detail", args=[order.order_number]),
        "https://t.me/premshop_support",
        share_url(settings.SITE_URL),
    }
    for screen in screens(order):
        text, buttons = telegram_panel.render(buyer, screen)
        assert "SECRET-INPUT" not in text
        # Telegram requires its Stars for goods sold inside a bot: the bot only points to pages.
        assert set(links_in(text, buttons)) <= allowed


def test_a_delivered_credential_stays_off_every_screen(buyer, plan, operator):
    order, item = queued(buyer, plan, operator)
    deliver(item, operator, note=NOTE)
    for screen in screens(order):
        text, buttons = telegram_panel.render(buyer, screen)
        shown = text + json.dumps(buttons, ensure_ascii=False)
        assert VALUE not in shown and "note-secret-K9" not in shown


def test_catalogue_text_is_escaped_in_every_screen(buyer, plan):
    plan.product.name = "<b>&"
    plan.product.save(update_fields=["name"])
    order = placed(buyer, plan)
    for screen in ["l:unpaid", f"o:{order.order_number}"]:
        text, _ = telegram_panel.render(buyer, screen)
        assert "&lt;b&gt;&amp;" in text and "<b>&" not in text


def test_no_panel_button_opens_with_a_latin_letter(buyer, plan):
    # Telegram sets a button's direction from its first letter: a label opening with «Poe»
    # turns left to right and scrambles its Persian (docs/persian-voice.md). The screens
    # are rich messages laid out right to left as a whole (core.telegram).
    plan.product.name = "Poe"
    plan.product.save(update_fields=["name"])
    order = placed(buyer, plan)
    for screen in screens(order):
        _, buttons = telegram_panel.render(buyer, screen)
        for line in [b["text"] for row in buttons for b in row]:
            letters = [char for char in line if char.isalpha()]
            assert not letters or not letters[0].isascii(), line


def test_an_empty_list_says_so(buyer, settings):
    text, buttons = telegram_panel.render(buyer, "l:current")
    assert order_status.TABS["current"][1] in text
    assert buttons == [all_orders(settings.SITE_URL), BACK_HOME]


def test_every_panel_screen_keeps_the_frame(buyer, plan, operator):
    delivered, item = queued(buyer, plan, operator)
    deliver(item, operator, note=NOTE)
    owed, owed_item = queued(buyer, plan, operator)
    cancel(owed_item, operator)
    unpaid = placed(buyer, plan)
    for order in (delivered, owed, unpaid):
        for screen in screens(order):
            framed(*telegram_panel.render(buyer, screen))


def test_home_isolates_the_half_hidden_number_left_to_right(buyer):
    User.objects.filter(pk=buyer.pk).update(phone="09123456789")
    buyer.refresh_from_db()
    text, _ = telegram_panel.render(buyer, "home")
    assert "\N{LEFT-TO-RIGHT ISOLATE}۰۹۱۲•••۶۷۸۹\N{POP DIRECTIONAL ISOLATE}" in text


def test_home_names_no_account_that_has_neither_number_nor_email(buyer):
    # Its number moved to another account: «•••@» must not stand in for a name it lacks.
    User.objects.filter(pk=buyer.pk).update(phone=None, email="")
    buyer.refresh_from_db()
    text, buttons = telegram_panel.render(buyer, "home")
    framed(text, buttons)
    assert "•••" not in text and emoji.ACCOUNT not in text
