"""The form page the catalogue's admins share (templates/admin/catalog/change_form.html)."""

from __future__ import annotations

from typing import Any, ClassVar

from django.http import HttpRequest, HttpResponse
from unfold.admin import ModelAdmin

from apps.catalog.form_layout import form_blocks


class CalmFormMixin(ModelAdmin):
    """Lays the form out in sections, in `form_order` where the admin gives one."""

    form_order: ClassVar[tuple[str, ...]] = ()

    def render_change_form(
        self, request: HttpRequest, context: dict[str, Any], *args: Any, **kwargs: Any
    ) -> HttpResponse:
        context["form_blocks"] = form_blocks(context, self.form_order)
        return super().render_change_form(request, context, *args, **kwargs)
