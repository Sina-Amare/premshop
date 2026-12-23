from __future__ import annotations

from typing import cast

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import URLPattern, path, reverse
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST, require_safe
from unfold.admin import ModelAdmin

from apps.accounts.models import User
from apps.core.admin_return import MissingRecordMixin
from apps.core.panel_links import page_address, read_return_to, with_return_to
from apps.orders.models import Review
from apps.orders.review_moderation import HideReason, moderate_review


class ReviewAdmin(MissingRecordMixin, ModelAdmin):
    def has_view_permission(self, request: HttpRequest, obj: Review | None = None) -> bool:
        return request.user.has_perm("orders.view_review")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Review | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Review | None = None) -> bool:
        return False

    def get_urls(self) -> list[URLPattern]:
        wrap = self.admin_site.admin_view
        return [
            path("", wrap(self.changelist_view), name="orders_review_changelist"),
            path("add/", wrap(self.add_view), name="orders_review_add"),
            path("<int:review_id>/change/", wrap(self.detail), name="orders_review_change"),
            path("<int:review_id>/history/", wrap(self.history), name="orders_review_history"),
            path("<int:review_id>/moderate/", wrap(self.moderate), name="orders_review_moderate"),
        ]

    def get_queryset(self, request: HttpRequest) -> QuerySet[Review]:
        return (
            super()
            .get_queryset(request)
            .select_related("order_item__plan__product", "order_item__order")
            .only(
                "status",
                "text",
                "rating",
                "created_at",
                "order_item__plan__product__name",
                "order_item__order__order_number",
            )
        )

    @method_decorator(require_safe)
    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, str] | None = None
    ) -> HttpResponse:
        if not self.has_view_permission(request):
            raise PermissionDenied
        status = request.GET.get("status", Review.Status.PENDING)
        if status not in Review.Status.values:
            raise Http404
        ordering = (
            ("created_at", "pk") if status == Review.Status.PENDING else ("-created_at", "-pk")
        )
        # The text is in the list, so most reviews are decided without opening them.
        queue = self.get_queryset(request).filter(status=status).order_by(*ordering)
        page = Paginator(queue, 25).get_page(request.GET.get("page"))
        reviews = list(page.object_list)
        # A decision takes the review off this list. The list then opens at the one after it (the
        # one before it, for the last), so a reader halfway down is not sent to its top.
        following = [*reviews[1:], *reviews[-2:-1], None]
        rows = [
            (review, page_address(request, anchor=f"review-{near.pk}" if index and near else ""))
            for index, (review, near) in enumerate(zip(reviews, following, strict=False))
        ]
        counts = dict(Review.objects.order_by().values_list("status").annotate(rows=Count("pk")))
        return render(
            request,
            "admin/orders/review_queue.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.opts,
                "title": self.opts.verbose_name_plural,
                "tabs": [
                    {"value": value, "label": label, "count": counts.get(value, 0)}
                    for value, label in Review.Status.choices
                ],
                "status": status,
                "page": page,
                # Each review with the address its decision returns to: the same filter and page.
                "rows": rows,
                "here": page_address(request),
                "can_moderate": request.user.has_perm("orders.change_review"),
                "hide_reasons": HideReason.choices,
            },
        )

    @method_decorator(require_safe)
    def detail(self, request: HttpRequest, review_id: int) -> HttpResponse:
        if not self.has_view_permission(request):
            raise PermissionDenied
        review = get_object_or_404(self.get_queryset(request), pk=review_id)
        list_url = reverse("admin:orders_review_changelist")
        # A complaint is answered in its order.
        order_url = ""
        if request.user.has_perm("orders.view_order"):
            order = reverse("admin:orders_order_change", args=[review.order_item.order_id])
            order_url = with_return_to(order, request.get_full_path())
        return render(
            request,
            "admin/orders/review_detail.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.opts,
                "title": self.opts.verbose_name,
                "original": review,
                "review": review,
                "return_to": read_return_to(request),
                "order_url": order_url,
                "list_url": read_return_to(request) or f"{list_url}?status={review.status}",
                "can_moderate": request.user.has_perm("orders.change_review"),
                "hide_reasons": HideReason.choices,
            },
        )

    @method_decorator(require_safe)
    def history(self, request: HttpRequest, review_id: int) -> HttpResponse:
        if not self.has_view_permission(request):
            raise PermissionDenied
        return cast(
            HttpResponse, self.history_view(request, str(review_id), {"review_history": True})
        )

    @method_decorator(require_POST)
    def moderate(self, request: HttpRequest, review_id: int) -> HttpResponse:
        if not self.has_view_permission(request) or not request.user.has_perm(
            "orders.change_review"
        ):
            raise PermissionDenied
        decision = request.POST.get("decision", "")
        try:
            moderate_review(
                review_id=review_id,
                actor=cast(User, request.user),
                expected_status=request.POST.get("expected_status", ""),
                decision=decision,
                reason=request.POST.get("reason", ""),
            )
        except Review.DoesNotExist as exc:
            raise Http404 from exc
        except ValidationError as exc:
            self.message_user(request, exc.messages[0], level=messages.ERROR)
        else:
            message = _("نظر منتشر شد.") if decision == "publish" else _("نظر پنهان شد.")
            self.message_user(request, str(message), level=messages.SUCCESS)
        # From the list back to the list; from the review's own page back to that page. The list the
        # page was opened from knows it by its own row, which this decision took away.
        back = read_return_to(request).removesuffix(f"#review-{review_id}")
        return redirect(back or reverse("admin:orders_review_change", args=[review_id]))
