"""The product and plan lists: what a row says, and the search and filters above it.

A row answers what an operator opens the list for: what it is, whether it sells, for how
much, who supplies it, and what is still missing. Two products can carry the same name, so
the address stands under it. Every cell reads rows the list has already prefetched, so the
query count does not grow with the page.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlencode

from django.contrib import admin
from django.contrib.admin.templatetags.admin_urls import add_preserved_filters
from django.db.models import Prefetch, Q, QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from unfold.admin import ModelAdmin

from apps.catalog.admin_guide import choose_supplier_url, manage_supply_url
from apps.catalog.models import Plan, PlanSupplierLink, Product
from apps.core.formatting import format_countdown, panel_toman, to_panel_digits
from apps.core.panel_links import page_address

# Nothing to say in this cell. A phone leaves the cell out (admin-catalog.css).
NOTHING = format_html('<span class="is-nothing">{}</span>', "—")

# From the state that needs somebody first to the one that needs nobody.
URGENCY = ("problem", "attention", "progress", "neutral", "done")


# --- The page -------------------------------------------------------------------


class ListPageMixin(ModelAdmin):
    """A list whose search and filters stand above it, each with its name."""

    # The filters shown without a press; the rest wait under «فیلترهای بیشتر».
    main_filters: ClassVar[tuple[str, ...]] = ()
    list_per_page = 50

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """A select left on «همه» arrives as an empty value, which Django would look up:
        no product has the status «». The address the operator keeps has none of them."""
        params = parse_qsl(request.GET.urlencode(), keep_blank_values=True)
        kept = [(key, value) for key, value in params if value.strip()]
        if request.method == "GET" and len(kept) != len(params):
            return HttpResponseRedirect(f"{request.path}?{urlencode(kept)}")
        return super().changelist_view(request, extra_context)


class SellingFilter(admin.BooleanFieldListFilter):
    """«موجود» with «بله» and «خیر» did not say what was being asked."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.title = str(_("فروش پلن"))

    def choices(self, changelist: Any) -> Any:
        labels = {"1": gettext("باز"), "0": gettext("متوقف")}
        for choice in super().choices(changelist):
            value = dict(parse_qsl(str(choice["query_string"]).lstrip("?"))).get(self.lookup_kwarg)
            yield {**choice, "display": labels.get(value or "", choice["display"])}


class SupplierFilter(admin.SimpleListFilter):
    """Whose supplier is still to be chosen. The owner's list alone offers it."""

    title = _("تأمین‌کننده")
    parameter_name = "supplier"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [("missing", _("پلن بدون تأمین‌کننده دارد")), ("linked", _("همه‌ی پلن‌ها وصل است"))]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
        if self.value() not in {"missing", "linked"}:
            return queryset
        bare = Plan.objects.filter(supplier_links__isnull=True)
        if queryset.model is Plan:
            rule = Q(pk__in=bare.values("pk"))
            return queryset.filter(rule if self.value() == "missing" else ~rule)
        rule = Q(pk__in=bare.values("product"))
        if self.value() == "missing":
            return queryset.filter(rule)
        # A product with no plan has nothing to connect.
        return queryset.filter(~rule, pk__in=Plan.objects.values("product"))


class PlanSupplierFilter(SupplierFilter):
    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [("missing", _("بدون تأمین‌کننده")), ("linked", _("متصل"))]


# --- Rows -----------------------------------------------------------------------


def row_change_url(model_admin: Any, request: HttpRequest, pk: Any, anchor: str = "") -> str:
    """A row's form, which leads back to this list with its filters."""
    opts = model_admin.opts
    url = reverse(f"admin:{opts.app_label}_{opts.model_name}_change", args=[pk])
    context = {"opts": opts, "preserved_filters": model_admin.get_preserved_filters(request)}
    # get_preserved_filters reads the list's own address on the list, and on a form the one it
    # was opened from.
    return str(add_preserved_filters(context, url)) + (f"#{anchor}" if anchor else "")


def supplier_links() -> Prefetch[Any]:
    return Prefetch(
        "supplier_links",
        queryset=PlanSupplierLink.objects.select_related(
            "supplier_item", "supplier_item__supplier"
        ).order_by("priority", "id"),
    )


def price_range(plans: Sequence[Plan]) -> SafeString:
    prices = [plan.effective_price for plan in plans]
    if not prices:
        return NOTHING
    low, high = min(prices), max(prices)
    if low == high:
        return amount(low)
    # One element of two unbreakable parts, «تا» with the second. Under the name on a phone
    # each piece was a flex item of its own, and «تا» could stand alone on a line.
    return format_html(
        '<span class="panel-range"><span class="panel-amount">{}</span> '
        '<span class="panel-amount">{} {}</span></span>',
        panel_toman(low, with_unit=False),
        gettext("تا"),
        panel_toman(high),
    )


def amount(value: Decimal) -> SafeString:
    """A toman figure that never breaks across lines; «تومان» used to land a
    line below its number in a narrow column."""
    return format_html('<span class="panel-amount">{}</span>', panel_toman(value))


def countdown(seconds: int) -> SafeString:
    """Time left on a discount, in the time colour (ADR-0016)."""
    return format_html('<span class="panel-time">{}</span>', format_countdown(seconds))


def promotion_note(plans: Sequence[Plan]) -> SafeString | None:
    """How long the soonest-ending discount has, across every plan on sale.

    The catalogue's only real clock, and it was invisible from the list: to learn that a
    promotion ends tonight the operator had to open the product and read two date boxes.
    Reading only the cheapest plan hid three of the four discounts that were running.
    """
    running = [plan for plan in plans if plan.promotion_is_active]
    if not running:
        return None
    ends = [left for plan in running if (left := plan.promo_seconds_left) is not None]
    if not ends:
        return format_html("<span>{}</span>", gettext("تخفیف بدون پایان"))
    return format_html("<span>{} {}</span>", gettext("پایان تخفیف:"), countdown(min(ends)))


def price_note(product: Product) -> SafeString:
    """Under the price: how many plans there are, how many of them cannot be bought, and
    the discount that is running."""
    plans, selling = list(product.plans.all()), product.available_plans()
    if not plans:
        count = gettext("بدون پلن")
    elif len(selling) == len(plans):
        count = _counted(gettext("%(count)s پلن"), len(plans))
    else:
        count = gettext("%(count)s پلن، %(out)s ناموجود") % {
            "count": to_panel_digits(len(plans)),
            "out": to_panel_digits(len(plans) - len(selling)),
        }
    note = promotion_note(selling)
    parts = [format_html("<span>{}</span>", count), *([note] if note else [])]
    return format_html_join("", "{}", ((part,) for part in parts))


def _counted(text: str, count: int) -> str:
    return text % {"count": to_panel_digits(count)}


def missing_cell(product: Product, url: str) -> SafeString:
    """What the product still lacks, linked to the steps on its form."""
    count = len(product.publish_findings())
    if not count:
        return format_html('<span class="is-nothing">{}</span>', gettext("ندارد"))
    return format_html(
        '<a class="cell-link" href="{}">{}</a>', url, _counted(gettext("%(count)s کمبود"), count)
    )


# --- Suppliers, on the owner's lists ---------------------------------------------


def _state(url: str, name: str, extra: str, tone: str, label: str) -> SafeString:
    return format_html(
        '<a href="{}" class="panel-supply-cell">'
        '<span class="panel-supply-cell__name"><bdi>{}</bdi><bdi>{}</bdi></span>'
        '<span class="panel-pill" data-tone="{}">{}</span></a>',
        url,
        name,
        extra,
        tone,
        label,
    )


def _choose(url: str, label: str, name: str) -> SafeString:
    # Every row says «انتخاب تأمین‌کننده»: a screen reader also hears for which one.
    return format_html(
        '<a class="cell-link" href="{}">{}<span class="sr-only"> {}</span></a>', url, label, name
    )


def product_supply(product: Product, back: str) -> SafeString:
    """Who supplies the product, in the state of the plan that needs somebody most, and the
    next plan that has nobody."""
    from apps.catalog import supplier_watch_admin

    settings_row = supplier_watch_admin.watch_settings_from_obj(product)
    now = timezone.now()
    connected, bare = [], []
    for plan in product.plans.all():
        summary = supplier_watch_admin.summarize_plan_links_light(
            plan, list(plan.supplier_links.all()), settings_row=settings_row, now=now
        )
        if summary["has_links"]:
            connected.append((plan, summary))
        else:
            bare.append(plan)
    cells = []
    if connected:
        plan, worst = min(connected, key=lambda entry: URGENCY.index(entry[1]["status_tone"]))
        extra = ""
        if len(connected) > 1:
            extra = _counted(gettext("+%(count)s پلن"), len(connected) - 1)
        elif worst["backup_count"]:
            extra = _counted(gettext("+%(count)s جایگزین"), worst["backup_count"])
        cells.append(
            _state(
                manage_supply_url(plan, back),
                worst["primary_label"],
                extra,
                worst["status_tone"],
                worst["status_label"],
            )
        )
    if bare:
        label = (
            _counted(gettext("%(count)s پلن بدون تأمین‌کننده"), len(bare))
            if connected
            else gettext("انتخاب تأمین‌کننده")
        )
        cells.append(_choose(choose_supplier_url(bare[0], back), label, product.name))
    return format_html_join("", "{}", ((cell,) for cell in cells)) or NOTHING


def plan_supply(plan: Plan, back: str) -> SafeString:
    from apps.catalog import supplier_watch_admin

    summary = supplier_watch_admin.summarize_plan_links_light(
        plan,
        list(plan.supplier_links.all()),
        settings_row=supplier_watch_admin.watch_settings_from_obj(plan),
    )
    if not summary["has_links"]:
        name = f"{plan.product.name}، {plan.title}"
        return _choose(choose_supplier_url(plan, back), gettext("انتخاب تأمین‌کننده"), name)
    extra = (
        _counted(gettext("+%(count)s جایگزین"), summary["backup_count"])
        if summary["backup_count"]
        else ""
    )
    return _state(
        manage_supply_url(plan, back),
        summary["primary_label"],
        extra,
        summary["status_tone"],
        summary["status_label"],
    )


def supply_column(cell: Callable[[Any, str], SafeString], request: HttpRequest) -> Any:
    """The supplier column of this request: its links lead back to the list as it is now,
    with its search, filters and page."""
    back = page_address(request)

    @admin.display(description=_("تأمین‌کننده"))
    def supply_source(obj: Any) -> SafeString:
        return cell(obj, back)

    return supply_source


# --- A plan's own cells ----------------------------------------------------------


def sale_state(plan: Plan) -> tuple[str, str]:
    """Whether the plan can be bought now, and if not, what stops it: the tone and the words.

    A plan in stock under a product that is not on the site is not for sale either.
    """
    if plan.product.status != Product.Status.ACTIVE:
        tone = "progress" if plan.product.status == Product.Status.DRAFT else "problem"
        # The status in the words the product's own form and list use for it.
        status = plan.product.get_status_display()
        return tone, gettext("محصول: %(status)s") % {"status": status}
    if not plan.is_available:
        return "closed", gettext("فروش متوقف")
    if plan.stock_quantity == 0:
        return "attention", gettext("موجودی تمام شده")
    return "done", gettext("در حال فروش")


def pill(tone: str, label: str) -> SafeString:
    return format_html('<span class="panel-pill" data-tone="{}">{}</span>', tone, label)


def stock_cell(plan: Plan) -> SafeString:
    if plan.stock_quantity is None:
        return format_html('<span class="cell-quiet">{}</span>', gettext("نامحدود"))
    return format_html("<span>{}</span>", _counted(gettext("%(count)s عدد"), plan.stock_quantity))
