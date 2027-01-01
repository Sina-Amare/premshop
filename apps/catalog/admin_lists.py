"""The product and plan lists: what a row says, and the filters above it.

A row answers what an operator opens the list for: what it is, whether it sells, for how
much, who supplies it, and what is still missing. Two products can carry the same name, so
the address stands under it. Every cell reads rows the list has already prefetched, so the
query count does not grow with the page.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

from django.contrib import admin
from django.contrib.admin.templatetags.admin_urls import add_preserved_filters
from django.db.models import F, Prefetch, Q, QuerySet
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import supplier_watch
from apps.catalog.admin_guide import GROUPS, choose_supplier_url, manage_supply_url
from apps.catalog.models import Plan, Product
from apps.core.formatting import format_countdown, panel_join, panel_toman, to_panel_digits
from apps.core.panel_links import page_address

# Nothing to say in this cell. A phone leaves the cell out (admin-lists.css).
NOTHING = format_html('<span class="is-nothing">{}</span>', "—")

# From the state that needs somebody first to the one that needs nobody.
URGENCY = ("problem", "attention", "progress", "neutral", "done")
UNSUPPLIED = _("فعلاً تأمین نمی‌شود")
UNDECIDED = _("اطلاعات فعال‌سازی مشخص نشده")


# --- The filters ----------------------------------------------------------------


class SellingFilter(admin.SimpleListFilter):
    """The words of the column «وضعیت فروش» (`sale_state` below), each finding the rows that say it.
    A filter on the plan's own switch called a plan of an unpublished product open for sale."""

    title = _("وضعیت فروش")
    parameter_name = "sale"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [
            ("open", _("در حال فروش")),
            ("stopped", _("فروش متوقف")),
            ("sold_out", _("موجودی تمام شده")),
            ("unsupplied", UNSUPPLIED),
            ("undecided", UNDECIDED),
            ("product", _("محصول پیش‌نویس یا ناموجود")),
        ]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Any]) -> QuerySet[Any]:
        live = Q(product__status=Product.Status.ACTIVE)
        undecided = Q(is_available=True, input_type=Plan.InputType.UNREVIEWED)
        in_stock = Q(is_available=True) & ~Q(stock_quantity=0) & ~Q(supplier_stock=0)
        rows = {
            "open": live & in_stock & ~undecided,
            "undecided": live & in_stock & undecided,
            "stopped": live & Q(is_available=False),
            "sold_out": live & Q(is_available=True, stock_quantity=0),
            "unsupplied": live & Q(is_available=True, supplier_stock=0) & ~Q(stock_quantity=0),
            "product": ~live,
        }
        return queryset.filter(rows[value]) if (value := self.value()) in rows else queryset


class SupplierFilter(admin.SimpleListFilter):
    """Whose supplier is still to be chosen. The owner's list alone offers it."""

    title = _("تأمین‌کننده")
    parameter_name = "supplier"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [
            ("missing", _("پلن بدون تأمین‌کننده دارد")),
            ("linked", _("همه‌ی پلن‌هایش تأمین‌کننده دارد")),
        ]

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
        return [("missing", _("بدون تأمین‌کننده")), ("linked", _("تأمین‌کننده دارد"))]


# --- Rows -----------------------------------------------------------------------


def row_change_url(model_admin: Any, request: HttpRequest, pk: Any) -> str:
    """A row's form, which leads back to this list with its filters."""
    opts = model_admin.opts
    url = reverse(f"admin:{opts.app_label}_{opts.model_name}_change", args=[pk])
    context = {"opts": opts, "preserved_filters": model_admin.get_preserved_filters(request)}
    # get_preserved_filters reads the list's own address on the list, and on a form the one it
    # was opened from.
    return str(add_preserved_filters(context, url))


def supplier_links() -> Prefetch[Any]:
    from apps.catalog import supplier_watch

    links = supplier_watch.offer_links().order_by("priority", "id")
    return Prefetch("supplier_links", queryset=links)


def with_supply(plans: QuerySet[Plan], request: HttpRequest) -> QuerySet[Plan]:
    """What a row or a form says of a plan's supply, read with the plans themselves."""
    from apps.catalog import supplier_watch_admin

    supplier = "watch_state__current_link__supplier_item__supplier"
    plans = (
        supplier_watch_admin.annotate_watch_settings(plans)
        .select_related("product", supplier)
        .defer(f"{supplier}__items", f"{supplier}__avatar_data")
    )
    if not request.user.is_superuser:
        return plans
    # The state itself is the owner's to read: `unsupplied` has other words for a row without it.
    return plans.annotate(supply_state=F("watch_state__supply_state")).prefetch_related(
        supplier_links()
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
    """What the product still lacks, linked to the first of it on its form. The guide there says
    why, and leads to the rest."""
    found = product.publish_findings()
    if not found:
        return format_html('<span class="is-nothing">{}</span>', gettext("ندارد"))
    row, field, _message = found[0]
    if row is product and field != "plans":
        place = f"id_{field}"
    else:
        place = GROUPS.get(type(row), "plans-group")
    return format_html(
        '<a class="cell-link" href="{}#{}">{}</a>',
        url,
        place,
        _counted(gettext("%(count)s مورد ناقص"), len(found)),
    )


# --- Suppliers, on the owner's lists ---------------------------------------------


def _state(url: str, name: str, extra: str, tone: str, label: str) -> SafeString:
    return format_html(
        '<a href="{}" class="panel-supply-cell">'
        '<span class="panel-supply-cell__name"><bdi>{}</bdi><bdi>{}</bdi></span>'
        "{}</a>",
        url,
        name,
        extra,
        pill(tone, label) if label else "",
    )


def _choose(url: str, label: str, name: str) -> SafeString:
    # Every row says «انتخاب تأمین‌کننده»: a screen reader also hears for which one.
    return format_html(
        '<a class="cell-link" href="{}">{}<span class="sr-only"> {}</span></a>', url, label, name
    )


def _purchase_link(plan: Plan, name: str) -> SafeString:
    """The page the owner buys the plan from, in a tab of its own."""
    if not plan.supplier_url:
        return format_html("")
    return format_html(
        '<a class="cell-link" href="{}" target="_blank" rel="noopener noreferrer">{}'
        '<span class="sr-only"> {}</span></a>',
        plan.supplier_url,
        gettext("باز کردن صفحه‌ی خرید"),
        name,
    )


def product_supply(product: Product, back: str) -> SafeString:
    """Who supplies the product, in the state of the plan that needs somebody most, and the
    next plan that has nobody."""
    from apps.catalog import supplier_watch_admin

    now = timezone.now()
    connected, bare = [], []
    for plan in product.plans.all():
        summary = supplier_watch_admin.summarize_plan_links_light(
            plan, list(plan.supplier_links.all()), now=now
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
                worst["supplier_label"],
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

    summary = supplier_watch_admin.summarize_plan_links_light(plan, list(plan.supplier_links.all()))
    name = panel_join((plan.product.name, plan.title))
    bought_at = _purchase_link(plan, name)
    if not summary["has_links"]:
        # A plan the owner supplies by hand is not waiting for anybody.
        return bought_at or _choose(
            choose_supplier_url(plan, back), gettext("انتخاب تأمین‌کننده"), name
        )
    extra = (
        _counted(gettext("+%(count)s جایگزین"), summary["backup_count"])
        if summary["backup_count"]
        else ""
    )
    # A sale its suppliers have stopped is said once, in the column of the sale.
    is_said = sale_state(plan)[1] == summary["status_label"]
    state = _state(
        manage_supply_url(plan, back),
        summary["supplier_label"],
        extra,
        summary["status_tone"],
        "" if is_said else summary["status_label"],
    )
    return format_html("{}{}", state, bought_at)


def supply_column(cell: Callable[[Any, str], SafeString], request: HttpRequest) -> Any:
    """The supplier column of this request: its links lead back to the list as it is now,
    with its search, filters and page."""
    back = page_address(request)

    @admin.display(description=_("تأمین‌کننده"))
    def supply_source(obj: Any) -> SafeString:
        return cell(obj, back)

    return supply_source


# --- A plan's own cells ----------------------------------------------------------


def unsupplied(plan: Plan) -> tuple[str, str] | None:
    """The tone and the words for a plan nobody can buy because of its suppliers."""
    if plan.supplier_stock != 0:
        return None
    said = {
        str(supplier_watch.OUT_OF_STOCK): supplier_watch.NOBODY_HAS_IT,
        str(supplier_watch.STOPPED_FOR_LOSS): supplier_watch.FOR_LOSS,
    }.get(getattr(plan, "supply_state", None) or "")
    return (said.tone, str(said.label)) if said else ("attention", str(UNSUPPLIED))


def sale_state(plan: Plan) -> tuple[str, str]:
    """Whether the plan can be bought now, and if not, what stops it: the tone and the words.

    A plan in stock under a product that is not on the site is not for sale either.
    """
    if plan.product.status != Product.Status.ACTIVE:
        tone = "draft" if plan.product.status == Product.Status.DRAFT else "problem"
        # The status in the words the product's own form and list use for it.
        status = plan.product.get_status_display()
        return tone, gettext("محصول: %(status)s") % {"status": status}
    if not plan.is_available:
        return "closed", gettext("فروش متوقف")
    if plan.stock_quantity == 0:
        return "attention", gettext("موجودی تمام شده")
    if said := unsupplied(plan):
        return said
    if plan.lacks_input_decision:
        return "problem", str(UNDECIDED)
    return "done", gettext("در حال فروش")


def pill(tone: str, label: str) -> SafeString:
    if tone == "draft":
        # At rest, not in progress: the neutral tone with a pencil, as in label.html.
        return format_html(
            '<span class="panel-pill" data-tone="closed" data-icon="draft">{}</span>', label
        )
    return format_html('<span class="panel-pill" data-tone="{}">{}</span>', tone, label)


def stock_cell(plan: Plan) -> SafeString:
    if plan.stock_left is None:
        return format_html('<span class="cell-quiet">{}</span>', gettext("نامحدود"))
    return format_html("<span>{}</span>", _counted(gettext("%(count)s عدد"), plan.stock_left))
