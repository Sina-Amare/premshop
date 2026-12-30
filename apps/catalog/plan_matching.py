"""Which shop plans an offer could supply, and which plan still has no supplier.

Suggestions only order a list the operator reads. Nothing here links, prices or
publishes anything, so a wrong guess costs one line on a screen.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Any

from django.db.models import Count, Exists, OuterRef, Q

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
# credits («10M tokens»), a length is read only when no warranty follows it, and «6-7 days» is
# no one length.
_MONTHS = re.compile(
    r"(?<![\w.])(?<!\d-)(\d{1,2}|\d{3}(?=\s*months))[\s-]*(?:months?|mth|mon|mo|m|tháng)\b"
    r"(?!\s*(?:tokens?|credits?|requests?|warranty))",
    re.IGNORECASE,
)
_YEARS = re.compile(
    r"(?<![\w.])(?<!\d-)(\d)[\s-]*(?:years?|yrs?|y|năm)\b(?!\s*warranty)", re.IGNORECASE
)
_DAYS = re.compile(
    r"(?<![\w.])(?<!\d-)(\d{1,3})[\s-]*(?:days?|d|ngày)\b(?!\s*(?:warranty|activation|w\b))",
    re.IGNORECASE,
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
    # an offer of the other kind has to be confirmed for it.
    delivery_label: str
    plans: tuple[PlanChoice, ...]


@dataclass(frozen=True)
class FoundProducts:
    products: list[ProductChoice]
    # False when no product carries the searched name, so what is listed is only close to it.
    is_exact: bool


# The same few thousand offer names are read for every plan, and splitting them is most of the
# work.
@lru_cache(maxsize=16384)
def _words(text: str) -> tuple[str, ...]:
    return tuple(_WORDS.findall(normalize_for_search(text)))


def is_same_length(days: int, other: int) -> bool:
    """Whether two lengths are one length written two ways: a month is 28 to 31 days and a
    year 360 to 366, while 7 and 10 days are two lengths."""
    return abs(days - other) <= max(1, min(7, max(days, other) // 10))


def _days_in(text: str) -> int | None:
    if match := _YEARS.search(text):
        return int(match[1]) * 365 or None
    if match := _MONTHS.search(text):
        years, months = divmod(int(match[1]), 12)
        return years * 365 + months * 30 or None
    if match := _DAYS.search(text):
        return int(match[1]) or None
    return None


def offer_duration_days(item: Any) -> int | None:
    """The offer's length in days: what its name says, else the supplier's own fields. Three
    offers of four have it in their name alone, and where the two disagree the field is the
    wrong one («500M tokens» sent as 500 months)."""
    return _days_in(item.name) or item.duration_days or _days_in(item.duration_label)


# The lengths that are sold most, each with its first and last day.
LENGTH_STEPS: tuple[tuple[str, int, int], ...] = (
    ("under_month", 1, 27),
    ("month", 28, 45),
    ("months_3", 85, 95),
    ("months_6", 175, 186),
    ("year", 360, 370),
    ("over_year", 371, 10**9),
)


def length_step(item: Any) -> str:
    """Which length of the offers' filter an offer has: a step, «other» or «unknown»."""
    if item.duration_label.strip().lower() in supplier_feed.ENDLESS_LABELS:
        return "over_year"
    days = offer_duration_days(item)
    if days is None:
        return "unknown"
    return next((key for key, first, last in LENGTH_STEPS if first <= days <= last), "other")


def offers_of_length(step: str, supplier_keys: list[str] | None = None) -> list[int]:
    """The listed offers of one length. It is read out of names, so the database cannot tell."""
    offers = SupplierItem.objects.filter(is_active=True)
    if supplier_keys:
        offers = offers.filter(supplier__key__in=supplier_keys)
    return [
        item.pk
        for item in offers.values_list("pk", "name", "duration_days", "duration_label", named=True)
        if length_step(item) == step
    ]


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


def _offer_scores(products: list[tuple[int, str, str]], item: SupplierItem) -> dict[int, float]:
    """The same for an offer, whose name can leave the product out: «Individual 12M» is
    Spotify only because its supplier keeps it under «Spotify»."""
    return _scores(products, item.name) or _scores(products, item.upstream_category)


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
                    days and plan.duration_days and is_same_length(plan.duration_days, days)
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
) -> FoundProducts:
    """Products to link this offer to: the search's answer, or the most similar names."""
    linked = linked_plan_ids or set()
    if query.strip():
        found = list(Product.objects.search(query)[:SEARCH_LIMIT])
        asked = _words(query)
        names = {
            product.pk: normalize_for_search(f"{product.name} {product.aliases}")
            for product in found
        }
        holds = {pk: all(word in name for word in asked) for pk, name in names.items()}
        # «plex» is inside «Perplexity» too, but Plex is what was asked for.
        spelled_out = {pk: set(asked) <= set(_words(name)) for pk, name in names.items()}
        found.sort(key=lambda product: (not spelled_out[product.pk], not holds[product.pk]))
        return FoundProducts(_choices(item, found, linked), any(holds.values()))
    products = list(Product.objects.values_list("id", "name", "aliases"))
    names = {pk: name for pk, name, _aliases in products}
    scores = _offer_scores(products, item)
    best = sorted(scores, key=lambda pk: (-scores[pk], names[pk], pk))[:SUGGESTION_LIMIT]
    chosen = Product.objects.only("id", "name", "status", "delivery_type").in_bulk(best)
    return FoundProducts(_choices(item, [chosen[pk] for pk in best if pk in chosen], linked), True)


def _first_word(name: str) -> str:
    """The first word long enough to be a brand."""
    return next((word for word in name.split() if len(word) >= MIN_QUERY_WORD), "")


def default_offer_query(product: Product) -> str:
    """What to search the offers for when a plan needs a supplier.

    Suppliers name one product many ways, so a full name that no offer carries falls back to
    its first real word: «Dropbox Plus» finds nothing where «Dropbox» does. That word has to
    open some offer's name or category, as a brand does: «After» of «After Effects» is read
    inside a thousand offers and names none. Only whole words count: a shop that needs «Plex»
    has no use for seventeen offers of «Perplexity»."""
    name = supplier_feed.clamp_search_query(product.name)
    first = _first_word(name)
    offers = SupplierItem.objects.filter(is_active=True).values_list("name", "upstream_category")
    asked = set(_words(name))
    if any(
        asked <= set(_words(f"{own_name} {category}"))
        for own_name, category in offers.filter(supplier_feed.whole_words_q(name))
    ):
        return name
    brand = _words(first)
    if brand and any(
        brand in (_words(own_name)[: len(brand)], _words(category)[: len(brand)])
        for own_name, category in offers.filter(supplier_feed.whole_words_q(first))
    ):
        return first
    return name


def lengths_differ(plan: Plan, item: SupplierItem) -> bool:
    """Whether both lengths are known and are not the same one."""
    days = offer_duration_days(item)
    return bool(days and plan.duration_days and not is_same_length(plan.duration_days, days))


def names_differ(plan: Plan, item: SupplierItem) -> bool:
    """Whether neither the offer's name nor its category says the plan's product: it was
    found by a word in its description, where «works with PayPal» is not an offer of PayPal."""
    product = plan.product
    return not _offer_scores([(product.pk, product.name, product.aliases)], item)


def closeness_to(plan: Plan) -> Callable[[SupplierItem], int]:
    """How far an offer is from a plan, by its name first and its length second.

    Zero is the plan's own name and length. Price has no part in it: the cheapest «Adobe» is
    not a cheap «Adobe Creative Cloud»."""
    product = plan.product

    def rank(item: SupplierItem) -> int:
        score = _offer_scores([(product.pk, product.name, product.aliases)], item).get(
            product.pk, 0.0
        )
        # Ten steps of the name, and three of the length inside each: same, not said, different.
        missing = 0 if score >= 1 else max(1, round((1 - score) * 10))
        if lengths_differ(plan, item):
            length = 2
        else:
            length = 1 if plan.duration_days and offer_duration_days(item) is None else 0
        return missing * 3 + length

    return rank


def plans_without_supplier() -> Any:
    return Plan.objects.filter(supplier_links__isnull=True)


def was_sold() -> Exists:
    """Of a product: an order holds one of its plans."""
    return Exists(Plan.objects.filter(product=OuterRef("pk"), orderitem__isnull=False))


def plans_in_use() -> Any:
    """Every plan but the retired ones. What was sold is never deleted: its plan is switched off,
    or its product goes back to a draft or is called unavailable."""
    return Plan.objects.filter(is_available=True).exclude(
        Q(product__status=Product.Status.UNAVAILABLE)
        | Q(product__in=Product.objects.filter(was_sold(), status=Product.Status.DRAFT))
    )


def products_on_offer(names: dict[int, str]) -> set[int]:
    """Which of these products some listed offer names, by the rule of `default_offer_query`.

    Hundreds of products are asked at once, so the offers are read a single time and kept as
    words: asking the database for each product would be a search of its own."""
    asked = {pk: set(_words(supplier_feed.clamp_search_query(name))) for pk, name in names.items()}
    brands = {
        pk: _words(_first_word(supplier_feed.clamp_search_query(name)))
        for pk, name in names.items()
    }
    # Only the words of these products are worth keeping from thousands of offers.
    carriers: dict[str, set[int]] = {word: set() for words in asked.values() for word in words}
    lengths = {len(brand) for brand in brands.values() if brand}
    openings: set[tuple[str, ...]] = set()
    offers = SupplierItem.objects.filter(is_active=True).values_list("name", "upstream_category")
    for number, texts in enumerate(set(offers)):
        for words in map(_words, texts):
            openings.update(words[:length] for length in lengths)
            for word in carriers.keys() & words:
                carriers[word].add(number)
    return {
        pk
        for pk in names
        if brands[pk] in openings
        or (asked[pk] and set[int].intersection(*(carriers[word] for word in asked[pk])))
    }


@dataclass(frozen=True)
class Unsupplied:
    """What is left to do after one plan: the plans that still have no supplier."""

    following: Plan | None
    remaining: int
    # How many of them some offer names. The others wait for a supplier who sells them.
    offered: int


def unsupplied_after(after: Plan | None = None, *, among: Any = None) -> Unsupplied:
    """The next plan to give a supplier, in the list's own order and starting over at its end.

    A plan nobody offers has nothing to connect, so one that has an offer comes before it."""
    waiting = Q(pk__in=plans_without_supplier().values("pk"))
    if among is not None:
        waiting &= Q(pk__in=among.values("pk"))
    queue = list(
        Plan.objects.filter(waiting | Q(pk=after.pk) if after else waiting)
        .order_by("product__name", "product_id", "sort_order", "id")
        .values_list("pk", "product_id", "product__name")
    )
    if after:
        here = next(place for place, row in enumerate(queue) if row[0] == after.pk)
        queue = queue[here + 1 :] + queue[:here]
    if not queue:
        return Unsupplied(None, 0, 0)
    on_offer = products_on_offer({product_id: name for _pk, product_id, name in queue})
    offered = [pk for pk, product_id, _name in queue if product_id in on_offer]
    following = Plan.objects.select_related("product").get(pk=(offered or [queue[0][0]])[0])
    return Unsupplied(following, remaining=len(queue), offered=len(offered))


def next_plan_without_supplier(after: Plan | None = None) -> Plan | None:
    return unsupplied_after(after).following


__all__ = [
    "FoundProducts",
    "PlanChoice",
    "ProductChoice",
    "Unsupplied",
    "closeness_to",
    "default_offer_query",
    "is_same_length",
    "length_step",
    "lengths_differ",
    "names_differ",
    "next_plan_without_supplier",
    "offer_duration_days",
    "offers_of_length",
    "plans_without_supplier",
    "product_choices",
    "products_on_offer",
    "unsupplied_after",
]
