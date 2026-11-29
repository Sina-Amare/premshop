"""Departments used by the storefront header."""

from django.http import HttpRequest

from apps.catalog.models import Category, category_product_count


def navigation(request: HttpRequest) -> dict[str, object]:
    try:
        categories = list(
            Category.objects.annotate(product_count=category_product_count(public_only=True))
            .filter(product_count__gt=0)
            .order_by("sort_order", "name")
        )
    except Exception:  # noqa: BLE001 — navigation must not break an error page.
        categories = []
    return {"nav_categories": categories}
