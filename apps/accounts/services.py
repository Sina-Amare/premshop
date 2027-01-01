"""Authentication orchestration.

Views in this project are thin controllers: they parse a form, call exactly one
service, and render. Everything that decides *what may happen* lives here, so the
rules are in one place and testable without an HTTP request. That is the service
layer pattern, and the reason for it is that auth rules leak otherwise — one
forgotten rate-limit call in one view is the whole defence gone.

One way in per account (ADR-0031): a customer signs in with a mobile number and a
code sent by SMS or a linked Telegram and has no password. Staff sign in only
with the panel's password, because a staff session opens the panel.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from html import escape
from ipaddress import ip_address

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY
from django.contrib.auth import login as django_login
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.html import format_html

from apps.accounts import otp, telegram_codes, totp
from apps.accounts.backends import CODE_SIGN_IN, PANEL_SIGN_IN
from apps.accounts.models import PanelSignInEvent, StaffTotp, User
from apps.accounts.validators import normalize_mobile_phone
from apps.core import ratelimit, sms, support
from apps.core import telegram_emoji as emoji
from apps.core.email import send_templated_email
from apps.core.formatting import format_jalali, to_persian_digits
from apps.core.operator_alert import code_html, event_card, tell_operator
from apps.core.sessions import login_session

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CodeRequest:
    expires_at: int
    channel: str
    late: bool = False


# Unknown and inactive accounts must cost the same hash work as a live account.
_DUMMY_HASH = make_password(secrets.token_urlsafe(16))


class RateLimited(Exception):
    """Raised when a budget in ratelimit.py is spent. Carries Persian copy: the
    message a customer sees is part of the behaviour, not a view's decoration."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


_CODE_NOT_SENT = (
    "کد ورود فرستاده نشد. چند دقیقه دیگر دوباره امتحان کنید یا در تلگرام به پشتیبانی پیام بدهید: {}"
)
_CODES_PAUSED = "فعلاً نمی‌توانیم کد ورود پیامک کنیم. در تلگرام به پشتیبانی پیام بدهید: {}"


class CodeNotSent(Exception):
    """SMS.ir refused or could not be reached, or the shop's day of SMS is spent.
    Answered on the page. No message went out, so only the two-minute wait is spent."""

    def __init__(self, sentence: str = _CODE_NOT_SENT) -> None:
        handle, url = support.details()["telegram"], support.details()["telegram_url"]
        # The Latin handle must be isolated left-to-right, or its @ is drawn at
        # the wrong end. A page gets <bdi>, inside a link to support; a script
        # sets `text` as text, so it carries the two Unicode marks <bdi> stands for.
        link = format_html(
            '<a href="{}" rel="noopener noreferrer"><bdi class="latin">{}</bdi></a>', url, handle
        )
        self.message = format_html(sentence, link)
        self.text = sentence.format(f"\u2066{handle}\u2069")
        super().__init__(self.message)


# One message per budget, each with its wait. A budget per IP never blames the
# visitor: a mobile carrier puts many customers behind one address.
CODE_COOLDOWN = "برای این شماره هر دو دقیقه فقط یک بار می‌توانید کد بگیرید. تا دو دقیقه صبر کنید و دوباره امتحان کنید."
TOO_MANY_CODES = "برای این شماره در یک ساعت فقط ۵ بار می‌توانید کد بگیرید. تا یک ساعت صبر کنید و دوباره امتحان کنید."
TOO_MANY_CODES_FROM_NETWORK = (
    "از این شبکه بارها کد ورود خواسته شده است. یک ساعت دیگر دوباره امتحان کنید."
)
TOO_MANY_CODES_DAILY = (
    "برای این شماره در ۲۴ ساعت فقط ۱۰ بار کد ورود پیامک می‌کنیم. اگر حساب تلگرامتان را به حساب"
    " کاربری وصل کرده‌اید، کد را از تلگرام بگیرید، وگرنه ۲۴ ساعت دیگر دوباره امتحان کنید."
)
TOO_MANY_CODES_FROM_NETWORK_DAILY = (
    "سقف روزانه‌ی پیامک ورود برای این شبکه پر شده است. اگر حساب تلگرامتان را به حساب کاربری وصل"
    " کرده‌اید، کد را از تلگرام بگیرید، وگرنه ۲۴ ساعت دیگر دوباره امتحان کنید."
)
TOO_MANY_ATTEMPTS = "با این شماره در ۱۵ دقیقه فقط ۱۰ بار می‌توانید برای ورود تلاش کنید. تا ۱۵ دقیقه صبر کنید و دوباره امتحان کنید."
TOO_MANY_FROM_NETWORK = "از این شبکه بارها برای ورود تلاش شده است. یک ساعت دیگر دوباره امتحان کنید."
TOO_MANY_PANEL_CODES = "تلاش‌های امروز برای کد احراز هویت این حساب تمام شده است. ۲۴ ساعت صبر کنید و دوباره امتحان کنید."


# When this session last signed in. Linking a Telegram, which then receives sign-in codes,
# asks for a sign-in this recent, so a session left open cannot add someone else's.
SIGNED_IN_AT_KEY = "accounts.signed_in_at"
FRESH_SIGN_IN_SECONDS = 10 * 60
# A sign-in ends this long after it, however active the session is.
PANEL_SESSION_LIFETIME = timedelta(days=7)
CUSTOMER_SESSION_LIFETIME = timedelta(days=30)


def stamp_sign_in(sender: object, request: HttpRequest | None, **kwargs: object) -> None:
    """Connected to user_logged_in (AccountsConfig.ready), so every way in stamps it."""
    if request is not None and hasattr(request, "session"):
        request.session[SIGNED_IN_AT_KEY] = int(time.time())
        panel = request.session.get(BACKEND_SESSION_KEY) == PANEL_SIGN_IN
        # Passing a timedelta stores a fixed ISO deadline, so session saves never extend it. It
        # also takes the place of the time a guest cart gave the session (cart.services._touch).
        request.session.set_expiry(PANEL_SESSION_LIFETIME if panel else CUSTOMER_SESSION_LIFETIME)


def signed_in_lately(request: HttpRequest) -> bool:
    return 0 <= time.time() - request.session.get(SIGNED_IN_AT_KEY, 0) < FRESH_SIGN_IN_SECONDS


# A code works, and counts its wrong tries, only in the browser that asked for it. The sign-in
# page and the checkout share the session, so a code asked for on one works on the other.
CODE_BROWSER_KEY = "accounts.code_browser"


def code_subject(request: HttpRequest, phone: str) -> str:
    """What a sign-in code is kept under: the number, and this browser's own mark."""
    return f"{phone}:{request.session.setdefault(CODE_BROWSER_KEY, secrets.token_hex(16))}"


# The address a code was sent to, the one the account had then, and when the code ends.
PENDING_EMAIL_KEY = "accounts.pending_email"
EMAIL_CODE_WRONG = "کد اشتباه است یا اعتبارش تمام شده است."


def _email_code_subject(request: HttpRequest, user: User, email: str) -> str:
    """What the code is kept under: a code sent to one address never confirms another."""
    browser = request.session.setdefault(CODE_BROWSER_KEY, secrets.token_hex(16))
    return (
        f"account-email:{salted_hmac('account-email', f'{user.pk}:{browser}:{email}').hexdigest()}"
    )


def pending_email(request: HttpRequest) -> str:
    """The address that waits for its code in this browser."""
    pending = request.session.get(PENDING_EMAIL_KEY) or {}
    return str(pending["email"]) if pending.get("expires_at", 0) > time.time() else ""


def _gmail_inbox(email: str) -> str:
    """One name for every spelling of one inbox. A Gmail name is letters and digits alone: dots,
    quotes and what follows a + change nothing."""
    return re.sub(r"[^a-z0-9]", "", re.split(r"[+@]", email)[0])


def send_email_code(request: HttpRequest, user: User, email: str) -> None:
    """Send `email` the code that makes it the account's address (ADR-0031). The caller has
    checked that the session may change it."""
    shop_spent = "فعلاً نمی‌توانیم کد بفرستیم. فردا دوباره امتحان کنید."
    budgets = (
        (
            ratelimit.EMAIL_CODES_PER_ACCOUNT,
            str(user.pk),
            "در ۲۴ ساعت فقط ۵ بار می‌توانید برای ایمیل حسابتان کد بگیرید.",
        ),
        (
            ratelimit.EMAIL_CODES_PER_ADDRESS,
            _gmail_inbox(email),
            "برای این ایمیل تا ۲۴ ساعت دیگر نمی‌توانید کد بگیرید.",
        ),
        (
            ratelimit.EMAIL_CODES_PER_IP,
            ratelimit.client_ip(request),
            "از این شبکه تا یک ساعت دیگر نمی‌توانید کد بگیرید.",
        ),
        (ratelimit.EMAIL_CODES_DAILY_BUDGET, "shop", shop_spent),
        (ratelimit.EMAIL_CODES_MONTHLY_BUDGET, "shop", shop_spent),
    )
    for limit, subject, refusal in budgets:
        if not ratelimit.remaining(limit, subject):
            raise ValidationError(refusal)
    if not ratelimit.hit(ratelimit.EMAIL_CODE_COOLDOWN, str(user.pk)):
        raise ValidationError("در هر دقیقه فقط یک کد می‌توانید بگیرید. کمی بعد دوباره امتحان کنید.")
    for limit, subject, refusal in budgets:
        if not ratelimit.hit(limit, subject):  # others asked in the same moment
            raise ValidationError(refusal)
    code = otp._new_code()
    try:
        sent = send_templated_email(
            "account_email",
            to=[email],
            context={
                "code": code,
                "account_url": settings.SITE_URL.rstrip("/") + reverse("account"),
            },
        )
        uncertain = False
    except Exception as error:  # noqa: BLE001 — transport errors can include a recipient or message
        sent, uncertain = 0, getattr(error, "uncertain", False)
    if not sent:
        # Nothing left the shop, so only the minute stays spent.
        if not uncertain:
            for limit, subject, _ in budgets:
                ratelimit.give_back(limit, subject)
        raise ValidationError("ارسال کد ناموفق بود. چند دقیقه دیگر دوباره امتحان کنید.")
    issued = otp._store(_email_code_subject(request, user, email), code)
    request.session[PENDING_EMAIL_KEY] = {
        "email": email,
        "instead_of": user.email,
        "expires_at": issued.expires_at,
    }


def confirm_email(request: HttpRequest, user: User, code: str) -> None:
    """Make the waiting address the account's, by the code that reached it."""
    email = pending_email(request)
    if not email:
        raise ValidationError(EMAIL_CODE_WRONG)
    subject = _email_code_subject(request, user, email)
    if otp.consume(subject, code) is None:
        raise ValidationError(
            "کد بعد از ۵ بار اشتباه باطل شد. کد جدید بگیرید."
            if otp.used_up(subject)
            else EMAIL_CODE_WRONG
        )
    pending = request.session.pop(PENDING_EMAIL_KEY)
    # Only in place of the address it was asked against: another browser may have changed it since,
    # and this session need not be a fresh one any more. Checkout may have saved this very address.
    replaces = [pending["instead_of"], email]
    if not User.objects.filter(pk=user.pk, email__in=replaces).update(
        email=email, email_confirmed=True
    ):
        raise ValidationError("ایمیل حسابتان همین حالا عوض شد. برای تغییر دوباره، کد جدید بگیرید.")


def _valid_ip(raw: str) -> str | None:
    try:
        return str(ip_address(raw))
    except ValueError:
        return None


def _record_panel_event(
    user: User, ip: str | None, outcome: str, *, used_backup_code: bool = False
) -> PanelSignInEvent:
    return PanelSignInEvent.objects.create(
        user=user,
        ip=ip,
        outcome=outcome,
        used_backup_code=used_backup_code,
    )


def _queue_panel_alert(
    event_id: int,
    account_label: str,
    ip: str,
    outcome: str,
    used_backup_code: bool,
    happened_at: datetime,
) -> None:
    from apps.accounts.tasks import send_panel_sign_in_alert

    try:
        send_panel_sign_in_alert(
            event_id=event_id,
            account_label=account_label,
            ip=ip,
            outcome=outcome,
            used_backup_code=used_backup_code,
            happened_at=happened_at,
        )
    except Exception as error:  # noqa: BLE001 - alert queue failure must not undo sign-in
        logger.error("panel sign-in alert not queued: %s", type(error).__name__)


def deliver_panel_sign_in_alert(
    *,
    event_id: int,
    account_label: str,
    ip: str,
    outcome: str,
    used_backup_code: bool,
    happened_at: datetime,
) -> None:
    """Send operator alerts outside the panel for panel sign-ins and wrong-code attempts."""
    local_at = timezone.localtime(happened_at)
    when = f"{format_jalali(local_at)}، ساعت {to_persian_digits(local_at.strftime('%H:%M'))}"
    shown_account = escape(to_persian_digits(account_label))
    rows: list[tuple[str, str]] = [
        ("حساب", shown_account),
        ("زمان", escape(when)),
    ]
    if ip:
        rows.append(("نشانی شبکه", code_html(ip)))

    if outcome == PanelSignInEvent.Outcome.WRONG_CODE:
        icon, title = emoji.ALERT, "هشدار ورود ناموفق به پنل"
        rows.append(("وضعیت", "رمز عبور درست بود اما کد احراز هویت اشتباه وارد شد"))
        footer = (
            "این یعنی رمز عبور این حساب ممکن است لو رفته باشد. همین حالا رمز عبور آن را عوض کنید."
        )
    elif outcome == PanelSignInEvent.Outcome.NO_KEY:
        icon, title = emoji.ALERT, "هشدار ورود ناموفق به پنل"
        rows.append(("وضعیت", "رمز عبور درست بود اما کلید احراز هویت تنظیم نشده است"))
        footer = (
            "اگر این کار خودتان نبوده، رمز عبور این حساب ممکن است لو رفته باشد. "
            "همین حالا رمز عبور آن را عوض کنید."
        )
    elif outcome == "key_unreadable":
        icon, title = emoji.ALERT, "هشدار ورود ناموفق به پنل"
        rows.append(
            ("وضعیت", "رمز عبور درست بود اما نتوانستیم کلید احراز هویت این حساب را بخوانیم")
        )
        footer = (
            "اگر این کار خودتان نبوده، رمز عبور این حساب ممکن است لو رفته باشد. "
            "رمز عبور را عوض کنید و کلید احراز هویت را از روی سرور دوباره بسازید."
        )
    elif used_backup_code:
        icon, title = emoji.KEY, "ورود به پنل مدیریت با کد پشتیبان"
        rows.append(("روش ورود", "یکی از کدهای پشتیبان"))
        footer = (
            "اگر این ورود کار خودتان یا همکارتان نیست، از روی سرور رمز عبور و کلید احراز هویت "
            "این حساب را عوض کنید."
        )
    else:
        icon, title = emoji.LOCK, "ورود به پنل مدیریت"
        footer = (
            "اگر این ورود کار خودتان یا همکارتان نیست، از روی سرور رمز عبور و کلید احراز هویت "
            "این حساب را عوض کنید."
        )

    tg_body = event_card(icon, title, rows, footer=footer, raw_values=True)

    tell_operator(
        f"panel sign-in alert (event={event_id}, outcome={outcome})",
        tg_body,
        "panel_signin",
        {
            "account_label": account_label,
            "ip": ip,
            "outcome": outcome,
            "used_backup_code": used_backup_code,
            "happened_at": happened_at,
        },
        silent=False,
    )


def _ip_limit_logged_key(raw_ip: str, user_id: int) -> str:
    return f"panel:rl-logged:ip:{raw_ip.lower()}:{user_id}"


def _panel_attempt_refusal(request: HttpRequest, phone: str) -> tuple[str, str, bool] | None:
    """Spend one panel attempt across phone and IP budgets.

    Returns `(message, scope, first_in_window)` when refused, or None when allowed.
    """
    raw_ip = ratelimit.client_ip(request)
    if not ratelimit.remaining(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, phone):
        phone_count = ratelimit.count(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, phone)
        return (
            TOO_MANY_ATTEMPTS,
            "phone",
            phone_count == ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times + 1,
        )
    if not ratelimit.remaining(ratelimit.LOGIN_ATTEMPTS_PER_IP, raw_ip):
        ratelimit.count(ratelimit.LOGIN_ATTEMPTS_PER_IP, raw_ip)
        return TOO_MANY_FROM_NETWORK, "ip", True
    phone_count = ratelimit.count(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, phone)
    if phone_count > ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times:
        return (
            TOO_MANY_ATTEMPTS,
            "phone",
            phone_count == ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times + 1,
        )
    ip_count = ratelimit.count(ratelimit.LOGIN_ATTEMPTS_PER_IP, raw_ip)
    if ip_count > ratelimit.LOGIN_ATTEMPTS_PER_IP.times:
        return TOO_MANY_FROM_NETWORK, "ip", True
    return None


def authenticate_panel(
    request: HttpRequest, phone: str, password: str, otp_code: str
) -> User | None:
    """Verify staff password and single-use TOTP or backup code in one locked flow.

    Rate limits are cleared only after both factors pass. Non-staff inputs never write an audit row,
    and each closed rate-limit window writes at most one `too_many_tries` row.
    """
    raw_ip = ratelimit.client_ip(request)
    ip = _valid_ip(raw_ip)
    if refused := _panel_attempt_refusal(request, phone):
        message, scope, should_log = refused
        if should_log:
            staff = User.objects.filter(phone=phone, is_staff=True).first()
            if staff is not None and (
                scope != "ip"
                or cache.add(
                    _ip_limit_logged_key(raw_ip, staff.pk),
                    1,
                    timeout=ratelimit.LOGIN_ATTEMPTS_PER_IP.seconds,
                )
            ):
                _record_panel_event(staff, ip, PanelSignInEvent.Outcome.TOO_MANY_TRIES)
        raise RateLimited(message)

    daily_limited = False
    signed_in_user: User | None = None
    with transaction.atomic():
        user = User.objects.select_for_update(no_key=True).filter(phone=phone).first()
        if user is not None and user.is_active:
            authenticated = user.check_password(password)
        else:
            check_password(password, _DUMMY_HASH)
            authenticated = False

        if user is None or not user.is_staff:
            return None
        cache.delete(_ip_limit_logged_key(raw_ip, user.pk))
        if not authenticated:
            _record_panel_event(user, ip, PanelSignInEvent.Outcome.WRONG_PASSWORD)
            return None

        code_count = ratelimit.count(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER, str(user.pk))
        if code_count > ratelimit.PANEL_CODE_ATTEMPTS_PER_USER.times:
            if code_count == ratelimit.PANEL_CODE_ATTEMPTS_PER_USER.times + 1:
                _record_panel_event(user, ip, PanelSignInEvent.Outcome.TOO_MANY_TRIES)
            daily_limited = True
        else:
            try:
                record = StaffTotp.objects.select_for_update().filter(user=user).first()
            except ImproperlyConfigured:
                logger.error("panel TOTP secret unreadable for staff user %s", user.pk)
                event = _record_panel_event(user, ip, PanelSignInEvent.Outcome.NO_KEY)
                transaction.on_commit(
                    partial(
                        _queue_panel_alert,
                        event.pk,
                        user.get_username(),
                        ip or "",
                        "key_unreadable",
                        False,
                        event.created_at,
                    )
                )
                return None

            if record is None:
                event = _record_panel_event(user, ip, PanelSignInEvent.Outcome.NO_KEY)
                transaction.on_commit(
                    partial(
                        _queue_panel_alert,
                        event.pk,
                        user.get_username(),
                        ip or "",
                        PanelSignInEvent.Outcome.NO_KEY,
                        False,
                        event.created_at,
                    )
                )
                return None

            try:
                matched, used_backup = totp.consume_code(record, otp_code)
            except ValueError:
                logger.error("panel TOTP secret malformed for staff user %s", user.pk)
                event = _record_panel_event(user, ip, PanelSignInEvent.Outcome.NO_KEY)
                transaction.on_commit(
                    partial(
                        _queue_panel_alert,
                        event.pk,
                        user.get_username(),
                        ip or "",
                        "key_unreadable",
                        False,
                        event.created_at,
                    )
                )
                return None

            if not matched:
                event = _record_panel_event(user, ip, PanelSignInEvent.Outcome.WRONG_CODE)
                transaction.on_commit(
                    partial(
                        _queue_panel_alert,
                        event.pk,
                        user.get_username(),
                        ip or "",
                        event.outcome,
                        False,
                        event.created_at,
                    )
                )
                return None

            event = _record_panel_event(
                user, ip, PanelSignInEvent.Outcome.SIGNED_IN, used_backup_code=used_backup
            )
            transaction.on_commit(
                partial(
                    _queue_panel_alert,
                    event.pk,
                    user.get_username(),
                    ip or "",
                    event.outcome,
                    used_backup,
                    event.created_at,
                )
            )
            signed_in_user = user

    if daily_limited:
        raise RateLimited(TOO_MANY_PANEL_CODES)
    if signed_in_user is not None:
        ratelimit.reset(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, phone)
        ratelimit.reset(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER, str(signed_in_user.pk))
    return signed_in_user


def _code_request_budget(request: HttpRequest, phone: str) -> None:
    """Check every budget before spending any; a longer refusal is named first."""
    ip = ratelimit.client_ip(request)
    short = (
        (ratelimit.OTP_REQUESTS_PER_PHONE_COOLDOWN, phone, CODE_COOLDOWN),
        (ratelimit.OTP_REQUESTS_PER_PHONE, phone, TOO_MANY_CODES),
        (ratelimit.OTP_REQUESTS_PER_IP, ip, TOO_MANY_CODES_FROM_NETWORK),
    )
    tighter = (
        (ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, phone, TOO_MANY_CODES_DAILY),
        (ratelimit.OTP_REQUESTS_PER_IP_DAILY, ip, TOO_MANY_CODES_FROM_NETWORK_DAILY),
        *short,
    )
    if not ratelimit.remaining(ratelimit.SMS_DAILY_BUDGET, "shop"):
        if all(ratelimit.remaining(limit, subject) for limit, subject, _ in tighter):
            from apps.core import sms_log

            sms_log.record_blocked(phone, kind="login_code")
        raise CodeNotSent(_CODES_PAUSED)
    for limit, subject, message in tighter:
        if not ratelimit.remaining(limit, subject):
            raise RateLimited(message)
    for limit, subject, message in short:
        if not ratelimit.hit(limit, subject):
            raise RateLimited(message)


def _send_code(request: HttpRequest, phone: str) -> otp.Issued:
    """Text a code, or raise CodeNotSent. Logged by SMS.ir's statuses, never by the
    number or the code.

    A clear refusal stores nothing, so the live code keeps its own deadline and its own
    count of wrong guesses. A send with no clear answer is stored: its message may still
    arrive. Sent before taking the account lock; only activation needs that lock.
    """
    code, late = otp._new_code(), False
    try:
        sms.send_code(phone, code)
    except sms.SmsNotSent as error:
        logger.error(
            "code SMS %s: HTTP %s, SMS.ir status %s",
            "uncertain" if error.uncertain else "not sent",
            error.status or "none",
            "none" if error.provider_status is None else error.provider_status,
        )
        if not error.uncertain:
            raise CodeNotSent from None
        late = True
    with transaction.atomic():
        User.objects.select_for_update(no_key=True).filter(phone=phone).first()
        subject = code_subject(request, phone)
        issued = otp._store(subject, code)
        cache.delete(telegram_codes.pending_key(subject))
    return replace(issued, late=late)


def record_sms_sent(phone: str, *, answered: bool = True) -> None:
    """A sign-in or delivery code spends the shop's day once SMS.ir accepts it, or gives no
    clear answer: that one may have gone out and been paid for. Only an accepted one spends
    the number's day, so an outage does not shut its owner out until tomorrow."""
    if answered:
        ratelimit.hit(ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, phone)
    # One send of each window is the 100th, so the operator hears once a window,
    # however many sends cross the mark at once.
    if ratelimit.count(ratelimit.SMS_DAILY_BUDGET, "shop") == ratelimit.SMS_ALERT_AT:
        _alert_operator(ratelimit.SMS_ALERT_AT)


def _alert_operator(sent: int) -> None:
    """The operator hears, at the shop's support address, that a day's SMS ran high."""
    try:
        send_templated_email(
            "sms_budget",
            to=[settings.SUPPORT_EMAIL],
            context={
                "sent": sent,
                "ceiling": ratelimit.SMS_DAILY_BUDGET.times,
                "at": timezone.now(),
            },
        )
    except Exception as error:  # noqa: BLE001 — an alert cannot undo a code already sent
        logger.error("SMS budget alert not sent: %s", type(error).__name__)


def request_login_code(request: HttpRequest, phone: str, *, channel: str = "sms") -> CodeRequest:
    """SMS goes to every valid number; its first correct code creates the account.
    Telegram always queues an acknowledgement, with eligibility checked off-request.
    Neither response identifies a customer. Staff cannot sign in with either code.
    """
    phone = normalize_mobile_phone(phone)
    if channel == "telegram":
        return _request_telegram_code(request, phone)
    if channel != "sms":
        raise ValueError("Unknown code channel")
    _code_request_budget(request, phone)

    ip = ratelimit.client_ip(request)
    try:
        issued = _send_code(request, phone)
    except CodeNotSent:
        if ratelimit.hit(ratelimit.OTP_RETURNS_PER_IP, ip):
            ratelimit.give_back(ratelimit.OTP_REQUESTS_PER_PHONE, phone)
            ratelimit.give_back(ratelimit.OTP_REQUESTS_PER_IP, ip)
        raise
    if issued.late and ratelimit.hit(ratelimit.OTP_RETURNS_PER_IP, ip):
        # The number keeps its hour: messages it may have received are counted against it.
        ratelimit.give_back(ratelimit.OTP_REQUESTS_PER_IP, ip)
        record_sms_sent(phone, answered=False)
    else:
        # shortcut: preflight can race; short windows bound concurrent daily overshoot.
        ratelimit.hit(ratelimit.OTP_REQUESTS_PER_IP_DAILY, ip)
        record_sms_sent(phone)
    return CodeRequest(expires_at=issued.expires_at, channel="sms", late=issued.late)


def _request_telegram_code(request: HttpRequest, phone: str) -> CodeRequest:
    from apps.accounts.tasks import send_telegram_code

    budgets = (
        (ratelimit.TELEGRAM_CODE_COOLDOWN, phone, CODE_COOLDOWN),
        (ratelimit.TELEGRAM_CODES_PER_PHONE, phone, TOO_MANY_CODES),
        (
            ratelimit.TELEGRAM_CODES_PER_IP,
            ratelimit.client_ip(request),
            TOO_MANY_CODES_FROM_NETWORK,
        ),
    )
    for limit, subject, message in budgets:
        if not ratelimit.remaining(limit, subject):
            raise RateLimited(message)
    for limit, subject, message in budgets:
        if not ratelimit.hit(limit, subject):
            raise RateLimited(message)
    request_id = secrets.token_urlsafe(16)
    expires_at = int(time.time()) + otp.CODE_TTL_SECONDS
    subject = code_subject(request, phone)
    key = telegram_codes.pending_key(subject)
    with transaction.atomic():
        user = User.objects.select_for_update(no_key=True).filter(phone=phone).first()
        previous = cache.get(key)
        cache.set(key, request_id, timeout=otp.CODE_TTL_SECONDS)
        try:
            generation = telegram_codes.link_generation(user)
            send_telegram_code(phone, request_id, expires_at, generation, subject)
        except Exception as error:  # noqa: BLE001 - queue details can contain credentials
            if previous:
                cache.set(key, previous, timeout=otp.CODE_TTL_SECONDS)
            else:
                cache.delete(key)
            logger.error("Telegram code not queued: %s", type(error).__name__)
            raise CodeNotSent from None
    return CodeRequest(expires_at=expires_at, channel="telegram")


def complete_code_login(request: HttpRequest, phone: str, code: str) -> User | None:
    """Verify a code and sign the customer in. Returns None on a wrong code.

    A right code for a staff account gets the same None: a staff session opens the
    operator panel, which only the panel's password may open, so a stolen or
    recycled SIM is not the panel's key.
    """
    phone = normalize_mobile_phone(phone)
    ip = ratelimit.client_ip(request)
    subject = code_subject(request, phone)

    if not ratelimit.hit(ratelimit.CODE_ATTEMPTS_PER_PHONE, subject):
        raise RateLimited(TOO_MANY_ATTEMPTS)
    if not ratelimit.hit(ratelimit.LOGIN_ATTEMPTS_PER_IP, ip):
        raise RateLimited(TOO_MANY_FROM_NETWORK)

    with login_session(request):
        user = User.objects.select_for_update(no_key=True).filter(phone=phone).first()
        record = otp.consume(subject, code, telegram_link=telegram_codes.link_generation(user))
        if record is None:
            return None
        if user is None:
            user = User.objects.create_user(phone=phone, is_verified=True)
        elif not user.is_active or user.is_staff:
            return None
        django_login(request, user, backend=CODE_SIGN_IN)
        user.mark_verified()
        cache.delete(telegram_codes.pending_key(subject))
        if message := record.get("telegram_message"):
            transaction.on_commit(partial(_queue_code_deletion, *message))

    ratelimit.reset(ratelimit.CODE_ATTEMPTS_PER_PHONE, subject)
    return user


def _queue_code_deletion(chat_id: int, message_id: int) -> None:
    from apps.accounts.tasks import delete_login_message

    try:
        delete_login_message(chat_id, message_id)
    except Exception as error:  # noqa: BLE001 - cleanup cannot undo sign-in
        logger.error("Telegram code deletion not queued: %s", type(error).__name__)
