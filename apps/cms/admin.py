from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.urls import path, reverse
from django.utils import translation
from django.utils.html import format_html
from django.utils.safestring import SafeString
from django.utils.translation import gettext_lazy as _
from unfold.widgets import UnfoldAdminTextareaWidget

from apps.catalog.admin_form import CalmFormMixin
from apps.cms.models import Page
from apps.cms.views import page_response
from apps.core.admin_lists import ListPageMixin, yes_no_filter
from apps.core.admin_return import MissingRecordMixin
from apps.core.form_snapshot import KeepsNewerValues
from apps.core.formatting import panel_jalali


class PageForm(KeepsNewerValues):
    class Meta:
        # Up to 300 characters do not fit a one-line box; a phone showed the middle of it.
        widgets = {"description": UnfoldAdminTextareaWidget(attrs={"rows": 2})}
        help_texts = {
            "description": _("در نتایج جستجو و پیش‌نمایش لینک دیده می‌شود."),
            "is_published": _(
                "فقط وقتی روشنش کنید که متن نهایی باشد و به همه‌ی وعده‌هایش عمل کنیم."
            ),
        }

    def clean_description(self) -> str:
        # A line break has no place in the summary a search result and a link preview quote.
        return " ".join(self.cleaned_data["description"].split())


@admin.register(Page)
class PageAdmin(MissingRecordMixin, ListPageMixin, CalmFormMixin):
    form = PageForm
    change_form_template = "admin/cms/page/change_form.html"
    list_display = ("title", "state", "modified")
    list_filter = (("is_published", yes_no_filter(_("وضعیت"), _("منتشرشده"), _("پیش‌نویس"))),)
    search_fields = ("title", "body")
    search_help_text = _("عنوان یا متن صفحه")
    # Newest first says nothing about five fixed pages; they keep the shop's own order.
    fieldsets = (
        (
            _("متن"),
            {"classes": ("section-text",), "fields": ("title", "body", "description")},
        ),
        (
            _("انتشار"),
            {
                "classes": ("section-publish",),
                "fields": ("is_published", ("address", "modified")),
            },
        ),
    )
    actions = None
    # The list has no add or delete: the shop's pages are a fixed set.
    list_before_template = "admin/list_note.html"
    list_note = _("صفحه‌های فروشگاه ثابت است و فقط متنشان اینجا ویرایش می‌شود.")
    list_note_is_fact = True

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def get_readonly_fields(self, request: HttpRequest, obj: Page | None = None) -> tuple[str, ...]:
        fields: tuple[str, ...] = ("address", "modified")
        if not request.user.has_perm("cms.publish_page"):
            fields += ("is_published",)
        return fields

    def has_change_permission(self, request: HttpRequest, obj: Page | None = None) -> bool:
        if obj and obj.is_published and not request.user.has_perm("cms.publish_page"):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request: HttpRequest, obj: Page | None = None) -> bool:
        return False

    def get_urls(self) -> Any:
        return [
            path(
                "<path:object_id>/saved/",
                self.admin_site.admin_view(self.saved_page),
                name="cms_page_saved",
            ),
            *super().get_urls(),
        ]

    def saved_page(self, request: HttpRequest, object_id: str) -> HttpResponse:
        """The saved page as the shop would show it: a draft's preview, at the panel's
        address, since the shop never signs in an operator."""
        obj = self.get_object(request, object_id)
        if obj is None:
            raise Http404
        if not self.has_view_permission(request, obj):
            raise PermissionDenied
        # The panel may be in English; the page is the shop's.
        with translation.override(settings.LANGUAGE_CODE):
            return page_response(request, obj)

    def view_on_site(self, obj: Page) -> str:
        # The stored state, not one a refused save left on the instance.
        if Page.objects.filter(pk=obj.pk, is_published=True).exists():
            return obj.get_absolute_url()
        return reverse("admin:cms_page_saved", args=[obj.pk])

    @admin.display(description=_("وضعیت"), ordering="is_published")
    def state(self, obj: Page) -> SafeString:
        if obj.is_published:
            return format_html('<span class="panel-pill" data-tone="done">{}</span>', _("منتشرشده"))
        # At rest, not in progress: the pencil of a draft, as on the products.
        return format_html(
            '<span class="panel-pill" data-tone="closed" data-icon="draft">{}</span>',
            _("پیش‌نویس"),
        )

    @admin.display(description=_("آدرس صفحه"))
    def address(self, obj: Page) -> SafeString:
        url = obj.get_absolute_url()
        address = format_html('<bdi dir="ltr">{}</bdi>', url)
        # A draft's address is a 404 until it is published; its preview is in the object tools.
        if self.view_on_site(obj) != url:
            return address
        return format_html('<a href="{}">{}</a>', url, address)

    @admin.display(description=_("آخرین ویرایش"), ordering="updated_at")
    def modified(self, obj: Page | None) -> str:
        return panel_jalali(obj.updated_at) if obj else ""
