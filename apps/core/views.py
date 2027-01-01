"""Core views: the health endpoint and the S1 style-guide page."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache

from apps.core.email import render_email


@never_cache
def healthz(request: HttpRequest) -> JsonResponse:
    """Report whether the app can reach its dependencies.

    Monitors poll this; a non-200 means "do not send traffic here". Checks grow
    as dependencies arrive, so this never claims to verify something that is not
    wired yet. The cache check earns its place: login codes and every rate-limit
    counter live there, so Redis being down means authentication is down — and
    without this line the endpoint reported "ok" while nobody could log in.
    """
    checks: dict[str, str] = {}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        checks["database"] = "ok"
    except Exception as exc:  # noqa: BLE001 — the reason is reported, not raised
        checks["database"] = f"error: {type(exc).__name__}"

    try:
        from django.core.cache import cache

        cache.set("healthz", "1", timeout=10)
        if cache.get("healthz") != "1":
            raise RuntimeError("cache did not return what it was given")
        checks["cache"] = "ok"
    except Exception as exc:  # noqa: BLE001 — the reason is reported, not raised
        checks["cache"] = f"error: {type(exc).__name__}"

    healthy = all(value == "ok" for value in checks.values())
    return JsonResponse(
        {
            "status": "ok" if healthy else "degraded",
            "checks": checks,
            "commit": settings.GIT_COMMIT,
        },
        status=200 if healthy else 503,
    )


# The palette, read out of the stylesheet that actually paints the site. A
# second copy of these hex values is a second thing to forget: the old hard-coded
# list went on describing a warm-stone canvas for a month after the canvas turned
# white, and the page whose job is documenting the design system was the last
# place anyone looked.
TOKEN_NAMES = [
    ("--color-ground", "زمینه"),
    ("--color-deep", "زمینه‌ی تیره"),
    ("--color-ink", "متن"),
    ("--color-secondary", "متن دوم"),
    ("--color-muted", "متن کم‌رنگ"),
    ("--color-fill-subtle", "سطح کم‌رنگ"),
    ("--color-line", "خط"),
    ("--color-line-strong", "خط پررنگ"),
    ("--color-accent", "تأکید"),
    ("--color-ok", "موفق"),
    ("--color-time", "زمان"),
    ("--color-danger", "خطا"),
]


def design_tokens() -> list[dict[str, str]]:
    source = (Path(settings.BASE_DIR) / "static" / "css" / "input.css").read_text(encoding="utf-8")
    found: dict[str, str] = {}
    for line in source.splitlines():
        name, _, rest = line.strip().partition(":")
        if name.startswith("--color-") and rest.strip().startswith("#"):
            found[name] = rest.split(";")[0].strip()
    return [
        {"name": label, "value": found[token]} for token, label in TOKEN_NAMES if token in found
    ]


def styleguide(request: HttpRequest) -> HttpResponse:
    """The S1 demo page: the design system rendered, so it can be reviewed live."""
    return render(
        request,
        "styleguide.html",
        {
            "sample_price": Decimal("1200000"),
            "sample_was": Decimal("1450000"),
            "zero_price": Decimal("0"),
            "unique_amount": Decimal("890387"),
            "now": timezone.now(),
            "table_rows": [
                {
                    "product": "اشتراک یک‌ماهه‌ی Claude Pro",
                    "duration": 30,
                    "price": Decimal("1200000"),
                    "status": "تحویل‌شده",
                    "kind": "ok",
                    "icon": "check",
                },
                {
                    "product": "گیفت کارت ۱۰ دلاری",
                    "duration": 0,
                    "price": Decimal("890000"),
                    "status": "در حال آماده‌سازی",
                    "kind": "progress",
                    "icon": "progress",
                },
                {
                    "product": "اشتراک سه‌ماهه‌ی ابزار توسعه",
                    "duration": 90,
                    "price": Decimal("3150000"),
                    "status": "۳ ساعت تا مهلت",
                    "kind": "time",
                    "icon": "clock",
                },
            ],
            # Read from the stylesheet, never retyped. This list described the
            # warm-stone palette for a month after the canvas turned white,
            # because nothing compared the two — see test_the_styleguide_
            # swatches_match_the_stylesheet.
            "swatches": design_tokens(),
        },
    )


# Sample context so every email template can be reviewed in a browser without
# sending anything. Values are realistic on purpose: a preview filled with "lorem"
# or "123" hides exactly the problems worth catching — long product names wrapping,
# Persian digits in a Latin-shaped order number, a price that outgrows its column.
EMAIL_PREVIEWS: dict[str, dict[str, object]] = {
    "customer_claim": {
        "reason": "اطلاعات ورود اکانت یا کد تحویل‌داده‌شده درست نیست.",
        "order_number": 14050217,
        "product_name": "اشتراک نمونه Example Pro",
        "at": datetime(2026, 11, 17, 11, 2, tzinfo=UTC),
        "panel_url": "https://premshop.ir/admin/orders/order/17/change/",
    },
    "delivery_code": {
        "code": "539271",
        "order_number": 14050217,
        "order_url": "https://premshop.ir/account/orders/14050217/",
    },
    "account_email": {
        "code": "539271",
        "account_url": "https://premshop.ir/account/",
    },
    "purchase_confirmation": {
        "order_number": 14050217,
        "created_at": datetime(2026, 11, 3, 11, 2, tzinfo=UTC),
        "order_url": "https://premshop.ir/account/orders/14050217/",
        "lines": [
            {
                "facts": {
                    "name": "اشتراک نمونه Example Pro",
                    "plan_title": "یک ماهه",
                    "duration_days": 30,
                    "delivery_note": "تحویل تا ۴۸ ساعت پس از تأیید پرداخت",
                    "usage_notes": "شرایط استفاده‌ی ثبت‌شده با سفارش",
                    "refund_note": "شرایط بازگشت وجه ثبت‌شده با سفارش",
                    "full_description": "توضیح کامل سرویس زمان خرید",
                    "specs": [{"title": "مدت", "value": "۳۰ روز"}],
                    "sections": [{"title": "شرایط سرویس", "body": "متن کامل شرایط سرویس"}],
                },
                "quantity": 2,
                "price": Decimal("200000"),
                "amount": Decimal("400000"),
                "warranty": "تا ۷ روز پس از تحویل",
                "delivery": "فعال‌سازی روی اکانت شخصی",
            }
        ],
        "policies": [
            {"title": "قوانین خرید", "body": "متن قوانین ثبت‌شده با سفارش"},
            {"title": "بازگشت وجه", "body": "متن شرایط بازگشت وجه"},
            {"title": "تماس", "body": "راه‌های تماس ثبت‌شده با سفارش"},
        ],
        "subtotal": Decimal("400000"),
        "discount_amount": Decimal("0"),
        "total_amount": Decimal("400000"),
    },
    "payment_confirmed": {
        "order_number": 14050217,
        "order_url": "https://premshop.ir/account/orders/14050217/",
        "amount": Decimal("1450000"),
        "pill_state": "queued",
    },
    "payment_undone": {
        "order_number": 14050217,
        "order_url": "https://premshop.ir/account/orders/14050217/",
        "due_at": datetime(2026, 11, 11, 11, 2, tzinfo=UTC),
        "pill_state": "unpaid",
    },
    "refund_returned": {
        "order_number": 14050217,
        "order_url": "https://premshop.ir/account/orders/14050217/",
        "products": ["اشتراک نمونه Example Pro", "ChatGPT Plus"],
        "amount": Decimal("2840000"),
        "pill_state": "refund_owed",
    },
    # Each notice with the state it reports, named as apps/orders/status.py names it.
    **{
        name: {
            "order_number": 14050217,
            "order_url": "https://premshop.ir/account/orders/14050217/",
            "product_name": "اشتراک نمونه Example Pro",
            "plan_title": "یک ماهه",
            "amount": Decimal("1450000"),
            "due_at": datetime(2026, 11, 11, 11, 2, tzinfo=UTC),
            "pill_state": state,
            **({"kept_until": date(2026, 12, 11)} if name == "delivery_completed" else {}),
        }
        for name, state in (
            ("input_requested", "awaiting_input"),
            ("input_reminder", "awaiting_input"),
            ("input_final_warning", "awaiting_input"),
            ("delivery_completed", "delivered"),
            ("replacement_rejected", "delivered"),
            ("supply_delayed", "queued"),
            ("item_cancelled", "refund_owed"),
            ("item_refunded", "refunded"),
        )
    },
    "renewal_reminder": {
        "order_number": 14050217,
        "order_url": "https://premshop.ir/account/orders/14050217/#renew-31",
        "product_name": "YouTube Premium",
        "plan_title": "یک ماهه",
        "ends_on": date(2026, 12, 8),
        "ends_today": False,
        "time_left": "یک هفته",
        "pill_state": "delivered",
    },
    "telegram_changed": {
        "state": "linked",
        "telegram": "@premshop_customer",
        "changed_at": datetime(2026, 9, 18, 11, 2, tzinfo=UTC),
        "account_url": "https://premshop.ir/account/",
    },
    "sms_budget": {
        "sent": 100,
        "ceiling": 300,
        # 11:02 UTC is 14:32 in Tehran — the template must render local time.
        "at": datetime(2026, 11, 12, 11, 2, tzinfo=UTC),
    },
    "panel_signin": {
        "account_label": "09120000000",
        "ip": "198.51.100.14",
        "outcome": "wrong_code",
        "used_backup_code": False,
        "happened_at": datetime(2026, 12, 25, 11, 2, tzinfo=UTC),
    },
    "many_openings": {
        "account_label": "09120000000",
        "orders": 10,
        "since": datetime(2026, 12, 25, 11, 2, tzinfo=UTC),
        "addresses": ["198.51.100.14", "2001:db8:85a3:1234:5678:8a2e:370:7334"],
    },
}


@never_cache
def email_preview(request: HttpRequest, name: str = "") -> HttpResponse:
    """Render an email template in the browser. Development only.

    Email is the one surface that cannot be checked by reloading a page, so this
    closes the loop: change a template, refresh, look. Add ?part=text to read the
    plain-text half, which is what spam filters and screen readers see.

    Gated on DEBUG rather than on staff status: it needs no database, and a
    preview route that exists in production is one more thing to get wrong.
    """
    if not settings.DEBUG:
        raise Http404("Email previews are development-only.")

    if name not in EMAIL_PREVIEWS:
        items = "".join(
            f'<li><a href="/dev/emails/{key}/">{key}</a> '
            f'· <a href="/dev/emails/{key}/?part=text">text</a></li>'
            for key in EMAIL_PREVIEWS
        )
        return HttpResponse(f"<ul>{items}</ul>")

    subject, text, html = render_email(name, EMAIL_PREVIEWS[name])
    if request.GET.get("part") == "text":
        return HttpResponse(
            f"Subject: {subject}\n\n{text}", content_type="text/plain; charset=utf-8"
        )
    return HttpResponse(html)
