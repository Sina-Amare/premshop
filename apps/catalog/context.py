"""Departments used by the storefront header."""

from collections.abc import Sequence

from django.contrib.postgres.aggregates import ArrayAgg
from django.http import HttpRequest
from django.utils.functional import SimpleLazyObject

from apps.catalog.models import Category, Product, category_product_count


def directory(categories: Sequence[Category]) -> list[dict[str, object]]:
    """Every department with its public products by name: the header's «همه‌ی محصولات»
    menu, so a visitor sees what the shop sells by its logos without searching."""
    # shortcut: lists every public product, right for tens; past a few hundred, list departments,
    # their categories and a few brands each, and leave the full lists to the category pages.
    # One query on every storefront page: the extra departments come aggregated, not prefetched.
    products = sorted(
        Product.objects.public()
        .only("name", "slug", "image", "category_id")
        .annotate(extra_homes=ArrayAgg("additional_categories")),
        key=lambda product: product.name.casefold(),
    )
    groups: dict[int, list[Product]] = {category.pk: [] for category in categories}
    for product in products:
        # A product with no extra department aggregates to [None].
        homes = {product.category_id, *filter(None, product.extra_homes)}
        for pk in homes & groups.keys():
            groups[pk].append(product)
    return [
        {"category": category, "products": groups[category.pk]}
        for category in categories
        if groups[category.pk]
    ]


def navigation(request: HttpRequest) -> dict[str, object]:
    try:
        categories = list(
            Category.objects.annotate(product_count=category_product_count(public_only=True))
            .filter(product_count__gt=0)
            .order_by("sort_order", "name")
        )
    except Exception:  # noqa: BLE001 — navigation must not break an error page.
        categories = []

    def menu() -> list[dict[str, object]]:
        try:
            return directory(categories) if categories else []
        except Exception:  # noqa: BLE001 — nor may the menu built from it.
            return []

    # Lazy: built once, and only by a page whose header renders the menu.
    return {"nav_categories": categories, "nav_directory": SimpleLazyObject(menu)}
