"""Many customers' details opened in a row: the word that goes to the operator (ADR-0007)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from html import escape

from django.core.cache import cache
from django.db.models import Count, Max, Min
from django.utils import timezone

from apps.accounts.models import User
from apps.core import telegram_emoji as emoji
from apps.core.formatting import format_jalali, to_persian_digits
from apps.core.operator_alert import code_html, event_card, panel_button, tell_operator
from apps.core.panel_links import panel_url
from apps.orders.models import CredentialAccessLog

# A delivered account is opened now and then, to settle a question. What the customer wrote is
# opened in the course of the work itself, once for nearly every order, so it may reach more.
_LIMITS = (
    ("", [CredentialAccessLog.Target.DELIVERY], 10),
    (
        "-words",
        [CredentialAccessLog.Target.CUSTOMER_INPUT, CredentialAccessLog.Target.CLAIM_DETAIL],
        40,
    ),
)
WITHIN = timedelta(hours=1)
# The panel's page has them all; a message has room for the latest few.
ADDRESSES_NAMED = 5


def tell_of_many_openings() -> None:
    """One message for each account that opened the details of many orders within an hour, and
    no second one about the same account and kind for an hour."""
    for kind, targets, limit in _LIMITS:
        _tell(kind, targets, limit)


def _tell(kind: str, targets: Sequence[str], limit: int) -> None:
    now = timezone.now()
    # It runs once a minute: ten openings that took the whole hour are a little older by then.
    since = now - WITHIN - timedelta(minutes=1)
    recent = CredentialAccessLog.objects.filter(
        source=CredentialAccessLog.Source.PANEL, created_at__gte=since, target__in=targets
    ).order_by()
    orders_opened = Count("order_item__order_id", distinct=True)
    busy = recent.values("user_id").annotate(orders=orders_opened).filter(orders__gte=limit)
    for user_id in busy.values_list("user_id", flat=True):
        said, told = (f"many-openings{kind}-{word}:{user_id}" for word in ("said", "told"))
        # What an earlier message counted is not counted into the next one.
        opened = recent.filter(user_id=user_id, created_at__gt=cache.get(told, since))
        row = opened.aggregate(orders=orders_opened, first=Min("created_at"))
        hour = int(WITHIN.total_seconds())
        if row["orders"] < limit or not cache.add(said, True, timeout=hour):
            continue
        account = User.objects.get(pk=user_id).get_username()
        # A taken session is often on another address than its owner's, so each one is named.
        addresses = [
            address
            for address, _ in opened.filter(ip__isnull=False)
            .values_list("ip")
            .annotate(last=Max("created_at"))
            .order_by("-last")[:ADDRESSES_NAMED]
        ]
        first = timezone.localtime(row["first"])
        orders = to_persian_digits(row["orders"])
        from_where = "، ".join(code_html(address) for address in addresses)
        since_text = f"{format_jalali(first)}، ساعت {to_persian_digits(first.strftime('%H:%M'))}"
        rows = [
            ("حساب", escape(to_persian_digits(account))),
            ("تعداد", escape(f"{orders} سفارش از {since_text}")),
        ]
        if from_where:
            rows.append(("نشانی شبکه", from_where))
        message = event_card(
            emoji.ALERT,
            f"اطلاعات محرمانه‌ی {orders} سفارش پشت سر هم باز شد",
            rows,
            footer=(
                "اگر این کار خودتان یا همکارتان نیست، همین حالا از روی سرور رمز عبور و کلید "
                "احراز هویت این حساب را عوض کنید. با عوض شدن کلید، این حساب از همه‌ی دستگاه‌ها "
                "خارج می‌شود."
            ),
            raw_values=True,
        )
        buttons = panel_button(
            f"{emoji.SHIELD} تاریخچه‌ی دیدن اطلاعات محرمانه",
            panel_url("admin:orders_credentialaccesslog_changelist"),
            style="danger",
        )
        said_it = tell_operator(
            f"many openings alert (user={user_id}, orders={row['orders']})",
            message,
            "many_openings",
            {
                "account_label": account,
                "orders": row["orders"],
                "since": row["first"],
                "addresses": addresses,
            },
            buttons=buttons,
        )
        if said_it:
            cache.set(told, now, timeout=2 * hour)
        else:
            cache.delete(said)
