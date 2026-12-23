"""The panel's file box: the file's name, «مشاهده‌ی فایل», «انتخاب فایل», the same on every form.

Unfold drew two boxes, one for a file and another for a picture, each showing the whole address
beside icons with no word. ``PanelAdminConfig.ready`` gives this one to every FileField and
ImageField of an admin form; a form of its own declares it by name.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from django import forms
from django.forms.utils import flatatt
from django.template.loader import render_to_string
from django.utils.safestring import SafeString
from unfold.widgets import CHECKBOX_CLASSES


class PanelFileInput(forms.ClearableFileInput):
    template_name = "admin/core/_file_box.html"

    def get_context(self, name: str, value: Any, attrs: dict[str, Any] | None) -> dict[str, Any]:
        context: dict[str, Any] = super().get_context(name, value, attrs)
        widget = context["widget"]
        widget["file_name"] = PurePosixPath(str(value)).name if widget["is_initial"] else ""
        # Django's ImageField asks for this; a video's box asks for its own type.
        widget["is_picture"] = widget["attrs"].get("accept") == "image/*"
        widget["checkbox_class"] = " ".join(CHECKBOX_CLASSES)
        widget["flat_attrs"] = flatatt(widget["attrs"])
        return context

    def _render(self, template_name: str, context: Any, renderer: Any = None) -> SafeString:
        # From the project's templates, which Django's form renderer never reads.
        return render_to_string(template_name, context)
