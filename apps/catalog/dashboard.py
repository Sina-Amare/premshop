"""The panel's first page: the catalogue at a glance and what needs the operator."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.contrib import admin
from django.db.models import Count, Exists, Model, OuterRef, Q
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.catalog.models import Plan, PlanSupplierLink, PlanWatchState, Product, SupplierAlert
from apps.orders.admin import queue_overview
from apps.orders.models import Order, Review

# Long enough to notice on a day off, short enough not to list every running offer.
ENDING_SOON = timedelta(hours=48)
# Cap inline lists on the home screen so a large draft catalogue never stretches the dashboard.
DASHBOARD_LIST_LIMIT = 8


def _owner_supply_overview(request: HttpRequest) -> dict[str, Any] | None:
    if not (request.user.is_active and request.user.is_superuser):
        return None
    has_links = Exists(PlanSupplierLink.objects.filter(plan_id=OuterRef("plan_id")))
    has_unverified = Exists(
        PlanSupplierLink.objects.filter(plan_id=OuterRef("plan_id"), verified_at__isnull=True)
    )
    stats = (
        PlanWatchState.objects.annotate(has_links=has_links, has_unverified=has_unverified)
        .filter(has_links=True)
        .aggregate(
            linked=Count("plan_id"),
            attention=Count(
                "plan_id",
                filter=~Q(supply_state=PlanWatchState.SupplyState.PRIMARY_USABLE)
                | Q(margin_state=PlanWatchState.MarginState.BELOW_COST_PRE_CODE)
                | Q(has_unverified=True),
            ),
            below_cost=Count(
                "plan_id",
                filter=Q(margin_state=PlanWatchState.MarginState.BELOW_COST_PRE_CODE),
            ),
        )
    )
    unread_alerts = SupplierAlert.objects.filter(acknowledged_at__isnull=True).count()
    linked = int(stats["linked"] or 0)
    if linked == 0 and unread_alerts == 0:
        return None
    watch_url = reverse("admin:catalog_product_supplier_watch")
    return {
        "watch_url": watch_url,
        "directory_url": reverse("admin:catalog_product_supplier"),
        "linked": linked,
        "attention": int(stats["attention"] or 0),
        "below_cost": int(stats["below_cost"] or 0),
        "unread_alerts": unread_alerts,
    }


def dashboard_callback(request: HttpRequest, context: dict[str, Any]) -> dict[str, Any]:
    # A count is shown only beside the page it links to, so each asks that page's admin:
    # change rights open most lists as view rights do, the reviews list view rights only.
    def opens(model: type[Model]) -> bool:
        return bool(admin.site.get_model_admin(model).has_view_permission(request))

    context["work"] = queue_overview(request.user) if opens(Order) else []
    if opens(Review):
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
    context["supply_watch"] = _owner_supply_overview(request)
    context["attention"] = {}
    if not (opens(Product) and opens(Plan)):
        return context
    public = Product.objects.public()
    plans = list(Plan.objects.filter(product__in=public).select_related("product"))
    soon = timezone.now() + ENDING_SOON
    on_sale = [plan for plan in plans if plan.promotion_is_active]
    sold_out_all = [plan for plan in plans if not plan.is_available or plan.stock_quantity == 0]
    ending_all = sorted(
        (plan for plan in on_sale if plan.promo_ends_at and plan.promo_ends_at <= soon),
        key=lambda plan: plan.promo_ends_at or soon,
    )
    drafts_qs = Product.objects.filter(status=Product.Status.DRAFT).order_by("name")
    drafts_total = drafts_qs.count()
    context["attention"] = {
        "published": public.count(),
        "on_sale": len(on_sale),
        "sold_out": sold_out_all[:DASHBOARD_LIST_LIMIT],
        "sold_out_total": len(sold_out_all),
        "ending": ending_all[:DASHBOARD_LIST_LIMIT],
        "ending_total": len(ending_all),
        "drafts": list(drafts_qs[:DASHBOARD_LIST_LIMIT]),
        "drafts_total": drafts_total,
        "can_add_product": admin.site.get_model_admin(Product).has_add_permission(request),
    }
    return context
