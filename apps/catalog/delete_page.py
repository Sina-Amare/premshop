"""What a delete takes from the shop, said before it happens.

Django's confirmation lists rows by their stored names, «اتصال تأمین‌کننده به پلن:
522:1:4342», and leaves the reader to work out what is lost. Here each admin says it in a
sentence, names the gentler way where there is one, and keeps the full list under a press.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.db.models import Count, Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.text import capfirst
from django.utils.translation import gettext
from unfold.admin import ModelAdmin

from apps.catalog.models import (
    Banner,
    Category,
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
)
from apps.core.formatting import panel_join, panel_toman, to_panel_digits


@dataclass(frozen=True)
class Instead:
    """The change that does what most deletes are after, without the loss."""

    text: str
    url: str = ""
    label: str = ""


def _count(text: str, count: int) -> str:
    return text % {"count": to_panel_digits(count)}


class DeletePageMixin(ModelAdmin):
    """The confirmation in the shop's words (templates/admin/catalog/delete_confirmation.html)."""

    def delete_losses(self, request: HttpRequest, obj: Any) -> list[str]:
        return []

    def delete_instead(self, request: HttpRequest, obj: Any) -> Instead | None:
        return None

    def delete_blocked(self, request: HttpRequest, obj: Any, blocking: int) -> Instead:
        return Instead(gettext("موارد زیر به آن وصل است، برای همین حذف نمی‌شود."))

    def render_delete_form(self, request: HttpRequest, context: dict[str, Any]) -> HttpResponse:
        obj = context["object"]
        if context["protected"]:
            context["blocked"] = self.delete_blocked(request, obj, len(context["protected"]))
        else:
            context["losses"] = self.delete_losses(request, obj)
            context["instead"] = self.delete_instead(request, obj)
        return super().render_delete_form(request, context)

    def get_deleted_objects(self, objs: Any, request: HttpRequest) -> Any:
        """Without the rows only the server knows: a plan's supplier link and its watch state
        have no name a person would recognise. The links are still said, as a count."""
        tree, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        stays = isinstance(objs, QuerySet) and {
            Product: Q(plans__orderitem__isnull=False),
            Plan: Q(orderitem__isnull=False),
            Category: Q(products__isnull=False),
        }.get(objs.model)
        if protected and stays:
            # Several at once: which of the ticked rows stay, not what holds them.
            held = objs.model._base_manager.filter(stays, pk__in=objs.values("pk"))
            return tree, counts, perms_needed, list(held.distinct())
        marks = tuple(
            f"{model._meta.verbose_name}:" for model in (PlanSupplierLink, PlanWatchState)
        )
        if not request.user.has_perm("orders.view_order"):
            # That it was sold is said to everyone, in which orders only to who may see them.
            sold = capfirst(Plan._meta.get_field("orderitem").related_model._meta.verbose_name)
            protected = [sold if str(item).startswith(f"{sold}:") else item for item in protected]

        def named(items: list[Any]) -> list[Any]:
            return [
                named(item) if isinstance(item, list) else item
                for item in items
                if isinstance(item, list) or not str(item).startswith(marks)
            ]

        counts.pop(PlanWatchState._meta.verbose_name_plural, None)
        if not request.user.is_superuser:
            counts.pop(PlanSupplierLink._meta.verbose_name_plural, None)
        return named(tree), counts, perms_needed, protected


def _supplier_links(request: HttpRequest, **plans: Any) -> int:
    """How many supplier links go with these plans. Only the owner is told of suppliers."""
    if not request.user.is_superuser:
        return 0
    return PlanSupplierLink.objects.filter(**plans).count()


def cart_loss(text: str, plans: Any) -> list[str]:
    """`text` with how many customers have one of these plans in the cart, when anyone has."""
    found = Plan.objects.filter(pk__in=plans).aggregate(n=Count("cartitem__cart", distinct=True))
    return [_count(text, found["n"])] if found["n"] else []


class ProductDeleteMixin(DeletePageMixin):
    def delete_losses(self, request: HttpRequest, obj: Product) -> list[str]:
        losses = []
        if obj.is_live_in_db():
            losses.append(
                gettext("صفحه‌ی محصول از سایت برداشته می‌شود و لینک آن دیگر باز نمی‌شود.")
            )
        if plans := obj.plans.count():
            losses.append(_count(gettext("%(count)s پلن با قیمت و تخفیف آن حذف می‌شود."), plans))
        if links := _supplier_links(request, plan__product=obj):
            losses.append(_count(gettext("%(count)s اتصال به تأمین‌کننده حذف می‌شود."), links))
        text = gettext("از سبد خرید %(count)s مشتری هم برداشته می‌شود.")
        losses += cart_loss(text, obj.plans.values("pk"))
        texts = [
            _count(label, count)
            for label, count in (
                (gettext("%(count)s مشخصه"), obj.specs.count()),
                (gettext("%(count)s بخش محتوا"), obj.sections.count()),
                (gettext("%(count)s سؤال"), obj.questions.count()),
            )
            if count
        ]
        losses.append(
            gettext("متن‌های صفحه هم حذف می‌شود: %(texts)s.") % {"texts": panel_join(texts)}
            if texts
            else gettext("متن‌ها و تصویر محصول هم حذف می‌شود.")
        )
        return losses

    def delete_instead(self, request: HttpRequest, obj: Product) -> Instead | None:
        if obj.status == Product.Status.DRAFT:
            return None
        return Instead(
            gettext(
                "اگر فقط نمی‌خواهید فروخته شود، وضعیت آن را «پیش‌نویس» کنید. همه‌چیز می‌ماند و "
                "هر وقت خواستید دوباره منتشرش می‌کنید."
            ),
            reverse("admin:catalog_product_change", args=[obj.pk]) + "#id_status",
            gettext("تغییر وضعیت محصول"),
        )

    def delete_blocked(self, request: HttpRequest, obj: Product, blocking: int) -> Instead:
        if obj.status == Product.Status.DRAFT:
            return Instead(
                gettext(
                    "از این محصول سفارش ثبت شده، برای همین حذف نمی‌شود. الان هم پیش‌نویس است و "
                    "مشتری آن را نمی‌بیند."
                )
            )
        return Instead(
            gettext(
                "از این محصول سفارش ثبت شده، برای همین حذف نمی‌شود. برای برداشتنش از "
                "سایت، وضعیت را «پیش‌نویس» کنید."
            ),
            reverse("admin:catalog_product_change", args=[obj.pk]) + "#id_status",
            gettext("تغییر وضعیت محصول"),
        )


class PlanDeleteMixin(DeletePageMixin):
    def delete_losses(self, request: HttpRequest, obj: Plan) -> list[str]:
        losses = [
            gettext("قیمت فروش %(price)s و تخفیف آن حذف می‌شود.")
            % {"price": panel_toman(obj.sale_price)}
        ]
        if links := _supplier_links(request, plan=obj):
            losses.append(_count(gettext("%(count)s اتصال به تأمین‌کننده حذف می‌شود."), links))
        text = gettext("از سبد خرید %(count)s مشتری هم برداشته می‌شود.")
        losses += cart_loss(text, [obj.pk])
        if not any(plan.is_in_stock for plan in obj.product.plans.exclude(pk=obj.pk)):
            losses.append(
                gettext(
                    "محصول «%(product)s» پلن دیگری برای فروش ندارد. اگر این را حذف "
                    "کنید، مشتری دیگر نمی‌تواند این محصول را بخرد."
                )
                % {"product": f"\u2068{obj.product.name}\u2069"}
            )
        return losses

    def _stop_selling(self, obj: Plan, text: str) -> Instead:
        return Instead(
            text,
            reverse("admin:catalog_plan_change", args=[obj.pk]) + "#id_is_available",
            gettext("مشاهده‌ی صفحه‌ی پلن"),
        )

    def delete_instead(self, request: HttpRequest, obj: Plan) -> Instead | None:
        return self._stop_selling(
            obj,
            gettext(
                "اگر فقط نمی‌خواهید فروخته شود، «در حال فروش» را در صفحه‌ی پلن خاموش کنید. قیمت و "
                "تأمین‌کننده‌اش می‌ماند."
            ),
        )

    def delete_blocked(self, request: HttpRequest, obj: Plan, blocking: int) -> Instead:
        if not obj.is_available:
            return Instead(
                gettext(
                    "از این پلن سفارش ثبت شده، برای همین حذف نمی‌شود. الان هم فروشش خاموش است و "
                    "کسی نمی‌تواند آن را بخرد."
                )
            )
        return self._stop_selling(
            obj,
            gettext(
                "از این پلن سفارش ثبت شده، برای همین حذف نمی‌شود. اگر نمی‌خواهید "
                "فروخته شود، «در حال فروش» را در صفحه‌ی پلن خاموش کنید."
            ),
        )


class CategoryDeleteMixin(DeletePageMixin):
    def delete_losses(self, request: HttpRequest, obj: Category) -> list[str]:
        losses = [
            gettext("صفحه‌ی دسته‌بندی از منو و سایت برداشته می‌شود و لینک آن دیگر باز نمی‌شود.")
        ]
        if others := obj.additional_products.count():
            losses.append(
                _count(
                    gettext("%(count)s محصول در این دسته‌بندی هم هست. خود محصول‌ها حذف نمی‌شود."),
                    others,
                )
            )
        return losses

    def delete_blocked(self, request: HttpRequest, obj: Category, blocking: int) -> Instead:
        products = reverse("admin:catalog_product_changelist")
        return Instead(
            _count(
                gettext(
                    "دسته‌بندی اصلی %(count)s محصول همین است. در فهرستشان همه را انتخاب کنید و "
                    "«تغییر دسته‌بندی اصلی» را بزنید."
                ),
                blocking,
            ),
            f"{products}?category__id__exact={obj.pk}",
            gettext("محصولات این دسته‌بندی"),
        )


class BannerDeleteMixin(DeletePageMixin):
    def delete_losses(self, request: HttpRequest, obj: Banner) -> list[str]:
        losses = [gettext("متن و لینک بنر حذف می‌شود و تصویرهایش دیگر روی سایت نیست.")]
        showing = Banner.active_by_placement().get(obj.placement)
        if showing is not None and showing.pk == obj.pk:
            losses.insert(0, gettext("این بنر همین حالا روی سایت است و برداشته می‌شود."))
        return losses
