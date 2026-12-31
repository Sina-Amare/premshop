"""The offers list and one offer's panel, where an offer is linked to a shop plan.

Every filter is an ordinary address, so the list works without JavaScript and a link
back to it keeps its search, page and row. `static/js/supply-offers.js` fetches the same
addresses with the ``X-Panel-Fragment`` header and swaps the parts that changed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import groupby
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.timesince import timesince
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import plan_matching, pricing, supplier_admin, supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    SupplierItem,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.core import formatting
from apps.core.admin_return import place_name
from apps.core.panel_links import RETURN_PARAM, read_return_to, safe_panel_path, with_return_to

PAGE_SIZE = 60
# What each section shows of itself while the list is divided by section.
SECTION_ROWS = 5
# Which sections stand open on one supplier's page: their keys, «all», or empty for none.
OPEN_PARAM = "open"
# So few offers are read sooner than their sections are opened one by one.
OPEN_AT_ONCE = 24
# The most rows such a page has at once, shared by the sections that stand open.
OPEN_ROWS = 240
FRAGMENT_HEADER = "X-Panel-Fragment"

LINK_FILTER_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("all", _("همه‌ی پیشنهادها")),
    ("unlinked", _("بدون اتصال به پلن")),
    ("linked", _("متصل به پلن")),
)

# The filters a phone keeps behind «فیلترهای بیشتر», in the order they are shown.
EXTRA_FILTERS = (
    "stock",
    "length",
    "warranty",
    "min_usd",
    "max_usd",
    "type",
    "linked",
    "currency",
    "fresh",
)
# How many offers can be put beside each other.
PICK_LIMIT = PAGE_SIZE

# In a row the word «گارانتی» is part of the value, since no heading stands above it.
WARRANTY_SHORT_LABELS: dict[str, Any] = {
    "days_28_plus": _("گارانتی ۲۸ روز و بیشتر"),
    "full_term": _("گارانتی تمام دوره"),
    "days_8_27": _("گارانتی ۸ تا ۲۷ روز"),
    "short": _("گارانتی تا ۷ روز"),
    "conditional": _("گارانتی مشروط"),
    "none": _("بدون گارانتی"),
    "unknown": _("گارانتی نامشخص"),
}

# Whose chip reads «موجودی: تحویل دستی»: a value alone does not say what it filters.
CHIP_PATTERNS: dict[str, Any] = {
    "q": _("جستجو: %(value)s"),
    "stock": _("موجودی: %(value)s"),
    "length": _("مدت: %(value)s"),
    "warranty": _("گارانتی: %(value)s"),
    "type": _("نوع تحویل: %(value)s"),
    "linked": _("اتصال به پلن: %(value)s"),
    "section": _("بخش: %(value)s"),
    "currency": _("واحد پول: %(value)s"),
    "min_usd": _("قیمت: از %(value)s دلار"),
    "max_usd": _("قیمت: تا %(value)s دلار"),
    "pick": _("انتخاب شما: %(value)s پیشنهاد"),
}


@dataclass
class OfferFilters:
    """What the address asks for, cleaned, and how each part is written back to it."""

    values: dict[str, str]
    defaults: dict[str, str]
    suppliers: list[str] = field(default_factory=list)
    min_usd: Decimal | None = None
    max_usd: Decimal | None = None
    errors: dict[str, str] = field(default_factory=dict)
    plan: Plan | None = None
    # The product form or the list this plan's supplier is being chosen for.
    return_to: str = ""
    # The search a plan brings with it, by its product's name. Whole words, since «Plex» is
    # inside «Perplexity»; what the operator types is matched in parts as usual.
    plan_q: str = ""

    def params(self, *, without: str = "", supplier: str = "") -> list[tuple[str, str]]:
        """The address's query, leaving one filter or one supplier out."""
        pairs = [("plan", str(self.plan.pk))] if self.plan is not None else []
        if self.return_to:
            pairs.append((RETURN_PARAM, self.return_to))
        pairs += [("supplier", key) for key in self.suppliers if key != supplier]
        for key, value in self.values.items():
            if key == without:
                # A plan brings its own search, so clearing it has to be written down.
                if key == "q" and self.plan is not None:
                    pairs.append(("q", ""))
                continue
            if value != self.defaults.get(key, "") or (key == "q" and self.plan is not None):
                pairs.append((key, value))
        return pairs

    @property
    def active_extras(self) -> int:
        return sum(self.values.get(k, "") != self.defaults.get(k, "") for k in EXTRA_FILTERS)

    @property
    def is_plan_search(self) -> bool:
        asked = supplier_feed.fold_for_match(self.values["q"])
        return bool(self.plan_q) and asked == supplier_feed.fold_for_match(self.plan_q)

    @property
    def narrowed(self) -> bool:
        return bool(self.suppliers) or any(
            value != self.defaults.get(key, "")
            for key, value in self.values.items()
            if key != "sort"
        )


def wants_fragment(request: HttpRequest) -> bool:
    return request.headers.get(FRAGMENT_HEADER, "") == "1"


def fragment(request: HttpRequest, template: str, context: dict[str, Any]) -> HttpResponse:
    response = render(request, template, context)
    # The script swaps only what says it is a fragment: a login page never lands in a row.
    response[FRAGMENT_HEADER] = "1"
    return supplier_admin._private(response)


def digits_id(raw: str | None) -> int | None:
    value = (raw or "").strip()
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 12 else None


def plan_name(plan: Plan) -> str:
    """The plan in a sentence. Its Latin name is isolated, so the quotes around it stay put."""
    return gettext("%(product)s، %(plan)s") % {
        "product": f"\u2068{plan.product.name}\u2069",
        "plan": plan.title,
    }


def _url(base: str, params: list[tuple[str, str]]) -> str:
    return f"{base}?{urlencode(params)}" if params else base


def _read_price_bound(raw: str) -> tuple[Decimal | None, str, str]:
    """The bound, what the field shows, and what is wrong with it."""
    cleaned = supplier_feed.sanitize_query_text(raw, max_len=32)
    try:
        bound = supplier_feed.parse_usd_bound(cleaned)
    except ValidationError as exc:
        return None, cleaned, " ".join(exc.messages)
    return bound, supplier_feed._trim_decimal_str(bound) if bound is not None else "", ""


def _currency_options() -> list[tuple[str, Any]]:
    codes = sorted(
        {
            str(code).strip().upper()
            for code in SupplierItem.objects.filter(is_active=True)
            .exclude(price_currency="")
            .order_by("price_currency")
            .values_list("price_currency", flat=True)
            .distinct()
        }
    )
    options: list[tuple[str, Any]] = [("all", _("همه‌ی واحدهای پول"))]
    if any(code in supplier_feed.USD_EQUIVALENT_CURRENCIES for code in codes):
        options.append(("usd_group", _("دلار و تتر (USD / USDT)")))
    return [*options, *((code, code) for code in codes)]


def _type_options(supplier_key: str = "") -> list[tuple[str, Any]]:
    items = SupplierItem.objects.filter(is_active=True).exclude(product_type="")
    if supplier_key:
        items = items.filter(supplier__key=supplier_key)
    types = sorted(
        {
            str(value)
            for value in items.order_by("product_type")
            .values_list("product_type", flat=True)
            .distinct()
        }
    )
    # One choice for each name: suppliers write one type two ways, and a type nobody has
    # named yet belongs with the others.
    named = {
        str(supplier_feed.PRODUCT_TYPE_LABELS[key]): key
        for key in types
        if key in supplier_feed.PRODUCT_TYPE_LABELS
    }
    options = [("all", _("همه‌ی نوع‌ها")), *((key, label) for label, key in named.items())]
    if any(key not in supplier_feed.PRODUCT_TYPE_LABELS for key in types):
        options.append((supplier_feed.OTHER_PRODUCT_TYPE, supplier_feed.OTHER_PRODUCT_TYPE_LABEL))
    return options


def _warranty_options() -> list[tuple[str, Any]]:
    return [
        ("all", _("همه‌ی وضعیت‌های گارانتی")),
        *(
            (key, _("۲۸ روز و بیشتر (شامل مشروط‌ها)") if key == "days_28_plus" else label)
            for key, label in supplier_feed.WARRANTY_BUCKETS
        ),
    ]


def _length_options() -> list[tuple[str, Any]]:
    return [
        ("all", _("همه‌ی مدت‌ها")),
        ("under_month", _("کمتر از یک ماه")),
        ("month", supplier_feed.length_label(1, "m")),
        ("months_3", supplier_feed.length_label(3, "m")),
        ("months_6", supplier_feed.length_label(6, "m")),
        ("year", supplier_feed.length_label(1, "y")),
        ("over_year", _("بیشتر از یک سال")),
        ("other", _("مدت دیگر")),
        ("unknown", _("مدت نامشخص")),
    ]


def read_offer_filters(
    request: HttpRequest,
    *,
    default_sort: str,
    known_suppliers: set[str] | None = None,
    currencies: list[tuple[str, Any]] | None = None,
) -> OfferFilters:
    """The list's filters. A supplier's own page has no supplier or currency filter."""
    values = supplier_admin._read_filters(request, default_sort=default_sort)
    defaults = {
        **supplier_admin._FILTER_DEFAULTS,
        "sort": default_sort,
        "linked": "all",
        "length": "all",
    }
    linked = request.GET.get("linked", "all").strip()
    values["linked"] = linked if linked in dict(LINK_FILTER_OPTIONS) else "all"
    length = request.GET.get("length", "all").strip()
    values["length"] = length if length in dict(_length_options()) else "all"
    filters = OfferFilters(values=values, defaults=defaults)
    if known_suppliers is None:
        filters.return_to = read_return_to(request)
        return filters

    filters.suppliers = [
        key for key in dict.fromkeys(request.GET.getlist("supplier")) if key in known_suppliers
    ]
    known_currencies = {key for key, _label in currencies or []}
    currency = request.GET.get("currency", "all").strip()
    if currency not in known_currencies:
        currency = currency.upper() if currency.upper() in known_currencies else "all"
    values["currency"] = currency
    filters.min_usd, values["min_usd"], low_error = _read_price_bound(
        request.GET.get("min_usd", "")
    )
    filters.max_usd, values["max_usd"], high_error = _read_price_bound(
        request.GET.get("max_usd", "")
    )
    if low_error:
        filters.errors["min_usd"] = low_error
    if high_error:
        filters.errors["max_usd"] = high_error
    values["fresh"] = "1" if request.GET.get("fresh", "").strip() == "1" else ""
    picked = (digits_id(raw) for raw in ",".join(request.GET.getlist("pick")).split(","))
    values["pick"] = ",".join(
        str(pk) for pk in list(dict.fromkeys(pk for pk in picked if pk is not None))[:PICK_LIMIT]
    )
    defaults.update({"currency": "all", "min_usd": "", "max_usd": "", "fresh": "", "pick": ""})

    plan_id = digits_id(request.GET.get("plan"))
    if plan_id is not None:
        filters.plan = Plan.objects.select_related("product").filter(pk=plan_id).first()
    if filters.plan is not None:
        filters.return_to = read_return_to(request)
        defaults["q"] = ""
        filters.plan_q = plan_matching.default_offer_query(filters.plan.product)
        if "q" not in request.GET:
            values["q"] = filters.plan_q
        if values["q"]:
            defaults["sort"] = "match"
        if request.GET.get("sort", defaults["sort"]).strip() == "match":
            values["sort"] = "match"
    else:
        # Before anything is chosen the list opens divided by section. «همه» is a choice too: every
        # offer in one order. So is an order, which says nothing about the first rows of a section.
        defaults["section"] = ""
        if values["section"] == "all" and request.GET.get("section", "").strip() != "all":
            values["section"] = ""
        if not filters.narrowed and values["sort"] == request.GET.get("sort", "").strip():
            values["section"] = "all"
    if not filters.narrowed and "sort" not in request.GET:
        # The cheapest of everything is a page of test items at one cent; what sells says more.
        values["sort"] = defaults["sort"] = "sold"
    return filters


def _chips(
    filters: OfferFilters,
    base_url: str,
    options: dict[str, list[tuple[str, Any]]],
    names: dict[str, str],
) -> list[dict[str, str]]:
    """The filters in use, each with the address that drops only it."""
    chips = [
        {
            "label": gettext("تأمین‌کننده: %(value)s") % {"value": names[key]},
            "href": _url(base_url, filters.params(supplier=key)),
        }
        for key in filters.suppliers
    ]
    for key, value in filters.values.items():
        if key == "sort" or value == filters.defaults.get(key, "") or key in filters.errors:
            continue
        if key == "section" and value in {"all", *supplier_feed.SECTION_LABELS}:
            # Its cell in the board of sections is marked, and «همه» beside it drops it.
            continue
        if key == "fresh":
            label = gettext("فقط موجود و به‌روز")
        else:
            named = dict(options.get(key, [])).get(value, value)
            shown = formatting.to_panel_digits(value) if key.endswith("_usd") else named
            if key == "pick":
                shown = formatting.to_panel_digits(value.count(",") + 1)
            label = str(CHIP_PATTERNS[key]) % {"value": shown}
        chips.append({"label": label, "href": _url(base_url, filters.params(without=key))})
    return chips


def _supplied_from(
    offer_ids: Sequence[int], *, rate: int | None
) -> list[supplier_watch.PlanSupplySummary]:
    """The plans linked to these offers, each with every supplier it has: the others decide which
    one is in use and what the open orders leave."""
    linked = PlanSupplierLink.objects.filter(supplier_item__in=offer_ids)
    plans = {
        plan.pk: plan
        for plan in Plan.objects.filter(pk__in=linked.values("plan"))
        .select_related("product", "watch_state")
        .order_by("product__name", "sort_order", "pk")
    }
    links: dict[int, list[PlanSupplierLink]] = {plan_id: [] for plan_id in plans}
    for link in supplier_watch.plan_links(plans):
        link.plan = plans[link.plan_id]
        links[link.plan_id].append(link)
    now = timezone.now()
    return [
        supplier_watch.evaluate_plan_supply(
            plan,
            links[plan.pk],
            usdt_rate_toman=rate,
            state=getattr(plan, "watch_state", None),
            now=now,
        )
        for plan in plans.values()
    ]


def links_by_offer(
    offer_ids: Sequence[int], *, rate: int | None
) -> dict[int, list[dict[str, Any]]]:
    """The plans each offer on the page is linked to, in a fixed number of queries."""
    found: dict[int, list[dict[str, Any]]] = {offer_id: [] for offer_id in offer_ids}
    for supply in _supplied_from(offer_ids, rate=rate):
        for usability in supply.link_evals:
            if usability.item.pk not in found:
                continue
            state = supplier_watch.link_state(usability)
            found[usability.item.pk].append(
                {
                    "plan_id": supply.plan.pk,
                    "product_name": supply.plan.product.name,
                    "plan_title": supply.plan.title,
                    "profit_basis": supplier_watch.profit_basis(usability),
                    "state_label": str(state.label),
                    "tone": state.tone,
                }
            )
    return found


def offer_url(
    offer_id: int,
    *,
    list_url: str = "",
    plan: Plan | None = None,
    linked: int | None = None,
    return_to: str = "",
) -> str:
    """One offer's page. It leads back to the list it stands in, or to `return_to`: a plan or
    an order that named the offer."""
    base = reverse("admin:catalog_product_supplier_offer", kwargs={"item_id": offer_id})
    params = []
    if plan is not None:
        params.append(("plan", str(plan.pk)))
    if list_url:
        params.append(("next", list_url))
    if linked is not None:
        params.append(("linked", str(linked)))
    return with_return_to(_url(base, params), return_to)


def plan_offers_url(plan: Plan) -> str:
    """The offers list opened for one plan, where any of them is linked to it."""
    return _url(reverse("admin:catalog_product_supplier_offers"), [("plan", str(plan.pk))])


def _action_context(
    offer_id: int,
    links: list[dict[str, Any]],
    *,
    list_url: str,
    plan: Plan | None,
    is_listed: bool,
) -> dict[str, Any]:
    linked_here = plan is not None and any(link["plan_id"] == plan.pk for link in links)
    if linked_here and plan is not None:
        # The row names one plan: the one being supplied, not the first by name.
        links = sorted(links, key=lambda link: link["plan_id"] != plan.pk)
    return {
        "links": links,
        "first_link": links[0] if links else None,
        "more_links": max(0, len(links) - 1),
        "more_links_display": formatting.to_panel_digits(max(0, len(links) - 1)),
        "linked_here": linked_here,
        "is_listed": is_listed,
        # An offer the supplier took off its list cannot be bought, so it cannot be linked.
        "connects_directly": is_listed and plan is not None and not linked_here,
        "url": offer_url(offer_id, list_url=list_url, plan=plan),
    }


def _section_url(base_url: str, filters: OfferFilters, key: str) -> str:
    pairs = filters.params(without="section")
    return _url(
        base_url, pairs if key == filters.defaults["section"] else [*pairs, ("section", key)]
    )


def _section_board(
    base_url: str, filters: OfferFilters, section_counts: dict[str, int]
) -> list[dict[str, Any]]:
    """Every section that has an offer among these filters, with its count and its address."""
    chosen = filters.values["section"] or ("all" if filters.narrowed else "")
    cells = [
        {
            "key": "all",
            "label": _("همه"),
            "icon": "apps",
            "count": sum(section_counts.values()),
        },
        *(
            {
                "key": key,
                "label": label,
                **supplier_feed.section_picture(key),
                "count": section_counts.get(key, 0),
            }
            for key, label in supplier_feed.SECTION_LABELS.items()
            if section_counts.get(key, 0) or key == chosen
        ),
    ]
    return [
        {
            **cell,
            "href": _section_url(base_url, filters, cell["key"]),
            # What the script puts in the form, where a default stays empty.
            "value": "" if cell["key"] == filters.defaults["section"] else cell["key"],
            "active": cell["key"] == chosen,
        }
        for cell in cells
    ]


def _in_order(section_counts: dict[str, int]) -> list[str]:
    order = supplier_feed.SECTION_ORDER
    return sorted(section_counts, key=lambda key: order.get(key, len(order)))


def _section_groups(
    offers: list[dict[str, Any]],
    section_counts: dict[str, int],
    stock: dict[str, dict[str, Any]],
    *,
    base_url: str,
    filters: OfferFilters,
) -> list[dict[str, Any]]:
    """Every section among these offers, the ones without a name of their own last, with the
    offers this page shows of it and the way to the rest."""
    shown: dict[str, list[dict[str, Any]]] = {}
    for offer in offers:
        shown.setdefault(offer["section_key"], []).append(offer)
    groups = []
    for key in _in_order(section_counts):
        # A refresh can take a section's last offer away between the two counts.
        now_sold = stock.get(key, {})
        lowest = now_sold.get("lowest_usd")
        price = (
            supplier_feed.format_usd_display(supplier_feed._trim_decimal_str(lowest))
            if lowest is not None
            else ""
        )
        groups.append(
            {
                "key": key,
                "label": supplier_feed.section_label_for(key),
                **supplier_feed.section_picture(key),
                "count": section_counts[key],
                "in_stock": now_sold.get("in_stock", 0),
                "available": now_sold.get("available", 0),
                # Isolated, so a price keeps its own order inside a Persian sentence.
                "lowest": f"\u2066{price}\u2069" if price else "",
                "href": _section_url(base_url, filters, key),
                "offers": shown.get(key, []),
                "is_cut": section_counts[key] > len(shown.get(key, [])),
            }
        )
    return groups


def _closeness_groups(offers: list[dict[str, Any]], plan: Plan) -> list[dict[str, Any]]:
    """The offers found for a plan, which come closest first, under how close they are."""
    # The ranks of `plan_matching.closeness_to`: the whole name with its three steps of length,
    # then everything whose name is only close.
    same_name = (_("هم‌نام و هم‌مدت"), _("مدت نامشخص"), _("مدت دیگر"))
    labels = (*(same_name if plan.duration_days else (_("هم‌نام"),) * 3), _("نام دیگر"))
    return [
        {"key": f"closeness-{step}", "label": labels[step], "offers": list(members)}
        for step, members in groupby(offers, key=lambda offer: min(offer["closeness"], 3))
    ]


def _only_these(filters: OfferFilters, supplier_keys: list[str]) -> set[int] | None:
    """The offers of the filters that the database cannot answer by itself, None without any."""
    picked, length = filters.values.get("pick"), filters.values["length"]
    only = {int(pk) for pk in picked.split(",")} if picked else None
    if length != "all":
        found = plan_matching.offers_of_length(length, supplier_keys)
        only = only.intersection(found) if only is not None else set(found)
    return only


def build_offer_list(
    request: HttpRequest,
    *,
    base_url: str,
    filters: OfferFilters,
    rate: int | None,
    supplier: SupplierSnapshot | None = None,
    supplier_names: dict[str, str] | None = None,
    currencies: list[tuple[str, Any]] | None = None,
) -> dict[str, Any]:
    """The toolbar's choices and one page of offers, the same on both offer pages."""
    now = timezone.now()
    values = filters.values
    # One list of 4,000 offers opens with whichever section sells the most, so until something is
    # chosen it is divided by them, and one supplier's page until one section is. What is found
    # for a plan stays closest first.
    divided = filters.plan is None and (
        not filters.narrowed if supplier is None else values["section"] == "all"
    )
    section_counts: dict[str, int] = {}
    if filters.errors:
        offers_qs: Any = SupplierItem.objects.none()
    else:
        offers_qs, section_counts = supplier_feed.query_supplier_items(
            supplier_keys=[supplier.key] if supplier is not None else filters.suppliers or None,
            section=values["section"],
            q=values["q"],
            stock=values["stock"],
            warranty=values["warranty"],
            product_type=values["type"],
            currency=values.get("currency", "all"),
            min_usd=filters.min_usd,
            max_usd=filters.max_usd,
            fresh_only=values.get("fresh") == "1",
            linked=values["linked"],
            only=_only_these(
                filters, [supplier.key] if supplier is not None else filters.suppliers
            ),
            sort=values["sort"],
            group_by_section=divided,
            now=now,
            whole_words=filters.is_plan_search,
            closeness=plan_matching.closeness_to(filters.plan) if filters.plan else None,
        )
    # The text is read on the offer's own panel, one offer at a time.
    offers_qs = offers_qs.defer("description", "search_text")
    matched_count = sum(section_counts.values())
    # One section alone is a plain list with its pages.
    divided = divided and len(section_counts) > 1
    fits = matched_count <= PAGE_SIZE
    params = filters.params()
    list_url = _url(base_url, params)
    # On one supplier's page the sections open and close where they stand. The address says
    # which are open, so a reload and the way back from an offer find them as they were.
    folds = divided and supplier is not None
    open_keys: list[str] = []
    if folds:
        asked = request.GET.getlist(OPEN_PARAM)
        open_keys = _in_order(section_counts)
        if asked and "all" not in asked:
            open_keys = [key for key in open_keys if key in asked]
        elif not asked and matched_count > OPEN_AT_ONCE and not (fits and filters.narrowed):
            # The few offers a search leaves are its answer; else the first section shows how.
            open_keys = open_keys[:1]
        if asked:
            shown = ["all"] if "all" in asked else open_keys or [""]
            list_url = _url(base_url, [*params, *((OPEN_PARAM, key) for key in shown)])
    page_obj = None
    if not divided:
        page_obj = Paginator(offers_qs, PAGE_SIZE).get_page(request.GET.get("page"))
        matched_count = page_obj.paginator.count
        rows = list(page_obj.object_list)
    elif fits:
        rows = list(offers_qs)
    elif folds:
        # The other sections bring their rows when they are opened.
        rows = list(
            supplier_feed.first_of_each_section(
                offers_qs.filter(section_key__in=open_keys),
                min(PAGE_SIZE, OPEN_ROWS // max(len(open_keys), 1)),
            )
        )
    else:
        rows = list(supplier_feed.first_of_each_section(offers_qs, SECTION_ROWS))
    if page_obj is not None and page_obj.number > 1:
        list_url = _url(base_url, [*params, ("page", str(page_obj.number))])
    links = links_by_offer([row.pk for row in rows], rate=rate)

    def open_url(key: str) -> str:
        return _url(base_url, [*params, (OPEN_PARAM, key)])

    offers = []
    for row in rows:
        row_list = (
            list_url if not folds or row.section_key in open_keys else open_url(row.section_key)
        )
        name_differs = filters.plan is not None and plan_matching.names_differ(filters.plan, row)
        offer = decorate_offer(
            row,
            rate=rate,
            now=now,
            with_description=False,
            # What an offer of another name is, is what the reader asks first.
            names_section=name_differs,
        )
        offer["row_url"] = f"{row_list}#offer-{row.pk}"
        if supplier is None:
            offer["supplier_detail_url"] = with_return_to(
                offer["supplier_detail_url"], offer["row_url"]
            )
        offer["action"] = _action_context(
            row.pk,
            links.get(row.pk, []),
            list_url=row_list,
            plan=filters.plan,
            is_listed=row.is_active,
        )
        if filters.plan is not None:
            offer.update(row_margin(filters.plan, offer["estimated_toman"], links.get(row.pk, [])))
            if values["sort"] == "match":
                offer["closeness"] = row._closeness
            else:
                # In another order no heading says it, so each row does.
                offer["name_differs"] = name_differs
                offer["length_differs"] = plan_matching.lengths_differ(filters.plan, row)
        offers.append(offer)

    groups: list[dict[str, Any]] = []
    if divided:
        groups = _section_groups(
            offers,
            section_counts,
            supplier_feed.stock_by_section(offers_qs),
            base_url=base_url,
            filters=filters,
        )
        if folds:
            for group in groups:
                group["is_open"] = group["key"] in open_keys
                group["rows_url"] = "" if group["offers"] else open_url(group["key"])
    elif filters.plan is not None and values["sort"] == "match":
        groups = _closeness_groups(offers, filters.plan)

    options: dict[str, list[tuple[str, Any]]] = {
        "stock": list(supplier_admin.STOCK_FILTER_OPTIONS),
        "length": _length_options(),
        "warranty": _warranty_options(),
        "type": _type_options(supplier.key if supplier is not None else ""),
        "linked": list(LINK_FILTER_OPTIONS),
        "sort": [
            *([supplier_admin.MATCH_SORT_OPTION] if filters.plan is not None else []),
            *(
                supplier_admin.SORT_OPTIONS
                if supplier is not None
                else supplier_admin.OFFER_SORT_OPTIONS
            ),
        ],
        "currency": currencies or [],
        "section": list(supplier_feed.LEGACY_SECTION_LABELS.items()),
    }
    return {
        "base_url": base_url,
        "list_url": list_url,
        "clear_url": (
            with_return_to(
                _url(base_url, [("plan", str(filters.plan.pk)), ("q", "")]), filters.return_to
            )
            if filters.plan is not None
            else with_return_to(base_url, filters.return_to)
        ),
        "filters": values,
        "options": options,
        "sections": _section_board(base_url, filters, section_counts),
        "section_value": (
            "" if values["section"] == filters.defaults["section"] else values["section"]
        ),
        # Offers are put beside each other where they stand in one list, not chosen for a plan.
        "pick_params": (
            filters.params(without="pick")
            if supplier is None and filters.plan is None and not divided and not values["pick"]
            else None
        ),
        "extra_count": filters.active_extras,
        "chips": _chips(filters, base_url, options, supplier_names or {}),
        "errors": filters.errors,
        "narrowed": filters.narrowed,
        "offers": offers,
        "groups": groups,
        "folds": {"open_url": open_url("all"), "close_url": open_url("")} if folds else None,
        "page_obj": page_obj,
        "matched_count": matched_count,
        "shows_supplier": supplier is None,
        "plan": filters.plan,
        "return_to": filters.return_to,
    }


def plan_margin(plan: Plan, cost_toman: int | None) -> dict[str, int]:
    """What the plan's present price leaves over this cost, or nothing without a cost. A price of
    zero is a mistake in a list. ``own_price`` is the price before a cost has raised it, which the
    page starts from while a rate is typed, and ``raised_to`` the price this cost would raise the
    site's to, which stays when the offer is taken away again."""
    if not cost_toman:
        return {}
    price = pricing.effective_price(plan, cost=cost_toman)
    margin = int(price) - int(cost_toman)
    own = int(pricing.effective_price(plan, cost=0))
    found = {"margin": margin, "loss": max(0, -margin), "own_price": own}
    return {**found, "raised_to": int(price)} if price > plan.effective_price else found


def row_margin(plan: Plan, cost_toman: int | None, links: list[dict[str, Any]]) -> dict[str, Any]:
    """The profit a row shows for the plan in hand. An offer already linked to it says what the
    offer's page says: none for one that cannot supply it, an estimate for one that waits."""
    basis = next((link["profit_basis"] for link in links if link["plan_id"] == plan.pk), "")
    if basis == "none":
        return {"has_no_profit": True}
    return {**plan_margin(plan, cost_toman), "margin_is_estimate": basis == "estimate"}


def missing_cost_note(offer: dict[str, Any]) -> str:
    """Why an offer shows no toman cost and no profit, said once above its plans."""
    if offer["estimated_toman"]:
        return ""
    if not offer["usd_equivalent_price"]:
        return gettext("برای دیدن قیمت تأمین تومانی و سود، نرخ %(currency)s را ثبت کنید.") % {
            "currency": f"\u2068{offer['price_currency']}\u2069"
        }
    if offer["estimated_toman"] == 0:
        return gettext("قیمت این پیشنهاد در فهرست تأمین‌کننده صفر است.")
    return gettext("برای دیدن قیمت تأمین تومانی و سود، نرخ تتر را ثبت کنید.")


def _list_state(offer: dict[str, Any], now: datetime) -> str:
    """What a row says about its supplier's list: how old it is, or that it was not read."""
    freshness = offer["supplier_freshness"]
    if freshness == "stale":
        age = timesince(offer["supplier_fetched_at"], now, depth=1)
        return gettext("%(time)s پیش") % {"time": formatting.to_panel_digits(age)}
    if freshness == "unverified":
        return gettext("به‌روز نشد")
    return "" if freshness == "fresh" else gettext("دریافت‌نشده")


def decorate_offer(
    item: SupplierItem,
    *,
    rate: int | None,
    now: Any,
    with_description: bool,
    names_section: bool = True,
) -> dict[str, Any]:
    """One offer as the pages show it. A row under its section's name does not repeat it."""
    offer = supplier_admin._decorate_item(
        supplier_feed.serialize_supplier_item(
            item, rate_toman=rate, now=now, with_description=with_description
        )
    )
    offer["warranty_short"] = str(
        WARRANTY_SHORT_LABELS.get(offer["warranty_bucket"], WARRANTY_SHORT_LABELS["unknown"])
    )
    # Facts in the row's second line; the panel under it has the rest.
    offer["facts"] = [
        fact
        for fact in (
            offer["section_label"] if names_section else "",
            offer["product_type_label"],
        )
        if fact
    ]
    # Often the supplier's own Latin words, isolated so that «1 use» does not read «use 1».
    # «12M» of one supplier and «1 year» of another read the same, to be compared.
    length = supplier_feed._format_duration_human(
        plan_matching.offer_duration_days(item), item.duration_label
    )
    offer["length"] = f"\u2068{length}\u2069" if length else ""
    # A price in another currency is compared by its dollars.
    offer["also_usd"] = (
        offer["price_usd_display"]
        if item.price_currency not in supplier_feed.USD_EQUIVALENT_CURRENCIES
        else ""
    )
    offer["list_state"] = _list_state(offer, now)
    offer["is_listed"] = item.is_active
    offer["description"] = supplier_feed.readable_description(offer["description"])
    return offer


def plan_bar(plan: Plan | None, *, list_url: str = "") -> dict[str, Any] | None:
    """The plan being given a supplier, and the next one that has none.

    The list's own address says which page asked for the supplier, so the bar leads back
    there from the list and from one offer alike.
    """
    if plan is None:
        return None
    asked_from = safe_panel_path(dict(parse_qsl(urlsplit(list_url).query)).get(RETURN_PARAM))
    product_url = reverse("admin:catalog_product_change", args=[plan.product_id])
    unsupplied = plan_matching.unsupplied_after(plan)
    following = unsupplied.following
    links = list(
        plan.supplier_links.select_related("supplier_item__supplier")
        .defer("supplier_item__supplier__items", "supplier_item__supplier__avatar_data")
        .order_by("priority", "id")
    )
    return {
        "plan": plan,
        "product": plan.product,
        # Two offers of one supplier are one name in this line.
        "suppliers": list(dict.fromkeys(link.supplier_item.supplier.label for link in links)),
        "next_plan": following,
        "next_url": with_return_to(plan_offers_url(following), asked_from) if following else "",
        "remaining": unsupplied.remaining,
        "offered": unsupplied.offered,
        "done_url": asked_from or reverse("admin:catalog_product_supplier_offers"),
        "done_label": (
            gettext("بازگشت به %(place)s") % {"place": place_name(asked_from)}
            if asked_from
            else gettext("پایان انتخاب")
        ),
        "review_url": reverse(
            "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
        ),
        # Not beside «بازگشت به محصول»: that is the same page.
        "product_url": (
            ""
            if urlsplit(asked_from).path == product_url
            else with_return_to(product_url, list_url)
        ),
    }


def supplier_offers_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Every supplier's offers in one list, each ready to be linked to a plan."""
    supplier_admin._require_owner(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    # Read once: it also takes over a rate written by an older release.
    settings_row = supplier_feed.reconcile_legacy_rate_if_needed()
    rate = supplier_watch.usdt_rate_of(settings_row)
    supplier_feed.reconcile_legacy_snapshots_if_needed()

    now = timezone.now()
    suppliers = list(
        SupplierSnapshot.objects.only(
            "id", "key", "display_name", "handle", "fetched_at", "last_error_code", "sort_order"
        ).order_by("sort_order", "id")
    )
    names = {supplier.key: supplier.label for supplier in suppliers}
    currencies = _currency_options()
    filters = read_offer_filters(
        request,
        default_sort="cheapest_available",
        known_suppliers=set(names),
        currencies=currencies,
    )
    base_url = reverse("admin:catalog_product_supplier_offers")
    listing = build_offer_list(
        request,
        base_url=base_url,
        filters=filters,
        rate=rate,
        supplier_names=names,
        currencies=currencies,
    )
    listing["plan_bar"] = plan_bar(filters.plan, list_url=listing["list_url"])
    if wants_fragment(request):
        return fragment(request, "admin/catalog/_offer_list_fragment.html", listing)

    if request.GET.get("plan") and filters.plan is None:
        # An old address: without a word it looked like the offers for that plan.
        messages.warning(request, gettext("این پلن را پیدا نکردیم. شاید حذف شده باشد."))
    listing["selected_count"] = len(filters.suppliers)
    listing["supplier_choices"] = [
        {
            "key": supplier.key,
            "label": supplier.label,
            "search_blob": supplier_feed.fold_for_match(
                f"{supplier.label} {supplier.key} {supplier.handle}"
            ),
            "selected": supplier.key in filters.suppliers,
        }
        for supplier in suppliers
    ]
    active_jobs = supplier_admin._active_jobs_by_supplier()
    status_url, batch_summary = supplier_admin._status_url_and_batch(request)
    running = bool(active_jobs) or bool(
        batch_summary and batch_summary["queued"] + batch_summary["running"] > 0
    )
    freshness = supplier_watch.count_list_freshness(suppliers, now=now)
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("همه‌ی پیشنهادها"),
        **listing,
        "total_items": (
            SupplierItem.objects.filter(is_active=True).count()
            if listing["narrowed"]
            else listing["matched_count"]
        ),
        "supplier_count": len(suppliers),
        "stale_count": freshness.behind,
        "stale_url": freshness.url,
        "refresh_all_url": reverse("admin:catalog_product_supplier_refresh_all"),
        # Without the ones deleted in the panel, by the settings row this page has read.
        "configured_count": len(
            supplier_feed.configured_connections().keys() - (settings_row.removed_suppliers or {})
        ),
        "has_active_jobs": running,
        **supplier_admin.refresh_program(request),
        "status_url": status_url,
        "batch_summary": batch_summary,
        **rate_context(settings_row, next_url=listing["list_url"], request=request),
        "supplier_i18n": supplier_admin._rate_i18n_payload(),
    }
    return supplier_admin._private(render(request, "admin/catalog/supplier_offers.html", context))


# Where a rate that was refused waits for the page that opens its box again.
REFUSED_RATE = "refused_usdt_rate"
RATE_IS_OLD_AFTER = timedelta(days=1)
OTHER_CURRENCIES = {"RUB": _("روبل"), "VND": _("دونگ")}


def other_rate_fields() -> dict[str, str]:
    """The boxes for the currencies some offers are priced in beside the dollar, with their
    names. The Tether rate alone gives those offers no price in toman."""
    return {
        f"rate_{code}": str(OTHER_CURRENCIES.get(code, code))
        for code in supplier_feed.foreign_currencies()
    }


def saved_rates(row: SupplierSettings) -> dict[str, str]:
    """The stored rates as the shared box shows them, by the name of the field."""
    rate = supplier_watch.usdt_rate_of(row)
    others = supplier_feed.currency_rates(row)
    return {
        "usdt_rate": f"{rate:,}" if rate is not None else "",
        **{f"rate_{code}": f"{value:f}" for code, value in others.items()},
    }


def rate_context(row: SupplierSettings, *, next_url: str, request: HttpRequest) -> dict[str, Any]:
    """What the small rate control needs on every supply page. A rate that was just refused
    comes back in its open box, with the reason under it."""
    refused = request.session.pop(REFUSED_RATE, None) or {}
    typed, errors = refused.get("typed", {}), refused.get("errors", {})
    saved = saved_rates(row)
    set_at, now = row.usdt_rate_at, timezone.now()
    return {
        "saved_rate": supplier_watch.usdt_rate_of(row),
        "rate_url": reverse("admin:catalog_product_supplier_rate"),
        "rate_next": next_url,
        "rate_input_value": typed.get("usdt_rate", saved["usdt_rate"]),
        "rate_shown": saved["usdt_rate"],
        "rate_error": errors.get("usdt_rate", ""),
        "rate_refused": bool(errors),
        # Pressing save again on these very numbers is the answer to the question about them.
        "rates_to_confirm": refused.get("confirm", {}),
        # Every cost follows this number, and nothing but the operator keeps it up to date.
        "rate_age": (
            gettext("%(time)s پیش")
            % {"time": formatting.to_panel_digits(timesince(set_at, now, depth=1))}
            if set_at is not None and now - set_at > RATE_IS_OLD_AFTER
            else ""
        ),
        "other_rates": [
            {
                "name": name,
                "currency": currency,
                "value": typed.get(name, saved.get(name, "")),
                "shown": saved.get(name, ""),
                "error": errors.get(name, ""),
            }
            for name, currency in other_rate_fields().items()
        ],
    }


def _plan_source(supply: supplier_watch.PlanSupplySummary, item: SupplierItem) -> tuple[str, str]:
    """Where a plan is sold from now, with its tone, where the state of this offer's own link
    does not say it: another supplier is in use, or the sale has stopped."""
    if supply.is_stopped:
        state = supplier_watch.plan_state(supply)
        return str(state.label), state.tone
    current = supply.current_eval
    if current is None or not supply.is_decided:
        return "", ""
    if current.item.pk != item.pk:
        return (
            gettext("این پلن را الان از %(supplier)s می‌خرید")
            % {"supplier": f"\u2068{current.supplier.label}\u2069"}
        ), ""
    if supply.supply_state == supplier_watch.FROM_A_BACKUP:
        return gettext("پیشنهاد فعلی همین پلن"), ""
    return "", ""


def _link_cards(
    item: SupplierItem,
    *,
    cost_toman: int | None,
    rate: int | None,
    list_url: str,
    here_url: str,
    plan: Plan | None,
    just_linked: int | None,
) -> list[dict[str, Any]]:
    """Every plan of this offer, the one being worked on first."""
    row_url = f"{list_url}#offer-{item.pk}" if list_url else here_url
    checked = [
        (ev.link, ev, supply)
        for supply in _supplied_from([item.pk], rate=rate)
        for ev in supply.link_evals
        if ev.item.pk == item.pk
    ]
    checked.sort(
        key=lambda one: (
            one[0].pk != just_linked,
            plan is None or one[0].plan_id != plan.pk,
            -one[0].pk,
        )
    )
    cards: list[dict[str, Any]] = []
    for link, usability, supply in checked:
        state = supply.state_of(usability)
        basis = supplier_watch.profit_basis(usability)
        comparison = usability.comparison
        source, source_tone = _plan_source(supply, item)
        product_url = reverse("admin:catalog_product_change", args=[link.plan.product_id])
        review_url = reverse(
            "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": link.plan_id}
        )
        cards.append(
            {
                "link": link,
                "plan": link.plan,
                "product": link.plan.product,
                "is_primary": supply.link_evals[0] is usability,
                "is_first": not cards,
                # Only what differs waits for a word. A text that changed can be marked as read.
                "waits": state.key == "unverified",
                "text_changed": state.key == "drifted",
                "needs_another": state.needs_another_offer,
                "source": source,
                "source_tone": source_tone,
                "price": link.plan.effective_price,
                # This offer's own cost, whichever supplier is in use. One that cannot supply the
                # plan has no profit, and one that waits for a word only an estimate.
                **({} if basis == "none" else plan_margin(link.plan, cost_toman)),
                "has_no_profit": basis == "none",
                "margin_is_estimate": basis == "estimate",
                "state_label": str(state.label),
                "tone": state.tone,
                "rows": comparison.rows,
                # That the offer left the supplier's list is said once, above every plan of it.
                "problems": [
                    message for code, message in comparison.hard_issues if code != "offer_inactive"
                ],
                "differences": [message for _code, message in comparison.differences],
                "warnings": [message for _code, message in comparison.warnings],
                "offer_fingerprint": supplier_watch.compute_offer_fingerprint(item),
                "promise_fingerprint": supplier_watch.compute_promise_fingerprint(link, link.plan),
                "product_url": with_return_to(product_url, row_url),
                "review_url": with_return_to(review_url, row_url),
                # Another offer for the same plan, unless its list is already on screen.
                "others_url": (
                    ""
                    if plan is not None and plan.pk == link.plan_id
                    else with_return_to(plan_offers_url(link.plan), row_url)
                ),
                "primary_url": reverse(
                    "admin:catalog_product_supplier_watch_link_primary", kwargs={"link_id": link.pk}
                ),
                "verify_url": reverse(
                    "admin:catalog_product_supplier_watch_link_verify", kwargs={"link_id": link.pk}
                ),
                "remove_url": reverse(
                    "admin:catalog_product_supplier_watch_link_remove", kwargs={"link_id": link.pk}
                ),
            }
        )
    return cards


def render_offer(
    request: HttpRequest,
    item: SupplierItem,
    *,
    admin_instance: Any,
    list_url: str = "",
    plan: Plan | None = None,
    just_linked: int | None = None,
    notice: str = "",
    tone: str = "done",
    error: str = "",
) -> HttpResponse:
    """One offer with its plans: a row's panel for the script, or a page of its own."""
    now = timezone.now()
    # The list is the way back where there is one; a plan or an order that named this offer
    # says so itself.
    return_to = "" if list_url else read_return_to(request)
    here_url = offer_url(item.pk, list_url=list_url, plan=plan, return_to=return_to)
    rate = supplier_feed.get_shared_usdt_rate()
    offer = decorate_offer(item, rate=rate, now=now, with_description=True)
    offer["supplier_detail_url"] = with_return_to(offer["supplier_detail_url"], here_url)
    row_url = f"{list_url}#offer-{item.pk}" if list_url else here_url
    offer["history_url"] = with_return_to(offer["history_url"], row_url)
    cards = _link_cards(
        item,
        cost_toman=offer["estimated_toman"],
        rate=rate,
        list_url=list_url,
        here_url=here_url,
        plan=plan,
        just_linked=just_linked,
    )
    links = links_by_offer([item.pk], rate=rate)[item.pk]
    action = _action_context(item.pk, links, list_url=list_url, plan=plan, is_listed=item.is_active)
    if plan is not None:
        offer.update(row_margin(plan, offer["estimated_toman"], links))
    query = supplier_feed.clamp_search_query(request.GET.get("plan_q", ""))
    asked = request.GET.get("add") == "1" or bool(query)
    # With a plan in hand the answer is one button; the search stays one press away.
    offers_plan = action["connects_directly"] and not asked
    choosing = item.is_active and (asked or (not cards and not offers_plan))
    base = reverse("admin:catalog_product_supplier_offers")
    found = (
        plan_matching.product_choices(
            item, query=query, linked_plan_ids={card["plan"].pk for card in cards}
        )
        if choosing
        else plan_matching.FoundProducts([], is_exact=True)
    )
    context: dict[str, Any] = {
        "offer": offer,
        "item": item,
        "cards": cards,
        # The plan the next steps are about, unless this offer is about to get another one.
        "lead": cards[0] if cards and not choosing and not offers_plan else None,
        "choosing": choosing,
        "offers_plan": offers_plan,
        "plan_q": query,
        "choices": found.products,
        "found_exactly": found.is_exact,
        "length_differs": plan is not None and plan_matching.lengths_differ(plan, item),
        "name_differs": plan is not None and plan_matching.names_differ(plan, item),
        # Only a row of the list has a next one to go to.
        "in_row": wants_fragment(request),
        "plan_bar": plan_bar(plan, list_url=list_url),
        "cost_note": missing_cost_note(offer) if cards or offers_plan else "",
        "here_url": here_url,
        "add_url": f"{here_url}{'&' if '?' in here_url else '?'}add=1",
        "list_url": list_url or base,
        "return_to": return_to,
        "back_url": row_url if list_url else return_to or base,
        "back_label": gettext("بازگشت به %(place)s")
        % {"place": place_name(list_url or return_to or base)},
        "add_product_url": with_return_to(reverse("admin:catalog_product_add"), row_url),
        "link_create_url": reverse("admin:catalog_product_supplier_watch_link_create"),
        "action": action,
        "notice": notice,
        "tone": tone,
        "error": error,
    }
    if wants_fragment(request):
        return fragment(request, "admin/catalog/_offer_panel.html", context)
    return supplier_admin._private(
        render(
            request,
            "admin/catalog/supplier_offer.html",
            {
                **admin_instance.admin_site.each_context(request),
                "opts": admin_instance.opts,
                # Isolated, so a Latin name keeps its own order in the Persian heading.
                "title": f"\u2068{item.name}\u2069",
                **context,
                "supplier_i18n": supplier_admin._rate_i18n_payload(),
            },
        )
    )


def offer_queryset() -> Any:
    return SupplierItem.objects.select_related("supplier").defer(
        *supplier_feed._DEFERRED_SUPPLIER_COLS_FOR_ITEMS
    )


def supplier_offer_view(admin_instance: Any, request: HttpRequest, *, item_id: int) -> HttpResponse:
    """One offer: its text, the plans it supplies, and the search that adds another."""
    supplier_admin._require_owner(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    item = offer_queryset().filter(pk=item_id).first()
    if item is None:
        raise Http404
    plan_id = digits_id(request.GET.get("plan"))
    return render_offer(
        request,
        item,
        admin_instance=admin_instance,
        list_url=supplier_admin._safe_return_url(request.GET.get("next", ""), fallback=""),
        plan=(
            Plan.objects.select_related("product").filter(pk=plan_id).first()
            if plan_id is not None
            else None
        ),
        just_linked=digits_id(request.GET.get("linked")),
    )
