"""The way back from a form opened in the middle of another task.

The supply pages, the lists and the home page link to a product or a plan with
``return_to`` (apps/core/panel_links.py). The form says where that is, keeps it through a
refused save and through «save and continue», and a finished save leads there.
"""

from __future__ import annotations

from typing import Any, cast
from urllib.parse import urlsplit

from django.contrib import messages
from django.db import IntegrityError
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import Resolver404, resolve, reverse
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from psycopg.errors import UniqueViolation
from unfold.admin import ModelAdmin

from apps.core.formatting import panel_noun
from apps.core.panel_links import read_return_to, with_return_to

# What each page is called in «بازگشت به …»: the word the operator knows it by.
PLACES: dict[str, Any] = {
    "index": _("خانه"),
    "catalog_product_changelist": _("محصولات"),
    "catalog_product_change": _("محصول"),
    "catalog_plan_changelist": _("پلن‌ها"),
    "catalog_plan_change": _("پلن"),
    "catalog_category_changelist": _("دسته‌بندی‌ها"),
    "catalog_product_supplier_offers": _("پیشنهادها"),
    "catalog_product_supplier_offer": _("پیشنهاد"),
    "catalog_product_supplier_changes": _("تغییرات پیشنهادها"),
    "catalog_product_supplier_watch": _("تأمین و سود پلن‌ها"),
    "catalog_product_supplier_watch_plan": _("تأمین و سود پلن"),
    "catalog_product_supplier": _("تأمین‌کننده‌ها"),
    "catalog_product_supplier_detail": _("پیشنهادهای تأمین‌کننده"),
    "orders_order_changelist": _("سفارش‌ها"),
    "orders_order_change": _("سفارش"),
    "orders_order_report": _("گزارش سفارش‌ها"),
    "orders_order_reconciliation": _("مقایسه‌ی یک روز با حساب بانکی"),
    "orders_order_unmatched": _("پول‌های بلاتکلیف"),
    "orders_review_change": _("نظر مشتری"),
    "payments_payment_changelist": _("پرداخت‌ها"),
    "accounts_user_change": _("مشتری"),
}


def place_name(address: str) -> str:
    """The page a panel address opens, named the way the panel names it."""
    try:
        name = resolve(urlsplit(address).path).url_name or ""
    except Resolver404:
        name = ""
    return str(PLACES.get(name) or gettext("صفحه‌ی قبل"))


class MissingRecordMixin(ModelAdmin):
    """An address of a record that is gone leads to the list it was in.

    Django sent it to the home page and named the «key» from the address, which means nothing
    to a shop owner and, for a mistyped address, was a piece of the address itself.
    """

    def _get_obj_does_not_exist_redirect(
        self, request: HttpRequest, opts: Any, object_id: str
    ) -> HttpResponse:
        messages.warning(
            request,
            gettext("این %(name)s را پیدا نکردیم. شاید حذف شده باشد.")
            % {"name": panel_noun(opts.verbose_name)},
        )
        return HttpResponseRedirect(reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist"))

    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> Any:
        """The same address, code or number saved by someone else between this form's check and
        its save: nothing of this save is kept, and checked again the form says that it exists."""
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except IntegrityError as clash:
            if not isinstance(clash.__cause__, UniqueViolation):
                raise
        # The first save read them to their end, and an empty picture would be called broken.
        for upload in cast(Any, request.FILES).values():
            upload.seek(0)
        return super().changeform_view(request, object_id, form_url, extra_context)


class ReturnToAdminMixin(MissingRecordMixin):
    """A form that leads back to the page it was opened from."""

    def render_change_form(
        self, request: HttpRequest, context: dict[str, Any], *args: Any, **kwargs: Any
    ) -> HttpResponse:
        if address := read_return_to(request):
            context["return_url"] = address
            context["return_label"] = gettext("بازگشت به %(place)s") % {
                "place": place_name(address)
            }
        return super().render_change_form(request, context, *args, **kwargs)

    def response_add(
        self, request: HttpRequest, obj: Any, post_url_continue: str | None = None
    ) -> HttpResponse:
        return self._keep_way_back(request, super().response_add(request, obj, post_url_continue))

    def response_change(self, request: HttpRequest, obj: Any) -> HttpResponse:
        return self._keep_way_back(request, super().response_change(request, obj))

    def response_post_save_add(self, request: HttpRequest, obj: Any) -> HttpResponse:
        address = read_return_to(request)
        if address:
            return HttpResponseRedirect(address)
        return super().response_post_save_add(request, obj)

    def response_post_save_change(self, request: HttpRequest, obj: Any) -> HttpResponse:
        address = read_return_to(request)
        if address:
            return HttpResponseRedirect(address)
        return super().response_post_save_change(request, obj)

    @staticmethod
    def _keep_way_back(request: HttpRequest, response: HttpResponse) -> HttpResponse:
        """«Save and continue» and «save and add another» open a form again: the same
        way back goes with them."""
        address = read_return_to(request)
        stays = {"_continue", "_addanother", "_saveasnew"} & request.POST.keys()
        if address and stays and isinstance(response, HttpResponseRedirect):
            response["Location"] = with_return_to(response["Location"], address)
        return response
