"""Account forms and sign-in responses."""

from __future__ import annotations

import time
from typing import cast

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout as django_logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.accounts import otp, services, telegram
from apps.accounts.forms import ChannelForm, CodeForm, PhoneForm, ProfileForm
from apps.accounts.models import User
from apps.catalog.models import Product
from apps.core import ratelimit
from apps.core.formatting import to_persian_digits
from apps.orders.selectors import current_order, customer_summary

# The number a code was sent to, carried between the two steps of the code flow.
# In the session rather than a hidden field so it cannot be swapped for someone
# else's number between requests.
PENDING_PHONE_KEY = "accounts.pending_phone"
PENDING_EXPIRES_KEY = "accounts.pending_expires_at"
PENDING_NEXT_KEY = "accounts.pending_next"
PENDING_CHANNEL_KEY = "accounts.pending_channel"
PENDING_RESEND_AT_KEY = "accounts.pending_resend_at"
SMS_RESENT_KEY = "accounts.sms_resent"
SMS_LATE_KEY = "accounts.sms_late"
# This page's wrong answers for the code it waits on. Counted here, never read from the
# cache, so a number with no code (an unlinked Telegram) answers like one with a code.
PENDING_MISSES_KEY = "accounts.pending_misses"
# The link token the account page is waiting on, kept server-side rather than in a URL.
TELEGRAM_LINK_KEY = "accounts.telegram_link"

# How long the resend button stays disabled after each send: the server takes one
# code per number every two minutes, so the button waits as long.
RESEND_COOLDOWN_SECONDS = 120
EMAIL_CARD = "#account-email"

WRONG_CODE = "کد ورود اشتباه است یا اعتبارش تمام شده است."
# The server deletes a code at its fifth wrong guess (otp.MAX_ATTEMPTS).
CODE_SPENT = "کد ورود بعد از ۵ بار اشتباه باطل شد. کد جدید بگیرید."
CODE_RESENT = "کد جدید را برایتان پیامک کردیم."
# SMS.ir gave no clear answer, so the page does not say that the message went.
CODE_LATE = "ممکن است پیامک کد ورود کمی دیر برسد. اگر تا دو دقیقه نرسید، دوباره کد بگیرید."
# Shown on the code page by its script and on the number page without one, so
# it names the page that ran out.
PAGE_EXPIRED = "درخواست کد ورود را پیدا نکردیم. شماره‌ی موبایلتان را دوباره وارد کنید."
# On the sign-in page, for a session too old to link a Telegram or set a new email
# (services.signed_in_lately).
SIGN_IN_TO_LINK = "برای اتصال تلگرام، یک بار دیگر وارد حساب کاربری شوید."
# After signing in, the form shows the old address, so the new one is typed again.
SIGN_IN_TO_CHANGE_EMAIL = (
    "ایمیل جدیدتان ذخیره نشد. یک بار دیگر وارد حساب کاربری شوید و آن را دوباره بنویسید."
)
SIGN_IN_TO_REMOVE_EMAIL = (
    "ایمیلتان حذف نشد. یک بار دیگر وارد حساب کاربری شوید و آن را دوباره حذف کنید."
)


def _safe_next(request: HttpRequest) -> str:
    """Where to send someone once they are signed in.

    `@login_required` already puts the page they wanted in `?next=`, and until
    now both login views threw it away and sent everyone to `/account/`. That
    is only invisible while `/account/` is the one protected page; the moment
    the cart arrives, "sign in to see your order" would land on the wrong one.

    The host check is the whole security of this: without it `?next=` accepts
    an absolute URL and the login page becomes an open redirect, which is
    worth more to a phisher on a shop's own domain than on anyone else's.
    """
    candidate = request.POST.get("next") or request.GET.get("next") or ""
    # A path, or `redirect` reads the word as the name of a page and fails.
    if candidate.startswith("/") and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return reverse("account")


@never_cache
@require_http_methods(["GET", "POST"])
def login_code_request(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        if _wants_json(request):
            return JsonResponse({"ok": True, "next": _safe_next(request)})
        return redirect(_safe_next(request))

    # Keep the previous choices on return from «تغییر شماره».
    form = PhoneForm(
        request.POST or None,
        initial={
            "phone": request.session.get(PENDING_PHONE_KEY),
            "channel": request.session.get(PENDING_CHANNEL_KEY, "sms"),
        },
    )
    status = 400
    if request.method == "POST" and form.is_valid():
        phone = form.cleaned_data["phone"]
        channel = form.cleaned_data["channel"]
        # Telegram's delivery status must never decide which page opens.
        if (
            phone == request.session.get(PENDING_PHONE_KEY)
            and channel == request.session.get(PENDING_CHANNEL_KEY)
            and _seconds_left(request.session.get(PENDING_EXPIRES_KEY, 0))
        ):
            return _continue_code_request(request)
        try:
            issued = services.request_login_code(request, phone, channel=channel)
        except services.CodeNotSent as exc:
            if _wants_json(request):
                return JsonResponse({"ok": False, "error": _as_text(exc)}, status=503)
            form.add_error(None, exc.message)
            status = 503
        except services.RateLimited as exc:
            form.add_error(None, exc.message)
            status = 429
        else:
            _remember_code_request(request, phone, issued)
            request.session.pop(SMS_RESENT_KEY, None)
            return _continue_code_request(request)

    if request.method == "POST" and _wants_json(request):
        error = next((error for errors in form.errors.values() for error in errors), PAGE_EXPIRED)
        return JsonResponse({"ok": False, "error": str(error)}, status=status)
    return render(
        request,
        "accounts/login_code_request.html",
        {"form": form, "next": _safe_next(request), "shop_marks": shop_marks()},
        status=503 if status == 503 else 200,
    )


@never_cache
@require_http_methods(["GET", "POST"])
def login_code_verify(request: HttpRequest) -> HttpResponse:
    phone = request.session.get(PENDING_PHONE_KEY)
    if not phone:
        if request.method == "POST" and _wants_json(request):
            return JsonResponse({"ok": False, "error": PAGE_EXPIRED}, status=400)
        return redirect("login-code")

    form = CodeForm(request.POST or None)
    status = 200
    if request.method == "POST" and form.is_valid():
        try:
            user = services.complete_code_login(request, phone, form.cleaned_data["code"])
        except services.RateLimited as exc:
            form.add_error(None, exc.message)
            status = 429
        else:
            if user is not None:
                request.session.pop(PENDING_PHONE_KEY, None)
                request.session.pop(PENDING_EXPIRES_KEY, None)
                request.session.pop(PENDING_CHANNEL_KEY, None)
                request.session.pop(PENDING_RESEND_AT_KEY, None)
                request.session.pop(SMS_RESENT_KEY, None)
                request.session.pop(SMS_LATE_KEY, None)
                request.session.pop(PENDING_MISSES_KEY, None)
                destination = request.session.pop(PENDING_NEXT_KEY, None) or reverse("account")
                if _wants_json(request):
                    return JsonResponse({"ok": True, "next": destination})
                return redirect(destination)
            misses = request.session.get(PENDING_MISSES_KEY, 0) + 1
            request.session[PENDING_MISSES_KEY] = misses
            if misses >= otp.MAX_ATTEMPTS:
                # The code is gone on the server too, so the page stops its clock and
                # offers a new one rather than calling the right code wrong.
                request.session[PENDING_EXPIRES_KEY] = 0
                form.add_error(None, CODE_SPENT)
            else:
                form.add_error(None, WRONG_CODE)

    # The six-cell input submits by fetch so it can flash green before leaving the
    # page. Same view, same rules — only the shape of the answer changes, which is
    # why this is a header check and not a second endpoint.
    if request.method == "POST" and _wants_json(request):
        error = next(iter(form.non_field_errors()), None) or next(
            (e for errors in form.errors.values() for e in errors), WRONG_CODE
        )
        return JsonResponse(
            {
                "ok": False,
                "error": str(error),
                "expires_in": _seconds_left(request.session.get(PENDING_EXPIRES_KEY, 0)),
            },
            status=status,
        )

    return render(
        request,
        "accounts/login_code_verify.html",
        {
            "form": form,
            # Whole, not half hidden: this browser typed it a moment ago, and a typo lands
            # in the middle digits a mask would hide.
            "phone": to_persian_digits(phone),
            "expires_in": _seconds_left(request.session.get(PENDING_EXPIRES_KEY, 0)),
            "resend_cooldown": _seconds_left(request.session.get(PENDING_RESEND_AT_KEY, 0)),
            "sms_delivery_text": _sms_notice(request),
            "next": request.session.get(PENDING_NEXT_KEY) or reverse("account"),
            "channel": request.session.get(PENDING_CHANNEL_KEY, "sms"),
            "telegram_bot_url": telegram.bot_url(),
            "shop_marks": shop_marks(),
        },
    )


def shop_marks() -> list[Product]:
    """The logos on the shelves of the little shop beside a sign-in form: services on sale, each brand
    once (chatgpt-go and chatgpt-plus share a logo)."""
    marked = Product.objects.public().exclude(image="").exclude(image=None)
    marks: dict[str, Product] = {}
    for product in marked.only("slug", "image", "brand_colour").order_by("created_at", "id"):
        marks.setdefault(product.slug.partition("-")[0], product)
    return list(marks.values())[:3]


def _wants_json(request: HttpRequest) -> bool:
    return "application/json" in request.headers.get("Accept", "")


def _remember_code_request(request: HttpRequest, phone: str, issued: services.CodeRequest) -> None:
    request.session[PENDING_PHONE_KEY] = phone
    request.session[PENDING_EXPIRES_KEY] = issued.expires_at
    request.session[PENDING_CHANNEL_KEY] = issued.channel
    request.session[PENDING_RESEND_AT_KEY] = int(time.time()) + RESEND_COOLDOWN_SECONDS
    request.session[SMS_LATE_KEY] = issued.late
    request.session.pop(PENDING_MISSES_KEY, None)


def _sms_notice(request: HttpRequest) -> str:
    """What the page says of the last SMS in place of its first line; empty keeps that line."""
    if request.session.get(SMS_LATE_KEY):
        return CODE_LATE
    return CODE_RESENT if request.session.get(SMS_RESENT_KEY) else ""


def _pending_code_data(request: HttpRequest) -> dict[str, str | int | bool]:
    late = {"sms_notice": CODE_LATE} if request.session.get(SMS_LATE_KEY) else {}
    return {
        **late,
        "ok": True,
        "expires_in": _seconds_left(request.session.get(PENDING_EXPIRES_KEY, 0)),
        "cooldown": _seconds_left(request.session.get(PENDING_RESEND_AT_KEY, 0)),
        "channel": request.session.get(PENDING_CHANNEL_KEY, "sms"),
        "phone": to_persian_digits(request.session.get(PENDING_PHONE_KEY, "")),
    }


def _continue_code_request(request: HttpRequest) -> HttpResponse:
    # Keep the validated destination across form submissions and session rotation.
    request.session[PENDING_NEXT_KEY] = _safe_next(request)
    if _wants_json(request):
        return JsonResponse(_pending_code_data(request))
    return redirect("login-code-verify")


def _as_text(exc: services.CodeNotSent) -> str:
    """For a script, which sets the message as text, where markup would show."""
    return exc.text


def _seconds_left(expires_at: int) -> int:
    """Relative, not absolute: the browser counts down on its own clock from
    this number, so a wrong clock on the customer's machine cannot skew it."""
    return max(0, int(expires_at) - int(time.time()))


@never_cache
@require_http_methods(["POST"])
def login_code_resend(request: HttpRequest) -> HttpResponse:
    """Send a fresh code to the number already waiting in the session.

    Replaces the outstanding code unless the new message was clearly refused; a send
    that fails leaves the code already on the phone, and its expiry, as they were. The
    page's script asks for JSON and restarts its countdown from the new expiry; a
    plain form post, from a browser with JavaScript off, is sent back to the page
    with a message.
    The same limits as the first request apply — one code per number every two
    minutes, five an hour — so the button's cooldown is a courtesy, not the
    defence, and without JavaScript there is no cooldown at all.
    """
    phone = request.session.get(PENDING_PHONE_KEY)
    if not phone:
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": PAGE_EXPIRED}, status=400)
        messages.error(request, PAGE_EXPIRED)
        return redirect("login-code")
    channel_form = ChannelForm(
        {"channel": request.POST.get("channel", request.session.get(PENDING_CHANNEL_KEY, "sms"))}
    )
    if not channel_form.is_valid():
        error = "روش دریافت کد درست نیست. صفحه را دوباره باز کنید و کد بگیرید."
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": error}, status=400)
        messages.error(request, error)
        return redirect("login-code-verify")
    try:
        issued = services.request_login_code(
            request, phone, channel=channel_form.cleaned_data["channel"]
        )
    except services.CodeNotSent as exc:
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": _as_text(exc)}, status=503)
        messages.error(request, exc.message)
        return redirect("login-code-verify")
    except services.RateLimited as exc:
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": exc.message}, status=429)
        messages.error(request, exc.message)
        return redirect("login-code-verify")
    _remember_code_request(request, phone, issued)
    request.session[SMS_RESENT_KEY] = issued.channel == "sms"
    if not _wants_json(request):
        return redirect("login-code-verify")
    return JsonResponse({**_pending_code_data(request), "sms_notice": _sms_notice(request)})


@require_http_methods(["POST"])
def logout(request: HttpRequest) -> HttpResponse:
    """POST only. A GET logout can be triggered by any image tag on any site,
    which is a cross-site request forgery that logs your customers out for fun."""
    if "everywhere" in request.POST and request.user.is_authenticated:
        request.user.end_sessions()
        # One of those devices may hold a Telegram link that is still open.
        telegram.cancel_link(request.user)
    django_logout(request)
    return redirect("home")


@never_cache
@login_required
def account(request: HttpRequest) -> HttpResponse:
    """Everything about the account itself, on one page.

    It used to be two: an overview that listed a fact and a profile page that
    listed it again and let you edit it. Two pages, one fact, and a first word —
    «پیشخوان» — that said nothing about what was on them. The shop grows by
    adding sections that are genuinely different, not by splitting one.
    """
    user = cast(User, request.user)  # @login_required guarantees this
    email_refused = ""
    removing, cancelling = "remove" in request.POST, "cancel" in request.POST
    typed = request.method == "POST" and not (removing or cancelling)
    form = ProfileForm(request.POST if typed else None, initial={"email": user.email})
    if user.email:
        form.fields["email"].label = "ایمیل جدید"
    if request.method == "POST":
        if cancelling:
            request.session.pop(services.PENDING_EMAIL_KEY, None)
            return redirect(reverse("account") + EMAIL_CARD)
        if removing or form.is_valid():
            email = "" if removing else form.cleaned_data["email"]
            # The account's address receives the next orders' delivery codes, so only a fresh
            # sign-in changes it. Removing it counts: the next order's address would take its place.
            if email != user.email and not services.signed_in_lately(request):
                refused = SIGN_IN_TO_CHANGE_EMAIL if email else SIGN_IN_TO_REMOVE_EMAIL
                django_logout(request)
                messages.info(request, refused)
                return redirect(
                    f"{reverse('login-code')}?{urlencode({'next': reverse('account')})}"
                )
            if removing:
                request.session.pop(services.PENDING_EMAIL_KEY, None)
                if user.email:
                    user.email, user.email_confirmed = "", False
                    user.save(update_fields=["email", "email_confirmed"])
                    messages.success(request, "ایمیل حذف شد.")
                return redirect(reverse("account") + EMAIL_CARD)
            if email == user.email and user.email_confirmed:
                form.add_error("email", "همین ایمیل در حسابتان ثبت شده است.")
            else:
                try:
                    services.send_email_code(request, user, email)
                except ValidationError as refusal:
                    # The saved address is right; only its code could not be sent.
                    if email == user.email:
                        email_refused = " ".join(refusal.messages)
                    else:
                        form.add_error("email", refusal)
                else:
                    return redirect(reverse("account") + EMAIL_CARD)
    pending = services.pending_email(request)
    current = current_order(user)
    return render(
        request,
        "accounts/account.html",
        {
            "profile_form": form,
            "pending_email": pending,
            "email_refused": email_refused,
            # Isolated left to right, or the address flips its neighbours inside Persian text.
            "email_sent": f"کد را به ایمیل \N{LEFT-TO-RIGHT ISOLATE}{pending}"
            "\N{POP DIRECTIONAL ISOLATE} فرستادیم. اگر پیدایش نکردید، پوشه‌ی Spam را هم ببینید.",
            "section": "profile",
            "current_order": customer_summary(current) if current else None,
            "telegram": _telegram_section(request, user),
        },
    )


@sensitive_post_parameters("code")
@never_cache
@login_required
@require_POST
def account_email_confirm(request: HttpRequest) -> HttpResponse:
    try:
        services.confirm_email(request, cast(User, request.user), request.POST.get("code", ""))
    except ValidationError as refusal:
        error = " ".join(refusal.messages)
        # The six cells send the code by fetch and turn green or red on this answer.
        if _wants_json(request):
            return JsonResponse({"ok": False, "error": error}, status=400)
        messages.error(request, error)
    else:
        messages.success(request, "ایمیل تأیید و ذخیره شد.")
        if _wants_json(request):
            return JsonResponse({"ok": True, "next": reverse("account") + EMAIL_CARD})
    return redirect(reverse("account") + EMAIL_CARD)


def _telegram_section(request: HttpRequest, user: User) -> dict[str, object] | None:
    if not settings.TELEGRAM_BOT_TOKEN:
        return None
    if user.telegram_id:
        request.session.pop(TELEGRAM_LINK_KEY, None)
        return {"linked": True, "username": user.telegram_username}
    token = request.session.get(TELEGRAM_LINK_KEY)
    if token and not telegram.link_is_waiting(user, token):
        # Failed, expired or replaced: the page offers a fresh link instead.
        request.session.pop(TELEGRAM_LINK_KEY, None)
        token = None
    return {
        "linked": False,
        "token": token,
        "deep_link": telegram.deep_link(token) if token else "",
        "bot": settings.TELEGRAM_BOT_USERNAME,
    }


@never_cache
@login_required
@require_GET
def account_telegram_state(request: HttpRequest) -> JsonResponse:
    """What the waiting page asks until the bot's confirm goes through or the link expires."""
    section = _telegram_section(request, cast(User, request.user)) or {}
    if section.get("linked"):
        return JsonResponse({"state": "linked"})
    return JsonResponse({"state": "waiting" if section.get("token") else "unlinked"})


@never_cache
@login_required
@require_POST
def account_telegram(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    action = request.POST.get("action")
    if action == "link" and not services.signed_in_lately(request):
        django_logout(request)
        messages.info(request, SIGN_IN_TO_LINK)
        back = urlencode({"next": reverse("account") + "#telegram"})
        return redirect(f"{reverse('login-code')}?{back}")
    # Unlink is never limited: it is what the link alert tells a customer to do, and only a
    # linked account can send its email, each link already bounded below and in the bot.
    if action == "link" and not ratelimit.hit(ratelimit.TELEGRAM_CHANGES_PER_ACCOUNT, str(user.pk)):
        messages.error(request, "در ۲۴ ساعت فقط ۵ بار می‌توانید لینک اتصال تلگرام بگیرید.")
    elif action == "link" and settings.TELEGRAM_BOT_TOKEN:
        request.session[TELEGRAM_LINK_KEY] = telegram.start_link(user)
    elif action == "unlink":
        telegram.unlink(user)
        request.session.pop(TELEGRAM_LINK_KEY, None)
        messages.success(request, "اتصال تلگرام قطع شد.")
    return redirect(reverse("account") + "#telegram")
