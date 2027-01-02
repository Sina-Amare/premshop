"""Session-bound permission to read an owned order's delivery, by a code sent to the order's
email or by SMS to the number it was placed with (ADR-0031, amended 2026-11-27)."""

import logging
import time
from datetime import UTC, datetime
from typing import Any, cast

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.utils.html import format_html

from apps.accounts import otp
from apps.accounts import services as account_services
from apps.accounts.models import User
from apps.core import ratelimit, sms, telegram
from apps.core import telegram_emoji as emoji
from apps.core.email import send_templated_email
from apps.core.formatting import to_persian_digits
from apps.orders.models import Order, OrderEmailRecovery, OrderItem

logger = logging.getLogger(__name__)
TTL = 600
UNSENT = "ارسال کد ناموفق بود. چند دقیقه دیگر دوباره امتحان کنید."
SMS_UNSENT = "ارسال پیامک ناموفق بود. چند دقیقه دیگر دوباره امتحان کنید."
NO_EMAIL = "برای این سفارش ایمیلی ثبت نشده است."
NO_PHONE = "برای این سفارش نمی‌توانیم کد پیامک کنیم."
CHANGED = "ایمیل یا شماره‌ی این سفارش همین حالا تغییر کرد. کد جدیدی بگیرید."
LIMITED = "درخواست کد موقتاً محدود شده است. کمی بعد دوباره امتحان کنید."
LAPSED = "مهلت دیدن اطلاعات تحویل تمام شد. برای دیدن دوباره، کد جدیدی بگیرید."
# True in every browser: where this one waits for that code, its box stands under the sentence.
DELIVERY_LIMITED = "همین الان برای این سفارش کد گرفتید. یک دقیقه دیگر می‌توانید کد جدید بگیرید."
USED_UP = "کد بعد از ۵ بار اشتباه باطل شد. کد جدید بگیرید."
USED_UP_WAIT = "کد قبلی بعد از ۵ بار اشتباه باطل شد. تا یک دقیقه صبر کنید و کد جدید بگیرید."
# Each delivery-code limit in its own words: the rule and its window, which is also when
# to try again. Several can be spent at once, so the longer wait is named first and, of
# two equal waits, this order's own.
DELIVERY_LIMITS = {
    "order:3600": "برای این سفارش در یک ساعت فقط ۵ بار می‌توانید کد بگیرید.",
    "account:3600": "برای همه‌ی سفارش‌هایتان روی هم، در یک ساعت فقط ۵ بار می‌توانید کد بگیرید.",
    "order:60": DELIVERY_LIMITED,
    "account:60": "در هر دقیقه فقط یک کد می‌توانید بگیرید، حتی برای سفارش‌های مختلف.",
    # A network holds many customers, so it never blames this one.
    "ip": "از این شبکه تا یک ساعت دیگر نمی‌توانید کد بگیرید.",
}
RECOVERY_UNAVAILABLE = (
    "برای بازیابی باید از همان حساب تلگرامی استفاده کنید که پیش از خرید به حساب کاربری وصل بود."
)


def locked_order(order_id: int, actor: User, *, operator: bool = False) -> tuple[Order, User]:
    account = User.objects.filter(pk=actor.pk, is_active=True).first()
    if account is None or (
        operator and not (account.is_staff and account.has_perm("orders.change_order"))
    ):
        raise PermissionDenied
    orders = Order.objects.filter(pk=order_id)
    if not operator:
        orders = orders.filter(user_id=actor.pk)
    owner_id = orders.values_list("user_id", flat=True).first()
    if owner_id is None:
        raise PermissionDenied
    owner = User.objects.select_for_update(no_key=True).get(pk=owner_id)
    return orders.select_for_update().get(), owner


def email_for(order: Order) -> tuple[str, int]:
    recovery = OrderEmailRecovery.objects.filter(order=order).order_by("-pk").first()
    return (recovery.email, recovery.pk) if recovery else (order.placement_email, 0)


def phone_for(order: Order) -> str:
    """The number the order was placed with, while it is still the account's (ADR-0031).

    A number support changes later never receives a code for an earlier order, as the
    email has its own guarded recovery."""
    current = User.objects.filter(pk=order.user_id).values_list("phone", flat=True).first()
    return current if current and current == order.placement_phone else ""


def _instead(email: str) -> str:
    """Where a buyer turns when no SMS can go: the order email, or support without one."""
    return "کد را به ایمیل سفارش بگیرید." if email else "به پشتیبانی پیام بدهید."


class _ShopSmsBudgetFull(ValidationError):
    """Raised inside the order lock so the blocked SMS row is recorded after rollback."""


def _sms_budget(phone: str, *, email: str) -> None:
    """Delivery codes spend the sign-in SMS's daily budgets: each one is paid for."""
    then = _instead(email)
    if not ratelimit.remaining(ratelimit.SMS_DAILY_BUDGET, "shop"):
        raise _ShopSmsBudgetFull(f"فعلاً نمی‌توانیم کد را پیامک کنیم. {then}")
    if not ratelimit.remaining(ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, phone):
        daily = to_persian_digits(ratelimit.OTP_REQUESTS_PER_PHONE_DAILY.times)
        raise ValidationError(f"برای این شماره در ۲۴ ساعت فقط {daily} کد پیامک می‌کنیم. {then}")


# The order's email, its recovery and its phone, for a page that has looked them up already.
Contact = tuple[str, int, str]


def _subject(order: Order, session_key: str, contact: Contact | None = None) -> str:
    email, generation, phone = contact or (*email_for(order), phone_for(order))
    if not session_key or not (email or phone):
        raise ValidationError("برای دیدن اطلاعات تحویل، به پشتیبانی پیام بدهید.")
    # A new order email or a new account number ends every proof made before it.
    binding = salted_hmac(
        "order-delivery", f"{order.user_id}:{session_key}:{email}:{generation}:{phone}"
    ).hexdigest()
    return f"order-delivery:{order.pk}:{binding}"


def _budget(
    order: Order,
    actor: User,
    prefix: str,
    ip: str | None = None,
    said: dict[str, str] | None = None,
) -> None:
    """Spend each window in turn; a refusal is worded for the spent window `said` names
    first, or LIMITED."""
    windows = [
        (f"{scope}:{seconds}", ratelimit.Limit(f"{prefix}:{scope}:{seconds}", times, seconds), key)
        for scope, key in (("account", str(actor.pk)), ("order", str(order.pk)))
        for times, seconds in ((1, 60), (5, 3600))
    ]
    for _, limit, key in windows:
        if not ratelimit.hit(limit, key):
            spent = {
                name for name, each, subject in windows if not ratelimit.remaining(each, subject)
            }
            raise ValidationError(
                next((line for name, line in (said or {}).items() if name in spent), LIMITED)
            )
    if ip is not None and not ratelimit.hit(ratelimit.Limit(f"{prefix}:ip", 10, 3600), ip):
        raise ValidationError((said or {}).get("ip", LIMITED))


def request_code(
    *, order_id: int, actor: User, session_key: str, ip: str, channel: str = "email"
) -> bool:
    """Send a code to the order's email or, with channel "sms", to the account's number.
    False when SMS.ir gave no clear answer, so the message may take a while."""
    if channel not in ("email", "sms"):
        raise ValidationError(UNSENT)
    blocked_phone = ""
    try:
        with transaction.atomic():
            order, _ = locked_order(order_id, actor)
            subject = _subject(order, session_key)
            email, _ = email_for(order)
            to = email if channel == "email" else phone_for(order)
            if not to:
                raise ValidationError(
                    NO_EMAIL if channel == "email" else f"{NO_PHONE} {_instead(email)}"
                )
            if channel == "sms":
                blocked_phone = to
                _sms_budget(to, email=email)
            said = DELIVERY_LIMITS
            if otp.used_up(subject):
                said = said | {"order:60": USED_UP_WAIT}
            _budget(order, actor, "delivery-code", ip, said)
            # The page offers the code beside a delivery; a posted form can ask for any order.
            if not order.items.filter(
                status__in=(OrderItem.Status.DELIVERED, OrderItem.Status.REPLACEMENT_REQUESTED)
            ).exists():
                raise ValidationError("برای این سفارش هنوز چیزی تحویل نشده است.")
    except _ShopSmsBudgetFull:
        from apps.core import sms_log

        sms_log.record_blocked(blocked_phone, kind="delivery_code")
        raise
    code, answered = otp._new_code(), True
    if channel == "sms":
        try:
            sms.send_code(to, code, kind="delivery_code")
        except sms.SmsNotSent as error:
            # SMS.ir's statuses only: its replies can repeat the number and the code.
            logger.error(
                "delivery code SMS %s: HTTP %s, SMS.ir status %s",
                "uncertain" if error.uncertain else "not sent",
                error.status or "none",
                "none" if error.provider_status is None else error.provider_status,
            )
            if not error.uncertain:
                raise ValidationError(SMS_UNSENT) from None
            answered = False
        account_services.record_sms_sent(to, answered=answered)
    else:
        try:
            sent = send_templated_email(
                "delivery_code",
                to=[to],
                context={
                    "code": code,
                    "order_number": order.order_number,
                    "order_url": settings.SITE_URL.rstrip("/")
                    + reverse("order-detail", args=[order.order_number]),
                },
            )
        except Exception:  # noqa: BLE001 — transport errors can include a recipient or message
            raise ValidationError(UNSENT) from None
        if not sent:
            raise ValidationError(UNSENT)
    with transaction.atomic():
        order, _ = locked_order(order_id, actor)
        if subject != _subject(order, session_key):
            # The code went out but is not stored, so it would not work: ask for a new one.
            raise ValidationError(CHANGED)
        otp._store(subject, code)
        cache.set(f"{subject}:sent", (channel, int(time.time())), timeout=otp.CODE_TTL_SECONDS)
    return answered


def sent(
    *, order: Order, session_key: str, contact: Contact | None = None
) -> dict[str, Any] | None:
    """The code this session is waiting for: where it went, and the seconds until another one."""
    try:
        subject = _subject(order, session_key, contact)
        found = cache.get(f"{subject}:sent")
    except ValidationError:
        return None
    if found is None:
        return None
    channel, at = found
    return {
        "channel": channel,
        "wait": max(0, at + 60 - int(time.time())),
        "used_up": USED_UP if otp.used_up(subject) else "",
    }


def confirm_code(*, order_id: int, actor: User, session_key: str, code: str) -> bool:
    with transaction.atomic():
        order, _ = locked_order(order_id, actor)
        subject = _subject(order, session_key)
        if otp.consume(subject, code) is None:
            if otp.used_up(subject):
                raise ValidationError(USED_UP)
            return False
        cache.set(f"{subject}:proof", int(time.time()) + TTL, timeout=TTL)
        cache.delete(f"{subject}:sent")
        return is_confirmed(order=order, session_key=session_key)


def confirmed_until(
    *, order: Order, session_key: str, contact: Contact | None = None
) -> datetime | None:
    """When this session's access ends. Reading it never moves it."""
    try:
        ends = int(cache.get(f"{_subject(order, session_key, contact)}:proof", 0))
    except ValidationError:
        return None
    return datetime.fromtimestamp(ends, UTC) if 0 < ends - time.time() <= TTL else None


def is_confirmed(*, order: Order, session_key: str) -> bool:
    return confirmed_until(order=order, session_key=session_key) is not None


def _recovery_subject(order: Order, owner: User, actor: User, email: str) -> str:
    if (
        not owner.telegram_id
        or not owner.telegram_linked_at
        or owner.telegram_linked_at >= order.created_at
    ):
        raise ValidationError(RECOVERY_UNAVAILABLE)
    otp.normalize_gmail(email, required=True)
    _, generation = email_for(order)
    binding = salted_hmac(
        "order-recovery",
        f"{actor.pk}:{email}:{owner.telegram_id}:{owner.telegram_linked_at.isoformat()}:{generation}",
    ).hexdigest()
    return f"order-recovery:{order.pk}:{binding}"


def start_recovery(*, order_id: int, actor: User, email: str) -> None:
    email = otp.normalize_email(email)
    with transaction.atomic():
        order, owner = locked_order(order_id, actor, operator=True)
        subject = _recovery_subject(order, owner, actor, email)
        chat_id = cast(int, owner.telegram_id)
        _budget(order, actor, "delivery-recovery")
    code = otp._new_code()
    text = format_html(
        "<h2>{} کد تغییر ایمیل سفارش {}</h2>"
        "<table bordered compact>"
        "<tr><th>{} کد تأیید</th><td><code>{}</code></td></tr>"
        "<tr><th>{} ایمیل جدید</th><td><code>{}</code></td></tr>"
        "<tr><th>{} اعتبار کد</th><td>تا ۱۰ دقیقه</td></tr>"
        "</table>"
        "<aside>"
        "<p>اگر خودتان از پشتیبانی خواسته‌اید ایمیل این سفارش عوض شود و ایمیل بالا درست است،"
        " این کد را برای پشتیبانی بفرستید؛ وگرنه آن را به کسی ندهید.</p>"
        "<p>کد تغییر ایمیل تا ۱۰ دقیقه اعتبار دارد. کد ورود به سایت را برای پشتیبانی نفرستید.</p>"
        "</aside>",
        emoji.SHIELD,
        to_persian_digits(order.order_number),
        emoji.KEY,
        code,
        emoji.ACCOUNT,
        email,
        emoji.DEADLINE,
    )
    try:
        telegram.send_message(
            chat_id,
            str(text),
            buttons=[[{"text": f"{emoji.COPY} کپی کد", "copy_text": {"text": code}}]],
            rich=True,
        )
    except Exception:  # noqa: BLE001 — never echo transport payloads in command errors
        raise ValidationError(
            "ارسال کد تغییر ایمیل در تلگرام ناموفق بود. چند دقیقه دیگر دوباره امتحان کنید."
        ) from None
    with transaction.atomic():
        order, owner = locked_order(order_id, actor, operator=True)
        if subject != _recovery_subject(order, owner, actor, email):
            raise ValidationError(RECOVERY_UNAVAILABLE)
        otp._store(subject, code)


def finish_recovery(*, order_id: int, actor: User, email: str, code: str) -> bool:
    email = otp.normalize_email(email)
    with transaction.atomic():
        order, owner = locked_order(order_id, actor, operator=True)
        subject = _recovery_subject(order, owner, actor, email)
        if otp.consume(subject, code) is None:
            return False
        OrderEmailRecovery.objects.create(
            order=order,
            email=email,
            operator=actor,
            telegram_id=cast(int, owner.telegram_id),
            telegram_linked_at=cast(datetime, owner.telegram_linked_at),
        )
    return True
