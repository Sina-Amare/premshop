import re
from datetime import timedelta
from typing import Any, cast

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from redis.exceptions import RedisError

from apps.accounts.models import User
from apps.cart.services import renewable
from apps.catalog.models import Product
from apps.core import ratelimit
from apps.core.formatting import format_jalali, format_toman, mask_phone, to_persian_digits
from apps.orders import holiday, proof
from apps.orders import status as order_status
from apps.orders.forms import ReviewForm
from apps.orders.models import (
    Delivery,
    DeliveryField,
    Order,
    OrderItem,
    OrderItemEvent,
    OrderSupportIdentifier,
    Review,
)
from apps.orders.selectors import (
    ANSWER_LEADS,
    customer_orders,
    customer_requests,
    customer_summary,
    customer_timeline,
    order_for_tracking,
    order_lead,
)
from apps.orders.services import (
    RENEWAL_OVER,
    available_claim_reasons,
    can_submit_customer_input,
    cancel_unpaid_order,
    input_last_day,
    kept_until,
    open_customer_claim,
    renewal_last_day,
    renewal_refusal,
    replace_support_token,
    reveal_delivery,
    submit_customer_input,
)

ORDERS_PER_PAGE = 20
_TRACKING_IP = ratelimit.Limit("tracking:ip", times=30, seconds=60)
_TRACKING_TOKEN = ratelimit.Limit("tracking:token", times=60, seconds=60)
INVOICE_NOTICE = "این فاکتور رسید پرداخت نیست."
# The code steps redirect back to the delivery section and a new replacement request to its own,
# so their notices are shown there.
DELIVERY_NOTICE = "order-delivery"
REQUEST_NOTICE = "order-requests"
ALL_ORDERS = "all"
DELIVERY_SENT = {
    "email": "کد را به ایمیل {target} فرستادیم. اگر پیدایش نکردید، پوشه‌ی Spam را هم ببینید.",
    "sms": "کد را به شماره‌ی {target} پیامک کردیم.",
    "late": "ممکن است پیامک کد کمی دیر به شماره‌ی {target} برسد. اگر تا دو دقیقه نرسید، دوباره کد بگیرید.",
}


def _masked_email(email: str) -> str:
    return (email[:1] + "•••@" + email.partition("@")[2]) if email else ""


@never_cache
@login_required
@require_GET
def order_list(request: HttpRequest) -> HttpResponse:
    now = timezone.now()
    orders = list(customer_orders(cast(User, request.user)))
    leads = {order.pk: order_lead(order, now) for order in orders}
    # What waits for the customer or is on its way stands first, by the one ranking of the
    # states; what is finished or closed follows by date. The sort keeps newest first in each.
    orders.sort(key=lambda order: order.pk, reverse=True)
    open_rank = {state: place for place, state in enumerate(order_status.RANK)}
    closed = open_rank["delivered"]
    orders.sort(key=lambda order: min(open_rank[leads[order.pk]], closed))
    groups: dict[str, list[Any]] = {key: [] for key in order_status.TABS}
    for order in orders:
        groups[order_status.tab_of(leads[order.pk])].append(order)
    tab = request.GET.get("tab", "")
    if tab not in groups:
        tab = ALL_ORDERS
    listed = orders if tab == ALL_ORDERS else groups[tab]
    page = Paginator(listed, ORDERS_PER_PAGE).get_page(request.GET.get("page"))
    return render(
        request,
        "orders/list.html",
        {
            "page": page,
            "summaries": [customer_summary(order) for order in page],
            "tab": tab,
            # Groups narrow a list that holds more than one kind; an empty one is no choice.
            "tabs": [
                {"key": ALL_ORDERS, "label": "همه", "count": len(orders)},
                *(
                    {"key": key, "label": label, "count": len(groups[key])}
                    for key, (label, _) in order_status.TABS.items()
                    if groups[key] or key == tab
                ),
            ],
            "empty": order_status.TABS[tab][1] if tab in groups else "",
            "has_orders": bool(orders),
            "section": "orders",
        },
    )


def _owned_summary(request: HttpRequest, order_number: int) -> dict[str, Any]:
    order = get_object_or_404(customer_orders(cast(User, request.user)), order_number=order_number)
    return customer_summary(order)


def _units(order: Order) -> dict[int, str]:
    """«مورد ۱ از ۲» for each of several purchases of one plan, so that two headings with
    the same product and plan tell apart. Items are never added to a placed order."""
    same: dict[tuple[str, str], list[int]] = {}
    for item in sorted(order.items.all(), key=lambda one: one.pk):
        facts = item.product_snapshot
        same.setdefault((facts.get("name", ""), facts.get("plan_title", "")), []).append(item.pk)
    return {
        pk: f"مورد {to_persian_digits(place)} از {to_persian_digits(len(pks))}"
        for pks in same.values()
        if len(pks) > 1
        for place, pk in enumerate(pks, 1)
    }


def _again_url(summary: dict[str, Any]) -> str:
    """Where buying again starts: the first product still on sale, else the shop. Only the
    closed cards offer it."""
    if summary["card"]["state"] not in ("expired", "cancelled"):
        return ""
    ids = [
        line["product"].pk
        for group in summary["groups"]
        for line in group["lines"]
        if line["product"] is not None
    ]
    on_sale = {product.pk: product for product in Product.objects.public().filter(pk__in=ids)}
    for pk in ids:
        if pk in on_sale:
            return on_sale[pk].get_absolute_url()
    return reverse("home")


@never_cache
@login_required
@require_GET
def detail(request: HttpRequest, order_number: int) -> HttpResponse:
    return _render_detail(request, _owned_summary(request, order_number))


def _render_detail(
    request: HttpRequest,
    summary: dict[str, Any],
    *,
    error: str = "",
    section: str = "",
    delivery_error: str = "",
    status: int = 200,
    review_error: tuple[int, str, Any] | None = None,
    claim_error: tuple[int, str, dict[str, str]] | None = None,
    input_error: tuple[int, str] | None = None,
    opened: dict[int, dict[str, Any]] | None = None,
) -> HttpResponse:
    """The order page. `section` is the part a refused form belongs to, and `opened` what the
    logged reveal just read for one item: it exists in this one answer and nowhere else."""
    try:
        support_identifier = OrderSupportIdentifier.objects.filter(order=summary["order"]).first()
    except ImproperlyConfigured:
        support_identifier = None
    items = list(summary["order"].items.all())
    today = timezone.localdate()
    is_holiday = holiday.current() is not None
    holiday_delivery = is_holiday and any(
        item.status == OrderItem.Status.QUEUED and item.sla_paused_at for item in items
    )
    units = _units(summary["order"])
    for line in summary["lines"]:
        line["unit"] = units.get(line["item"].pk, "") if line["quantity"] == 1 else ""
    input_requests = [
        {
            "item": item,
            "unit": units.get(item.pk, ""),
            "can_submit": can_submit_customer_input(item),
            "last_day": input_last_day(item) if item.input_requested_at else None,
        }
        for item in items
        if item.status == OrderItem.Status.AWAITING_INPUT
    ]
    # The website form is the card's one primary action while every awaited item takes it.
    on_site = summary["card"]["state"] == "awaiting_input" and all(
        row["can_submit"] for row in input_requests
    )
    delivery = _delivery_context(request, summary["order"], opened or {})
    if delivery_error or review_error or opened:
        section = "delivery"
    elif claim_error:
        section = "requests"
    error = (
        error
        or _claim_refusal(delivery, claim_error)
        or _input_refusal(input_requests, input_error)
    )
    response = render(
        request,
        "orders/detail.html",
        {
            **summary,
            **delivery,
            "open_section": section or _first_section(delivery["delivery_rows"]),
            "timeline": customer_timeline(summary["order"]),
            "section": "orders",
            "error": error,
            # A delivered order has its request form for this; support stays in its own block.
            "contact": summary["card"]["contact"]
            and not on_site
            and summary["card"]["state"] != "delivered",
            "delivery_error": delivery_error,
            "input_requests": input_requests,
            "review_items": _review_items(summary["order"], review_error),
            # The last day to renew is worth a line once the subscription has ended.
            "renewals": [
                (item, renewal_last_day(item) if (item.expires_at or today) < today else None)
                for item in items
                if renewable(item)
            ],
            "renewals_over": [
                item
                for item in items
                if item.plan.product.is_public and renewal_refusal(item) == RENEWAL_OVER
            ],
            "renewal_over": RENEWAL_OVER,
            "has_site_input": any(row["can_submit"] for row in input_requests),
            "is_holiday": is_holiday,
            "holiday_delivery": holiday_delivery,
            "support_identifier": support_identifier,
            "again_url": _again_url(summary),
            "telegram_available": bool(settings.TELEGRAM_BOT_TOKEN),
            "several_products": len({item.product_snapshot["name"] for item in items}) > 1,
            "can_claim": any(row["claim_choices"] for row in delivery["delivery_rows"]),
            # Order news goes by email or Telegram; with neither, this page is the news.
            "reachable": bool(
                summary["order"].placement_email
                or summary["order"].user.email
                or (settings.TELEGRAM_BOT_TOKEN and summary["order"].user.telegram_id)
            ),
        },
        status=status,
    )
    response["Content-Encoding"] = "identity"
    response["Referrer-Policy"] = "same-origin"
    return response


def _first_section(rows: list[dict[str, Any]]) -> str:
    """What the page opens on: a request that waits or was just refused, else what was
    delivered, else what was bought."""
    if any(row["request_leads"] for row in rows):
        return "requests"
    return "delivery" if rows else "purchase"


def _review_items(order: Order, error: tuple[int, str, Any] | None) -> list[dict[str, Any]]:
    """A review is asked for what the buyer has in hand, not while it is being replaced; one
    already written stays."""
    items = [item for item in order.items.all() if item.delivered_at is not None]
    reviews = {
        review.order_item_id: review
        for review in Review.objects.filter(order_item_id__in=[item.pk for item in items])
    }
    units = _units(order)
    return [
        {
            "item": item,
            "review": reviews.get(item.pk),
            "unit": units.get(item.pk, ""),
            "error": error[1] if error and error[0] == item.pk else "",
            "submitted": error[2] if error and error[0] == item.pk else {},
        }
        for item in items
        if item.status == OrderItem.Status.DELIVERED or item.pk in reviews
    ]


def _claim_refusal(
    delivery: dict[str, Any], claim_error: tuple[int, str, dict[str, str]] | None
) -> str:
    """Put a refused request back beside its product with what the buyer chose and wrote, also
    where no form takes it any more; for an item without a delivery the page says it."""
    if claim_error is None:
        return ""
    item_id, message, submitted = claim_error
    for row in delivery["delivery_rows"]:
        if row["item"].pk == item_id:
            row["claim_refusal"] = message
            row["claim_submitted"] = submitted
            return ""
    return message


def _input_refusal(
    input_requests: list[dict[str, Any]], input_error: tuple[int, str] | None
) -> str:
    """Say a refused answer beside its own field; once no field takes it any more, the page
    says it."""
    if input_error is None:
        return ""
    item_id, message = input_error
    for row in input_requests:
        if row["item"].pk == item_id and row["can_submit"]:
            row["error"] = message
            return ""
    return message


def _claim_choices(item: OrderItem, delivered: Any, values: list[str]) -> list[dict[str, Any]]:
    """Each reason with the end of its own time: 48 hours for what arrived wrong, the warranty
    for what stopped, and the later of the two for anything else."""
    reasons = OrderItemEvent.ClaimReason
    hours = delivered + timedelta(hours=48) if reasons.DETAILS in values else None
    warranty = order_status.warranty_last_day(item) if reasons.STOPPED in values else None
    ends = {
        reasons.DETAILS: {"at": hours},
        reasons.SUBSCRIPTION: {"at": hours},
        reasons.STOPPED: {"day": warranty},
        reasons.OTHER: (
            {"day": warranty}
            if warranty and (hours is None or timezone.localdate(hours) <= warranty)
            else {"at": hours}
        ),
    }
    return [
        {"value": value, "label": reasons(value).label, **ends[reasons(value)]} for value in values
    ]


def _delivery_context(
    request: HttpRequest, order: Order, opened: dict[int, dict[str, Any]]
) -> dict[str, Any]:
    sets = {
        delivery.order_item_id: delivery
        for delivery in Delivery.objects.filter(order_item__order=order)
        .order_by("order_item_id", "-pk")
        .distinct("order_item_id")
        .defer("note")
        .prefetch_related(
            Prefetch(
                "fields", queryset=DeliveryField.objects.only("delivery_id", "position", "title")
            )
        )
    }
    units = _units(order)
    rows: list[dict[str, Any]] = [
        {
            "item": item,
            "unit": units.get(item.pk, ""),
            "delivery": sets.get(item.pk),
            "available": item.status
            in (OrderItem.Status.DELIVERED, OrderItem.Status.REPLACEMENT_REQUESTED),
            "opened": opened.get(item.pk),
        }
        for item in order.items.all()
        if item.delivered_at
    ]
    asked = customer_requests(order) if rows else {}
    recent = timezone.now() - ANSWER_LEADS
    for row in rows:
        item, delivery = row["item"], row["delivery"]
        row["kept_until"] = kept_until(item, delivery.created_at) if delivery else None
        row["ends"] = item.expires_at
        row["warranty_end"] = order_status.warranty_last_day(item)
        row["claim_choices"] = _claim_choices(
            item,
            delivery.created_at if delivery else None,
            available_claim_reasons(
                item, current_delivery_at=delivery.created_at if delivery else None
            ),
        )
        row["requests"] = asked.get(item.pk, [])
        last = row["requests"][0] if row["requests"] else None
        row["request_open"] = bool(last and last["state"] == "open")
        row["request_leads"] = row["request_open"] or bool(
            last and last["state"] == "rejected" and last["answered_at"] > recent
        )
    email, generation = proof.email_for(order) if rows else ("", 0)
    phone = proof.phone_for(order) if rows else ""
    contact = (email, generation, phone)
    session = request.session.session_key or ""
    try:
        until = (
            proof.confirmed_until(order=order, session_key=session, contact=contact)
            if rows
            else None
        )
        sent = (
            None
            if until or not rows
            else proof.sent(order=order, session_key=session, contact=contact)
        )
    except RedisError:  # only the proof lives there, so the page opens with the content shut
        until = sent = None
    return {
        "delivery_rows": rows,
        "delivery_ready": any(row["available"] and row["delivery"] for row in rows),
        "delivery_email": _masked_email(email),
        "delivery_phone": mask_phone(phone),
        "delivery_until": until,
        "delivery_sent": sent,
        # The mark on the requests' tab is for news, not for a request that still waits.
        "requests_answered": any(row["request_leads"] and not row["request_open"] for row in rows),
        "new_delivery_ready": any(
            row["requests"]
            and row["requests"][0]["state"] == "replaced"
            and row["available"]
            and row["delivery"]
            for row in rows
        ),
        "answer_ready": any(row["request_leads"] and row["requests"][0]["answer"] for row in rows),
        # One product to ask about and nothing asked yet: its form stands open.
        "request_form_open": len(rows) == 1 and not rows[0]["requests"],
    }


@sensitive_post_parameters("code")
@never_cache
@login_required
@require_POST
def delivery_code(
    request: HttpRequest, order_number: int, *, confirm: bool = False
) -> HttpResponse:
    summary = _owned_summary(request, order_number)
    arguments = {
        "order_id": summary["order"].pk,
        "actor": cast(User, request.user),
        "session_key": request.session.session_key or "",
    }
    # The digit boxes send the code by fetch and turn green or red on this answer.
    wants_json = confirm and "application/json" in request.headers.get("Accept", "")
    try:
        if confirm:
            if not proof.confirm_code(**arguments, code=request.POST.get("code", "")):
                raise ValidationError(
                    "کد اشتباه است یا اعتبارش تمام شده است. "
                    "اگر آن را در مرورگر دیگری گرفته‌اید، اینجا کد جدید بگیرید."
                )
        else:
            channel = "sms" if request.POST.get("channel") == "sms" else "email"
            answered = proof.request_code(
                **arguments, ip=ratelimit.client_ip(request), channel=channel
            )
            order = summary["order"]
            target = (
                mask_phone(proof.phone_for(order))
                if channel == "sms"
                else _masked_email(proof.email_for(order)[0])
            )
            # Isolated left to right, or the bullets flip the halves inside Persian text.
            sent = DELIVERY_SENT[channel if answered else "late"].format(
                target=f"\N{LEFT-TO-RIGHT ISOLATE}{target}\N{POP DIRECTIONAL ISOLATE}"
            )
            say = messages.success if answered else messages.info
            say(request, sent, DELIVERY_NOTICE)
    except ValidationError as invalid:
        if wants_json:
            return JsonResponse({"ok": False, "error": " ".join(invalid.messages)}, status=400)
        return _render_detail(
            request,
            _owned_summary(request, order_number),
            delivery_error=" ".join(invalid.messages),
            status=400,
        )
    card = reverse("order-detail", args=[order_number]) + "#order-delivery"
    return JsonResponse({"ok": True, "next": card}) if wants_json else redirect(card)


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def delivery_reveal(request: HttpRequest, order_number: int, item_id: int) -> HttpResponse:
    if request.method == "GET":
        # Only a press shows it. Signing in again, or a reload, comes here by address.
        return redirect(reverse("order-detail", args=[order_number]) + "#order-delivery")
    summary = _owned_summary(request, order_number)
    item = next((row for row in summary["order"].items.all() if row.pk == item_id), None)
    if item is None:
        raise Http404
    try:
        content = reveal_delivery(
            order_id=summary["order"].pk,
            item_id=item_id,
            actor=cast(User, request.user),
            ip=ratelimit.client_ip(request),
            customer_session=request.session.session_key or "",
        )
    except PermissionDenied:
        # The page was opened while the proof held; the owner only needs a new code.
        messages.error(request, proof.LAPSED, DELIVERY_NOTICE)
        return redirect(reverse("order-detail", args=[order_number]) + "#order-delivery")
    except ImproperlyConfigured:
        opened: dict[str, Any] = {"unreadable": True}
    else:
        # Without content it was cancelled or deleted meanwhile, which the fresh page says itself.
        opened = {"content": content}
    return _render_detail(request, _owned_summary(request, order_number), opened={item_id: opened})


@sensitive_post_parameters("review_text")
@never_cache
@login_required
@require_POST
def submit_review(request: HttpRequest, order_number: int, item_id: int) -> HttpResponse:
    item = get_object_or_404(
        OrderItem.objects.only("id", "status"),
        pk=item_id,
        order__order_number=order_number,
        order__user=request.user,
        delivered_at__isnull=False,
    )
    if item.status != OrderItem.Status.DELIVERED:
        return _render_detail(
            request,
            _owned_summary(request, order_number),
            error="وضعیت این خرید تغییر کرده است و فعلاً نمی‌توانید برایش نظر بنویسید.",
            section="delivery",
            status=409,
        )
    form = ReviewForm(request.POST)
    if not form.is_valid():
        return _render_detail(
            request,
            _owned_summary(request, order_number),
            status=400,
            review_error=(
                item_id,
                " ".join(str(error) for errors in form.errors.values() for error in errors),
                request.POST,
            ),
        )
    _, created = Review.objects.get_or_create(
        order_item_id=item_id,
        defaults={"rating": form.cleaned_data["rating"], "text": form.cleaned_data["review_text"]},
    )
    if not created:
        return _render_detail(
            request,
            _owned_summary(request, order_number),
            status=409,
            review_error=(item_id, "نظرتان برای این خرید قبلاً ثبت شده است.", {}),
        )
    return redirect(reverse("order-detail", args=[order_number]) + "#order-reviews")


@sensitive_post_parameters("customer_input")
@never_cache
@login_required
@require_POST
def provide_input(request: HttpRequest, order_number: int, item_id: int) -> HttpResponse:
    summary = _owned_summary(request, order_number)
    order = summary["order"]
    if not any(item.pk == item_id for item in order.items.all()):
        raise Http404
    try:
        expected = int(request.POST.get("expected_event_id", ""))
    except ValueError:
        expected = 0
    try:
        submit_customer_input(
            order_id=order.pk,
            item_id=item_id,
            actor=cast(User, request.user),
            expected_event_id=expected,
            customer_input=request.POST.get("customer_input", ""),
        )
    except ValidationError as invalid:
        return _render_detail(
            request,
            _owned_summary(request, order_number),
            status=400,
            input_error=(item_id, " ".join(invalid.messages)),
        )
    messages.success(request, "اطلاعات فعال‌سازی را دریافت کردیم.")
    return redirect("order-detail", order_number=order.order_number)


@sensitive_post_parameters()
@never_cache
@login_required
@require_POST
def file_claim(request: HttpRequest, order_number: int, item_id: int) -> HttpResponse:
    summary = _owned_summary(request, order_number)
    if not any(item.pk == item_id for item in summary["order"].items.all()):
        raise Http404
    try:
        expected = int(request.POST.get("expected_event_id", ""))
    except ValueError:
        expected = 0
    try:
        open_customer_claim(
            order_id=summary["order"].pk,
            item_id=item_id,
            actor=cast(User, request.user),
            expected_event_id=expected,
            reason=request.POST.get("reason", ""),
            detail=request.POST.get("detail", ""),
            telegram=request.POST.get("telegram", ""),
        )
    except ValidationError as invalid:
        submitted = {key: request.POST.get(key, "") for key in ("reason", "detail", "telegram")}
        return _render_detail(
            request,
            _owned_summary(request, order_number),
            status=400,
            claim_error=(item_id, " ".join(invalid.messages), submitted),
        )
    messages.success(request, "درخواست تعویض ثبت شد.", REQUEST_NOTICE)
    return redirect(reverse("order-detail", args=[order_number]) + "#order-requests")


@sensitive_post_parameters("expected_support_token")
@never_cache
@login_required
@require_POST
def replace_support(request: HttpRequest, order_number: int) -> HttpResponse:
    summary = _owned_summary(request, order_number)
    order = summary["order"]
    if request.POST.get("confirm") != "yes":
        return _render_detail(
            request,
            summary,
            error="برای تغییر شناسه، دکمه‌ی «ساخت شناسه‌ی جدید» را بزنید.",
            status=400,
        )
    try:
        replace_support_token(
            order_id=order.pk,
            actor=cast(User, request.user),
            expected_support_token=request.POST.get("expected_support_token", ""),
        )
    except ValidationError as invalid:
        return _render_detail(
            request,
            _owned_summary(request, order_number),
            error=" ".join(invalid.messages),
            status=400,
        )
    except ImproperlyConfigured, OrderSupportIdentifier.DoesNotExist:
        return _render_detail(request, summary, error="شناسه‌ی پشتیبانی در دسترس نیست.", status=503)
    # Said in the support box, beside the new identifier.
    messages.success(request, "شناسه‌ی پشتیبانی جدید آماده است.", "order-help")
    return redirect("order-detail", order_number=order.order_number)


@never_cache
@login_required
@require_POST
def cancel(request: HttpRequest, order_number: int) -> HttpResponse:
    summary = _owned_summary(request, order_number)
    order = summary["order"]
    error = "برای تأیید، دکمه‌ی «لغو سفارش» را بزنید."
    if request.POST.get("confirm") == "yes":
        try:
            cancel_unpaid_order(order_id=order.pk, actor=cast(User, request.user))
        except ValidationError as invalid:
            error = " ".join(invalid.messages)
        else:
            # The page itself now says it was cancelled; a flash above it would say it twice.
            return redirect("order-detail", order_number=order.order_number)
    return _render_detail(
        request,
        _owned_summary(request, order_number),
        error=error,
        section="purchase",
        status=400,
    )


@never_cache
@login_required
@require_GET
def invoice(request: HttpRequest, order_number: int) -> HttpResponse:
    summary = _owned_summary(request, order_number)
    order = summary["order"]
    money = summary["money"]
    # Until a payment is verified the sheet is no receipt; afterwards it says when it was paid.
    notice = "" if money["paid"] is not None else INVOICE_NOTICE
    paid = (
        f"پرداخت‌شده در {format_jalali(money['paid_at'])}: {format_toman(money['paid'])}"
        if money["paid"] is not None and money["paid_at"]
        else ""
    )
    data = {
        "number": to_persian_digits(order.order_number),
        "date": format_jalali(order.created_at),
        "status": summary["status"],
        "lines": [
            {
                "name": line["facts"].get("name", ""),
                "plan": line["facts"].get("plan_title", ""),
                "quantity": to_persian_digits(line["quantity"]),
                "status": line["status_label"],
                "price": format_toman(line["price"]),
                "amount": format_toman(line["amount"]),
            }
            for group in summary["groups"]
            for line in group["lines"]
        ],
        "subtotal": format_toman(order.subtotal),
        # Empty without a discount, so the downloaded image prints no «تخفیف: ۰» row.
        "discount": format_toman(order.discount_amount) if order.discount_amount else "",
        "discount_code": order.discount_snapshot.get("code", "") if order.discount_amount else "",
        "total": format_toman(order.total_amount),
        "returned": format_toman(money["returned"]) if money["returned"] else "",
        "owed": format_toman(money["owed"]) if money["owed"] else "",
        "notice": notice,
        "paid": paid,
    }
    response = render(
        None, "orders/invoice.html", {**summary, "invoice_data": data, "notice": notice}
    )
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    return response


@require_GET
def tracking(request: HttpRequest, token: str) -> HttpResponse:
    subject = salted_hmac("orders.tracking.limit", token).hexdigest()
    if not ratelimit.hit(_TRACKING_IP, ratelimit.client_ip(request)) or not ratelimit.hit(
        _TRACKING_TOKEN, subject
    ):
        return render(None, "orders/tracking_error.html", status=429)
    facts = order_for_tracking(token) if re.fullmatch(r"[A-Za-z0-9_-]{22,32}", token) else None
    if facts is None:
        return render(None, "orders/tracking_error.html", status=404)
    return render(None, "orders/tracking.html", {"tracking": facts})
