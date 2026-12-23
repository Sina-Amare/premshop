"""The panel's date and date-and-time boxes: Jalali in and out, the same on every form.

Django's own boxes are Gregorian. In a panel where every other date is Jalali, «1405-12-29»
typed into one was stored as a day of the Gregorian year 1405, so a discount code that was
meant to end in winter had ended six centuries ago, with a green notice. These fields read a
Jalali or a Gregorian year (``parse_panel_date``), show Jalali, and say in the box's help and
in every refusal how a date is written.

``PanelAdminConfig.ready`` gives them to every DateField and DateTimeField of an admin form. A
form of its own declares them by name. The calendar beside the box is static/js/panel-date.js,
which the widgets bring along as their media; without it the box is typed in.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any, ClassVar

from django import forms
from django.core.exceptions import ValidationError
from django.forms.utils import flatatt
from django.forms.widgets import MediaAsset, Script
from django.template.loader import render_to_string
from django.utils.safestring import SafeString
from django.utils.text import format_lazy
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from unfold.widgets import INPUT_CLASSES

from apps.core.formatting import (
    NoSuchDay,
    input_jalali,
    panel_jalali,
    parse_panel_date,
    to_latin_digits,
    to_panel_digits,
)

EXAMPLE = _("تاریخ شمسی، مثل ۱۴۰۵/۰۹/۱۵.")
NOT_A_DATE = _("تاریخ را به شکل سال/ماه/روز بنویسید، مثل ۱۴۰۵/۰۹/۱۵.")
NO_SUCH_DAY = _("این روز در تقویم نیست. آخرین روز این ماه %(last)s است.")
NOT_A_TIME = _("ساعت را به شکل ساعت:دقیقه بنویسید، مثل ۲۳:۵۹.")

BOX = {"class": " ".join(INPUT_CLASSES), "dir": "ltr", "autocomplete": "off"}


class DateBoxMedia:
    css: ClassVar[dict[str, list[str]]] = {"all": ["css/panel-date.css"]}
    js: ClassVar[list[MediaAsset]] = [Script("js/panel-date.js", defer=True)]


class _ProjectWidget(forms.Widget):
    """A widget drawn from the project's templates, which Django's form renderer never reads."""

    Media = DateBoxMedia

    def _render(self, template_name: str, context: Any, renderer: Any = None) -> SafeString:
        return render_to_string(template_name, context)


class _Box(_ProjectWidget):
    """One box with a button at its end, which opens what fills it."""

    template_name = "admin/core/_date_box.html"
    opener: ClassVar[Any] = ""

    def get_context(self, name: str, value: Any, attrs: dict[str, Any] | None) -> dict[str, Any]:
        context: dict[str, Any] = super().get_context(name, value, attrs)
        widget = context["widget"]
        widget["opener"] = self.opener
        widget["box_name"] = widget["attrs"].get("aria-label", "")
        widget["flat_attrs"] = flatatt(widget["attrs"])
        return context


class PanelDateInput(_Box, forms.DateInput):
    opener = _("انتخاب تاریخ")

    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        super().__init__({**BOX, "data-format": "date", "data-panel-date": "", **(attrs or {})})

    def format_value(self, value: Any) -> str | None:
        return input_jalali(value) if isinstance(value, date) else value


class PanelTimeInput(_Box, forms.TimeInput):
    opener = _("انتخاب ساعت")

    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        super().__init__({**BOX, "data-format": "time", "data-panel-time": "", **(attrs or {})})

    def format_value(self, value: Any) -> str | None:
        # The seconds are shown only when there are some: a stored 12:30:45 shown as 12:30 would
        # come back as another moment, and the untouched field would count as changed.
        if isinstance(value, time | datetime):
            return value.strftime("%H:%M:%S" if value.second else "%H:%M")
        return value


class PanelSplitDateTimeWidget(_ProjectWidget, forms.SplitDateTimeWidget):
    template_name = "admin/core/_date_time_boxes.html"
    # Two boxes named by themselves, not a group of choices: Django then points both at the
    # field's help and at its error, which it does not do for a widget that wants a <fieldset>.
    use_fieldset = False

    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        forms.MultiWidget.__init__(self, [PanelDateInput(), PanelTimeInput()], attrs)

    def id_for_label(self, id_: str) -> str:
        """The label leads to the date box. Django leaves it leading nowhere."""
        return f"{id_}_0" if id_ else id_


class PanelDateField(forms.DateField):
    """One day. With ``gregorian=False`` a Gregorian year is refused and its Jalali day named,
    for a form whose customer reads the date back."""

    widget = PanelDateInput
    default_error_messages: ClassVar[dict[str, Any]] = {"invalid": NOT_A_DATE}

    def __init__(self, *, gregorian: bool = True, **kwargs: Any) -> None:
        self.gregorian = gregorian
        super().__init__(**_with_example(kwargs))

    def to_python(self, value: Any) -> date | None:
        if value in self.empty_values:
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        text = to_latin_digits(str(value))
        try:
            day = parse_panel_date(text)
        except NoSuchDay as refused:
            # The date is written the right way, and an example of how to write it would send
            # the eye to the wrong thing. 30 Esfand is the usual one.
            raise ValidationError(
                NO_SUCH_DAY, code="no_such_day", params={"last": to_panel_digits(refused.last)}
            ) from None
        except ValueError:
            raise ValidationError(self.error_messages["invalid"], code="invalid") from None
        # Only a date typed as Gregorian holds the Gregorian year it was read as.
        if not self.gregorian and str(day.year) in text:
            raise ValidationError(
                gettext("این تاریخ میلادی است. شمسی آن %(day)s است.")
                % {"day": panel_jalali(day, with_month_name=False)},
                code="gregorian",
            )
        return day


class PanelTimeField(forms.TimeField):
    widget = PanelTimeInput
    default_error_messages: ClassVar[dict[str, Any]] = {"invalid": NOT_A_TIME}

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(input_formats=["%H:%M", "%H:%M:%S"], **kwargs)

    def to_python(self, value: Any) -> time | None:
        if isinstance(value, str):
            value = to_latin_digits(value.strip())
        return super().to_python(value)


class PanelSplitDateTimeField(forms.SplitDateTimeField):
    """A moment in Tehran time, as a date box and a time box."""

    widget = PanelSplitDateTimeWidget
    default_error_messages: ClassVar[dict[str, Any]] = {
        "invalid_date": _("تاریخ را هم بنویسید، مثل ۱۴۰۵/۰۹/۱۵."),
    }

    def __init__(self, **kwargs: Any) -> None:
        # The two formats Django would take are the two boxes' own business.
        for name in ("input_date_formats", "input_time_formats"):
            kwargs.pop(name, None)
        forms.MultiValueField.__init__(
            self,
            fields=(PanelDateField(), PanelTimeField()),
            **_with_example(kwargs),
        )

    def get_bound_field(self, form: forms.BaseForm, field_name: str) -> forms.BoundField:
        """Name each box. The field's label leads to one of them only, and a screen reader heard
        «date» and «time» twice on a form with a start and an end."""
        bound = super().get_bound_field(form, field_name)
        date_box, time_box = self.widget.widgets
        date_box.attrs["aria-label"] = gettext("تاریخ %(label)s") % {"label": bound.label}
        time_box.attrs["aria-label"] = gettext("ساعت %(label)s") % {"label": bound.label}
        return bound

    def clean(self, value: Any) -> Any:
        """A day without an hour is the whole day: a period starts at 00:00 of it and ends at
        23:59, as the box itself writes where its script runs."""
        if isinstance(value, list) and value[0] and not (value[1] or "").strip():
            ends = "data-day-end" in self.widget.widgets[1].attrs
            value = [value[0], "23:59" if ends else "00:00"]
        return super().clean(value)


def _with_example(kwargs: dict[str, Any]) -> dict[str, Any]:
    """How a date is written, in front of whatever else the field's help says."""
    help_text = kwargs.get("help_text")
    return {
        **kwargs,
        "help_text": format_lazy("{} {}", EXAMPLE, help_text) if help_text else EXAMPLE,
    }


def ends_the_day(form: forms.BaseForm, *names: str) -> None:
    """Mark the ends of a period: a day alone ends at 23:59, where a start begins at 00:00."""
    for name in names:
        if name in form.fields:
            time_box = form.fields[name].widget.widgets[1]
            time_box.attrs["data-day-end"] = ""
