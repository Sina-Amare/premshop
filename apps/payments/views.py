import uuid

from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from apps.accounts import telegram
from apps.accounts.forms import CodeForm, PhoneForm
from apps.accounts.models import User
from apps.accounts.services import signed_in_lately
from apps.accounts.views import shop_marks
from apps.cart.services import cart_summary, get_cart
from apps.core.formatting import format_toman
from apps.orders import holiday
from apps.orders.selectors import current_unpaid_order
from apps.orders.services import UnpaidOrderExists
from apps.payments import services
from apps.payments.forms import CheckoutForm

# The code a buyer applied, so the page a redirect lands on is quoted with it.
CHECKOUT_CODE = "payments.checkout_code"


def _page(
    request: HttpRequest,
    *,
    discount_code: str = "",
    error: str = "",
    email_error: ValidationError | None = None,
    held: ValidationError | None = None,
    input_error: ValidationError | None = None,
    status: int = 200,
) -> HttpResponse:
    account = request.user if request.user.is_authenticated else None
    if holiday.current() is not None:
        cart = get_cart(request)
        has_items = cart is not None and cart.items.exists()
        return render(
            request,
            "payments/checkout.html",
            {
                "checkout_holiday": (
                    holiday.CHECKOUT_CLOSED_WITH_CART if has_items else holiday.CHECKOUT_CLOSED
                ),
                "existing": current_unpaid_order(account) if account is not None else None,
            },
            status=409 if request.method == "POST" else 200,
        )
    if email_error is not None and account is not None:
        account.refresh_from_db()
    quote = None
    existing = None
    order_limit = ""
    if request.user.is_authenticated:
        try:
            quote = services.quote_checkout(user=request.user, discount_code=discount_code)
        except UnpaidOrderExists as exc:
            existing = exc.order
        except ValidationError as exc:
            if getattr(exc, "code", None) == "order_limit":
                order_limit = " ".join(exc.messages)
            else:
                error = error or " ".join(exc.messages)
            if request.method == "POST" and status == 200:
                status = 400
    # An order held back for a changed code: a valid code shows its new total and why
    # nothing was placed; an invalid one has already said why above.
    if held is not None and quote is not None:
        error, status = " ".join(held.messages), 409
    purchase = quote.purchase if quote else None
    if purchase is None and discount_code and request.user.is_authenticated and existing is None:
        try:
            purchase = services.quote_checkout(user=request.user).purchase
        except ValidationError:
            pass
    initial = {
        "checkout_id": uuid.uuid4(),
        "quote": quote.token if quote else "",
        "discount_code": discount_code,
        "email": request.POST.get(
            "email", request.user.email if request.user.is_authenticated else ""
        )[:254],
    }
    if purchase:
        for line in purchase.lines:
            key = f"customer_input_{line.plan.pk}"
            initial[key] = request.POST.get(key, "")[:2000]
    summary = cart_summary(get_cart(request))
    renewed = {line.plan_id: line.renews_order for line in summary.lines if line.renews_order}
    form = CheckoutForm(
        initial=initial,
        purchase=purchase,
        account=account,
        save_email=signed_in_lately(request),
        renewed=renewed,
    )
    if (
        request.method == "POST"
        and request.POST.get("action") == "checkout"
        and (error or status == 400)
    ):
        submitted = CheckoutForm(request.POST, purchase=purchase, account=account)
        submitted.is_valid()
        if email_error is not None and not submitted.has_error("email"):
            submitted.add_error("email", email_error)
        # Keep field errors while presenting a new quote.
        form.errors.update(submitted.errors)
        for _, bound in form.input_fields:
            if bound.errors:
                bound.field.widget.attrs["aria-describedby"] += f" {bound.auto_id}_error"
    # Said beside its field; at the top only when no field on this page shows it.
    if input_error is not None and not any(bound.errors for _, bound in form.input_fields):
        error = " ".join(input_error.messages)
    if order_limit or existing or (request.user.is_authenticated and not summary.lines):
        error = ""  # What the page shows in place of the form says it.
    return render(
        request,
        "payments/checkout.html",
        {
            "quote": quote,
            "purchase": purchase,
            "lines": (
                [(line, renewed.get(line.plan.pk)) for line in purchase.lines] if purchase else []
            ),
            "existing": existing,
            "order_limit": order_limit,
            "error": error,
            "form": form,
            "cart": summary,
            "phone_form": PhoneForm(),
            "telegram_bot_url": telegram.bot_url(),
            "code_form": CodeForm(),
            "shop_marks": [] if request.user.is_authenticated else shop_marks(),
        },
        status=status,
    )


def _answer(user: User, action: str, code: str) -> str:
    """What pressing one of the form's smaller buttons did. The page opens again at its top, away
    from the summary."""
    try:
        purchase = services.quote_checkout(user=user, discount_code=code).purchase
    except ValidationError:
        return ""  # The page itself says why.
    total = format_toman(purchase.total)
    if action == "apply_discount":
        return f"کد تخفیف اعمال شد. مبلغ نهایی سفارش {total} است."
    if action == "remove_discount":
        return f"کد تخفیف حذف شد. مبلغ نهایی سفارش {total} است."
    return "سفارشتان هنوز ثبت نشده است. برای ثبت، دکمه‌ی «ثبت سفارش» را بزنید."


@never_cache
@require_http_methods(["GET", "POST"])
def checkout(request: HttpRequest) -> HttpResponse:
    if request.method == "GET":
        return _page(request, discount_code=request.session.get(CHECKOUT_CODE, ""))
    if not request.user.is_authenticated:
        return redirect_to_login(reverse("checkout"))
    user = request.user
    code = request.POST.get("discount_code", "")[:32]
    action = request.POST.get("action")
    if action in ("review", "apply_discount", "remove_discount"):
        if action == "remove_discount":
            code = ""
        if action == "apply_discount" and not code.strip():
            return _page(request, error="کد تخفیف را وارد کنید.", status=400)
        try:
            services.prepare_checkout(user=user)
        except ValidationError as exc:
            return _page(request, discount_code=code, error=" ".join(exc.messages), status=400)
        request.session[CHECKOUT_CODE] = code
        if answer := _answer(user, action, code):
            messages.info(request, answer)
        # Redirected, so Back lands on a page rather than a resent form; but a redirect
        # keeps only the code, so a form holding typed details is answered in place.
        typed = request.POST.get("email", "") not in ("", user.email) or any(
            value for key, value in request.POST.items() if key.startswith("customer_input_")
        )
        return _page(request, discount_code=code) if typed else redirect("checkout")
    # A blank email can still be an exact replay after the account loses its contact.
    form = CheckoutForm(request.POST)
    if action != "checkout" or not form.is_valid():
        errors = form.errors
        error = " ".join(
            " ".join(map(str, values)) for name, values in errors.items() if name != "email"
        )
        if not error and (action != "checkout" or "email" not in errors):
            error = "مشکلی در فرم ثبت سفارش پیش آمد. صفحه را دوباره باز کنید."
        return _page(request, discount_code=code, error=error, status=400)
    try:
        order = services.checkout(
            user=user,
            quote=form.cleaned_data["quote"],
            checkout_id=form.cleaned_data["checkout_id"],
            email=form.cleaned_data["email"],
            customer_inputs={
                key.removeprefix("customer_input_"): request.POST.get(key, "")
                for key in request.POST
                if key.startswith("customer_input_")
            },
            discount_code=form.cleaned_data["discount_code"],
            # As on the account page: only a recent sign-in gives the account an address.
            save_email=signed_in_lately(request),
        )
    except UnpaidOrderExists:
        return _page(request, discount_code=code, status=409)
    except ValidationError as exc:
        code_name = getattr(exc, "code", None)
        if code_name == "email_required":
            return _page(request, discount_code=code, email_error=exc, status=400)
        if code_name in ("holiday", "order_limit"):
            return _page(request, discount_code=code, status=409)
        if code_name == "unapplied_discount":
            return _page(request, discount_code=code, held=exc)
        if code_name == "customer_input":
            return _page(request, discount_code=code, input_error=exc, status=400)
        return _page(
            request,
            discount_code=code,
            error=" ".join(exc.messages),
            status=409 if code_name == "quote_changed" else 400,
        )
    request.session.pop(CHECKOUT_CODE, None)
    # The order's own card says how to pay; the greeting only confirms it was placed.
    messages.success(request, "سفارشتان ثبت شد.")
    return redirect("order-detail", order_number=order.order_number)
