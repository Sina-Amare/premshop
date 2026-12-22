"""Departments used by the storefront header."""

from collections.abc import Sequence
from typing import Any

from django.contrib.postgres.aggregates import ArrayAgg
from django.http import HttpRequest
from django.utils.functional import SimpleLazyObject

from apps.catalog.models import Category, Product, category_product_count

DIRECTORY_SIZE = 12


def directory(categories: Sequence[Category]) -> list[dict[str, object]]:
    """Every department with up to twelve of its public products by name: the header's
    «همه‌ی محصولات» menu, so a visitor sees what the shop sells by its logos without
    searching. The department's page lists the rest."""
    # shortcut: reads every public product's name and logo to pick twelve a department, cheap
    # for a few thousand; past that, rank them in SQL, and by sales once there are enough.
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
        {"category": category, "products": groups[category.pk][:DIRECTORY_SIZE]}
        for category in categories
        if groups[category.pk]
    ]


def navigation(request: HttpRequest) -> dict[str, object]:
    def departments() -> list[Category]:
        try:
            return list(
                Category.objects.annotate(product_count=category_product_count(public_only=True))
                .filter(product_count__gt=0)
                .order_by("sort_order", "name")
            )
        except Exception:  # noqa: BLE001 — navigation must not break an error page.
            return []

    def menu() -> list[dict[str, object]]:
        try:
            return directory(categories) if categories else []
        except Exception:  # noqa: BLE001 — nor may the menu built from it.
            return []

    # Lazy: read once, and only by a page whose header prints them. The panel prints neither
    # and renders several templates a page, so its lists read the departments up to five times.
    categories: Any = SimpleLazyObject(departments)
    return {"nav_categories": categories, "nav_directory": SimpleLazyObject(menu)}
