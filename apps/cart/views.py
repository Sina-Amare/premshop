from collections.abc import Callable

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from redis.exceptions import RedisError

from apps.cart import services
from apps.catalog.models import Plan, Product
from apps.catalog.pricing import usdt_rate
from apps.catalog.templatetags.prices import monthly_price_key, official_price_key
from apps.core import ratelimit
from apps.core.formatting import format_toman, to_persian_digits
from apps.orders import holiday


class LineForm(forms.Form):
    plan = forms.IntegerField(min_value=1)
    quantity = forms.IntegerField(
        min_value=0,
        required=False,
        error_messages={
            "invalid": "تعداد باید عدد صحیح باشد.",
            "min_value": "تعداد نمی‌تواند کمتر از صفر باشد.",
        },
    )
    step = forms.IntegerField(min_value=-1, max_value=1, required=False)


def _page(request: HttpRequest, *, error: str = "", status: int = 200) -> HttpResponse:
    cart = services.get_cart(request)
    return render(
        request,
        "cart/detail.html",
        {
            "cart": services.cart_summary(cart),
            "cart_revision": cart.updated_at.isoformat() if cart else "",
            "error": error,
        },
        status=status,
    )


@never_cache
@require_GET
def detail(request: HttpRequest) -> HttpResponse:
    return _page(request)


def _may_open_cart(request: HttpRequest) -> bool:
    try:
        return ratelimit.hit(ratelimit.GUEST_CARTS_PER_IP, ratelimit.client_ip(request))
    except RedisError:  # nothing else of a cart needs it
        return True


def _change(request: HttpRequest, operation: Callable[..., object]) -> HttpResponse:
    wants_json = request.headers.get("Accept") == "application/json"

    def error(message: str) -> HttpResponse:
        if wants_json:
            return JsonResponse({"message": message}, status=400)
        return _page(request, error=message, status=400)

    form = LineForm(request.POST)
    if not form.is_valid():
        message = next(iter(form.errors.get("quantity", ())), "صفحه را دوباره باز کنید.")
        return error(str(message))
    kwargs = {"plan_id": form.cleaned_data["plan"]}
    if operation is not services.remove_from_cart:
        quantity = form.cleaned_data["quantity"]
        if quantity is None and operation is services.add_to_cart:
            quantity = 1
        if quantity is None:
            return error("تعداد را وارد کنید.")
        if operation is services.set_quantity:
            quantity += form.cleaned_data["step"] or 0
        kwargs["quantity"] = quantity
    new_guest = not request.user.is_authenticated and request.session.session_key is None
    if new_guest and operation is services.add_to_cart and not _may_open_cart(request):
        return error(
            "از این شبکه سبدهای خرید زیادی ساخته شده است. وارد حسابتان شوید یا یک ساعت دیگر دوباره امتحان کنید."
        )
    try:
        operation(request, **kwargs)
    except ValidationError as exc:
        if new_guest:
            request.session.flush()
        return error(" ".join(exc.messages))
    if wants_json:
        plans = list(
            Plan.objects.filter(
                product__plans__pk=kwargs["plan_id"], product__in=Product.objects.public()
            ).select_related("product")
        )
        data = _state(request, plans)
        plan = next((plan for plan in plans if plan.pk == kwargs["plan_id"]), None)
        name = f"{plan.product.name}، {plan.title}" if plan else "این مورد"
        removed = operation is services.remove_from_cart or kwargs.get("quantity") == 0
        if removed:
            data["message"] = f"{name} از سبد خرید حذف شد."
        elif operation is services.set_quantity:
            data["message"] = f"تعداد {name} در سبد خرید تغییر کرد."
        else:
            data["message"] = f"{name} به سبد خرید اضافه شد."
            # Worded as the cart page's summary; where that shows a dash, the toast states no total.
            cart = services.cart_summary(services.get_cart(request))
            if cart.has_purchasable_items:
                label = "جمع سبد خرید" if cart.ready else "جمع موارد آماده‌ی خرید"
                # A no-break space keeps «تومان» on the figure's line in every browser.
                total = format_toman(cart.total).replace(" ", "\u00a0")
                data["total"] = f"{label}: {total}"
            if plan:
                # Separate lines, so a Latin product name cannot set the sentence's direction.
                data |= {
                    "title": "به سبد خرید اضافه شد",
                    "item": plan.product.name,
                    "option": plan.title,
                    "image": plan.product.image.url if plan.product.image else "",
                }
        return JsonResponse(data)
    return redirect("cart")


def _state(request: HttpRequest, plans: list[Plan]) -> dict[str, object]:
    count = services.cart_count(request)
    cart = services.get_cart(request)
    rate = usdt_rate(plans)
    return {
        "revision": cart.updated_at.isoformat() if cart else "",
        "count": count,
        "count_text": to_persian_digits(count),
        "count_label": f"سبد خرید، {to_persian_digits(count)} عدد",
        "holiday": holiday.checkout_closed(has_items=count > 0),
        "options": {
            str(option.plan.pk): {
                "max_add": option.max_add,
                "in_cart": option.in_cart,
                "maximum": option.maximum,
                "available": option.plan.is_available and option.maximum > 0,
                "selectable": option.selectable,
                "price_html": render_to_string(
                    "catalog/_price.html", {"plan": option.plan}
                ).strip(),
                "promotion_html": render_to_string(
                    "catalog/_purchase_promotion.html", {"plan": option.plan}
                ).strip(),
                # Against the plans asked for, which on a product page are all of its plans.
                "monthly_html": render_to_string(
                    "catalog/_monthly_price.html", {"plan": option.plan, "plans": plans}
                ).strip(),
                "monthly_key": monthly_price_key(option.plan, plans),
                "official_html": render_to_string(
                    "catalog/_official_price.html", {"plan": option.plan, "rate": rate}
                ).strip(),
                "official_key": official_price_key(option.plan, rate),
                "price_key": (
                    format_toman(option.plan.effective_price, with_unit=False)
                    + "|"
                    + format_toman(option.plan.sale_price, with_unit=False)
                    + "|"
                    + (
                        str(int(option.plan.promo_ends_at.timestamp()))
                        if option.plan.promo_ends_at
                        else ""
                    )
                ),
            }
            for option in services.purchase_options(request, plans)
        },
    }


@never_cache
@require_GET
def availability(request: HttpRequest) -> HttpResponse:
    values = request.GET.getlist("plan")
    if len(values) > 50 or any(not value.isdecimal() or len(value) > 10 for value in values):
        return JsonResponse({"message": "صفحه را دوباره باز کنید."}, status=400)
    plans = list(
        Plan.objects.filter(pk__in=values, product__in=Product.objects.public()).select_related(
            "product"
        )
    )
    return JsonResponse(_state(request, plans))


@never_cache
@require_POST
def add(request: HttpRequest) -> HttpResponse:
    return _change(request, services.add_to_cart)


@never_cache
@require_POST
def quantity(request: HttpRequest) -> HttpResponse:
    return _change(request, services.set_quantity)


@never_cache
@require_POST
def remove(request: HttpRequest) -> HttpResponse:
    return _change(request, services.remove_from_cart)


@never_cache
@login_required
@require_POST
def renew(request: HttpRequest, item_id: int) -> HttpResponse:
    try:
        services.renew(request, item_id=item_id)
    except PermissionDenied:
        # Another buyer's item reads as no item at all.
        raise Http404 from None
    except ValidationError as exc:
        return _page(request, error=" ".join(exc.messages), status=400)
    return redirect("cart")
