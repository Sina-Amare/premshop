"""The panel's first page: the catalogue at a glance and what needs the operator."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.catalog.models import Plan, Product
from apps.orders.admin import queue_overview
from apps.orders.models import Review

# Long enough to notice on a day off, short enough not to list every running offer.
ENDING_SOON = timedelta(hours=48)


def dashboard_callback(request: HttpRequest, context: dict[str, Any]) -> dict[str, Any]:
    # A count is shown only beside the page it links to, so each needs that page's permission;
    # the order list admits view or change rights.
    sees_orders = request.user.has_perm("orders.view_order") or request.user.has_perm(
        "orders.change_order"
    )
    context["work"] = queue_overview(request.user) if sees_orders else []
    if request.user.has_perm("orders.view_review"):
        pending = Review.objects.filter(status=Review.Status.PENDING).count()
        # Last of the work tiles: a review can wait, a late order cannot. Unlike the
        # order tiles, an empty queue shows nothing.
        if pending:
            context["work"].append(
                {
                    "label": _("نظرهای در انتظار بررسی"),
                    "count": pending,
                    "tone": "attention",
                    "url": reverse("admin:orders_review_changelist"),
                }
            )
    context["attention"] = {}
    if not request.user.has_perms(["catalog.view_product", "catalog.view_plan"]):
        return context
    public = Product.objects.public()
    plans = list(Plan.objects.filter(product__in=public).select_related("product"))
    soon = timezone.now() + ENDING_SOON
    on_sale = [plan for plan in plans if plan.promotion_is_active]
    context["attention"] = {
        "published": public.count(),
        "on_sale": len(on_sale),
        "sold_out": [plan for plan in plans if not plan.is_available or plan.stock_quantity == 0],
        "ending": sorted(
            (plan for plan in on_sale if plan.promo_ends_at and plan.promo_ends_at <= soon),
            key=lambda plan: plan.promo_ends_at,
        ),
        "drafts": list(Product.objects.filter(status=Product.Status.DRAFT).order_by("name")),
    }
    return context
