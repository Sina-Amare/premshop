"""Which shop plans an offer could supply, and which plan still has no supplier.

Suggestions only order a list the operator reads. Nothing here links, prices or
publishes anything, so a wrong guess costs one line on a screen.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.db.models import Count, Q

from apps.catalog import supplier_feed
from apps.catalog.models import Plan, Product, SupplierItem
from apps.catalog.search import normalize_for_search

SUGGESTION_LIMIT = 6
SEARCH_LIMIT = 20
# A product is similar when the offer names its first word, the brand: «Business» or
# «Gift Card» alone must not bring every product that ends in it.
MIN_QUERY_WORD = 3

_ALIAS_BREAK = re.compile(r"[،,\n]")
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)
# «1M (1DW)», «12 months», «1 tháng», «3 Năm». The unit is not a count of tokens or
# credits («10M tokens»), and days are read only when no warranty follows them.
_MONTHS = re.compile(
    r"(?<![\w.])(\d{1,2})\s*(?:months?|mth|mon|mo|m|tháng)\b(?!\s*(?:tokens?|credits?|requests?))",
    re.IGNORECASE,
)
_YEARS = re.compile(r"(?<![\w.])(\d)\s*(?:years?|yrs?|y|năm)\b", re.IGNORECASE)
_DAYS = re.compile(
    r"(?<![\w.])(\d{1,3})\s*(?:days?|d|ngày)\b(?!\s*(?:warranty|activation|w\b))", re.IGNORECASE
)


@dataclass(frozen=True)
class PlanChoice:
    id: int
    title: str
    sale_price: Decimal
    supplier_count: int
    same_duration: bool
    linked_here: bool


@dataclass(frozen=True)
class ProductChoice:
    id: int
    name: str
    status: str
    status_label: str
    # Two products can share a name; how each is delivered is what tells them apart, and
    # an offer of the other kind cannot be confirmed for it later.
    delivery_label: str
    plans: tuple[PlanChoice, ...]


def _words(text: str) -> list[str]:
    return _WORDS.findall(normalize_for_search(text))


def offer_duration_days(item: SupplierItem) -> int | None:
    """The offer's length in days: the supplier's own field, else what its name says."""
    if item.duration_days:
        return item.duration_days
    name = item.name
    if match := _YEARS.search(name):
        return int(match[1]) * 365 or None
    if match := _MONTHS.search(name):
        months = int(match[1])
        return 365 if months == 12 else months * 30 or None
    if match := _DAYS.search(name):
        return int(match[1]) or None
    return None


def _scores(products: list[tuple[int, str, str]], offer_name: str) -> dict[int, float]:
    """How much of each product's name the offer's name holds, rare words weighing more.

    Each product is its id, its name and its other search names, where the operator has
    already written how else the product is called («gpt», «codex»)."""
    offer_words = set(_words(offer_name))
    joined = "".join(_words(offer_name))

    def is_named(word: str) -> bool:
        # «CHAT GPT» and «ChatGPT» are one name; a short word never matches inside another.
        return word in offer_words or (len(word) >= 5 and word in joined)

    words = {pk: list(dict.fromkeys(_words(name))) for pk, name, _aliases in products}
    frequency = Counter(word for own in words.values() for word in own)
    scores: dict[int, float] = {}
    for pk, _name, aliases in products:
        own = words[pk]
        if not own:
            continue
        spellings = [_words(alias) for alias in _ALIAS_BREAK.split(aliases)]
        brand_named = is_named(own[0]) or any(
            offer_words.issuperset(spelling) for spelling in spellings if len("".join(spelling)) > 2
        )
        if not brand_named:
            continue
        weights = {word: 1 / frequency[word] for word in own}
        matched = sum(
            weight for word, weight in weights.items() if word == own[0] or is_named(word)
        )
        scores[pk] = matched / sum(weights.values())
    return scores


def _choices(
    item: SupplierItem, products: list[Product], linked_plan_ids: set[int]
) -> list[ProductChoice]:
    days = offer_duration_days(item)
    plans: dict[int, list[PlanChoice]] = {}
    rows = (
        Plan.objects.filter(product_id__in=[product.pk for product in products])
        .annotate(supplier_count=Count("supplier_links"))
        .order_by("sort_order", "id")
        .only("id", "title", "sale_price", "duration_days", "product_id")
    )
    for plan in rows:
        plans.setdefault(plan.product_id, []).append(
            PlanChoice(
                id=plan.pk,
                title=plan.title,
                sale_price=plan.sale_price,
                supplier_count=plan.supplier_count,
                same_duration=bool(
                    days and plan.duration_days and abs(plan.duration_days - days) <= 3
                ),
                linked_here=plan.pk in linked_plan_ids,
            )
        )
    return [
        ProductChoice(
            id=product.pk,
            name=product.name,
            status=product.status,
            status_label=product.get_status_display(),
            delivery_label=product.get_delivery_type_display(),
            plans=tuple(plans.get(product.pk, ())),
        )
        for product in products
    ]


def product_choices(
    item: SupplierItem, *, query: str = "", linked_plan_ids: set[int] | None = None
) -> list[ProductChoice]:
    """Products to link this offer to: the search's answer, or the most similar names."""
    linked = linked_plan_ids or set()
    if query.strip():
        found = list(Product.objects.search(query)[:SEARCH_LIMIT])
        return _choices(item, found, linked)
    products = list(Product.objects.values_list("id", "name", "aliases"))
    names = {pk: name for pk, name, _aliases in products}
    scores = _scores(products, item.name)
    best = sorted(scores, key=lambda pk: (-scores[pk], names[pk], pk))[:SUGGESTION_LIMIT]
    chosen = Product.objects.only("id", "name", "status", "delivery_type").in_bulk(best)
    return _choices(item, [chosen[pk] for pk in best if pk in chosen], linked)


def default_offer_query(product: Product) -> str:
    """What to search the offers for when a plan needs a supplier.

    Suppliers name one product many ways, so a full name with no offer falls back to
    its first real word: «Dropbox Plus» finds nothing where «Dropbox» does."""
    name = supplier_feed.clamp_search_query(product.name)
    first = next((word for word in name.split() if len(word) >= MIN_QUERY_WORD), "")
    offers = SupplierItem.objects.filter(is_active=True)
    for candidate in dict.fromkeys([name, first]):
        if (
            candidate
            and offers.filter(
                search_text__contains=supplier_feed.fold_for_match(candidate)
            ).exists()
        ):
            return candidate
    return name


def plans_without_supplier() -> Any:
    return Plan.objects.filter(supplier_links__isnull=True)


def next_plan_without_supplier(after: Plan | None = None) -> Plan | None:
    """The next plan with no supplier in the list's own order, starting over at its end."""
    queue = (
        plans_without_supplier()
        .select_related("product")
        .order_by("product__name", "product_id", "sort_order", "id")
    )
    if after is None:
        return queue.first()
    queue = queue.exclude(pk=after.pk)
    current = {
        "name": after.product.name,
        "product": after.product_id,
        "order": after.sort_order,
        "pk": after.pk,
    }
    later = queue.filter(
        Q(product__name__gt=current["name"])
        | Q(product__name=current["name"], product_id__gt=current["product"])
        | Q(product_id=current["product"], sort_order__gt=current["order"])
        | Q(product_id=current["product"], sort_order=current["order"], pk__gt=current["pk"])
    )
    return later.first() or queue.first()


__all__ = [
    "PlanChoice",
    "ProductChoice",
    "default_offer_query",
    "next_plan_without_supplier",
    "offer_duration_days",
    "plans_without_supplier",
    "product_choices",
]
