"""A panel form that does not undo what somebody else saved while it stood open.

A browser posts every box of a form, also the ones nobody touched. A product page opened in the
morning and saved in the afternoon therefore wrote the morning's price back over the one set at
noon, with a green «saved» notice. Django cannot see it: it compares what is posted with the
row as it is now, so the old price looks like a change somebody asked for.

The form carries a signed mark of the values it was opened with. On save, under a lock on the
row, each posted value is one of three: the one the form was opened with, so nobody touched it
and the row keeps what it has now; a new one, on a value that has stayed the same since, which is
saved; or a new one on a value that changed meanwhile, which is refused under its own field with
the value it has now. Saving again after that keeps what was typed. A page refused for any reason
shows the newer value also in the boxes left alone: it is what the next save keeps.

A box the form was opened without, because of the state of the row or of who was looking, has no
such mark. Empty, it is nobody's answer and the row keeps what it has. A page refused then does show
the box, so it shows that value and marks it like the others: from there on, empty is an answer.

`NewerRowsFormSet` does the same for the rows under a record: one that was deleted meanwhile leaves
the form with a sentence, and the order of the rows is one arrangement, the last one somebody made.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any, ClassVar, cast

from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import connection, models
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from django.utils.text import Truncator
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from unfold.forms import PaginationInlineFormSet

from apps.core.formatting import (
    panel_decimal,
    panel_jalali,
    panel_join,
    panel_moment,
    panel_toman,
    to_panel_digits,
)

SALT = "panel.form"
NO_LONGER_VALID = _("این صفحه قدیمی شده است. دوباره بازش کنید.")
CHANGED = _(
    "این قسمت در همین فاصله عوض شده و الان این است: %(value)s. اگر دوباره ذخیره "
    "کنید، نوشته‌ی شما ثبت می‌شود."
)
ROWS_GONE = _(
    "در همین فاصله، %(rows)s ردیف از این بخش حذف شده است. بقیه‌ی نوشته‌هایتان سر "
    "جایش است. دوباره ذخیره کنید تا ثبت شود."
)


class MarkField(forms.CharField):
    """The hidden mark. It is nobody's answer, so it never counts as a change."""

    def __init__(self) -> None:
        super().__init__(required=False, widget=forms.HiddenInput, label="")

    def has_changed(self, initial: Any, data: Any) -> bool:
        return False


def _plain(value: Any) -> str:
    """One spelling for a value read from the row and the same value read from the form."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, models.Model):
        return str(value.pk)
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, datetime):
        # The boxes hold whole seconds.
        moment = timezone.localtime(value) if timezone.is_aware(value) else value
        return moment.replace(microsecond=0).isoformat()
    if isinstance(value, str):
        return value.replace("\r\n", "\n").strip()
    if isinstance(value, Iterable):
        return ",".join(sorted(_plain(item) for item in value))
    return str(value)


def _mark(value: Any) -> str:
    # Short, because a product's page carries one for each box of each row, texts included.
    return hashlib.blake2b(_plain(value).encode(), digest_size=6).hexdigest()


def shown(row: models.Model, name: str) -> str:
    """The value `row` has now, as the panel writes it, for the sentence that refuses a save."""
    value = getattr(row, name)
    if isinstance(value, models.Manager):
        value = panel_join(value.all())
    if value is None or value == "":
        return gettext("خالی")
    if words := getattr(row, f"get_{name}_display", None):
        return str(words())
    if isinstance(value, bool):
        return gettext("بله") if value else gettext("خیر")
    if isinstance(value, Decimal):
        # Only a price in dollars has a fraction.
        in_dollars = cast(Any, row._meta.get_field(name)).decimal_places
        return panel_decimal(value) if in_dollars else panel_toman(value)
    if isinstance(value, datetime):
        return panel_moment(value)
    if isinstance(value, date):
        return panel_jalali(value)
    if isinstance(value, int):
        return to_panel_digits(value)
    return Truncator(str(value)).chars(160)


class KeepsNewerValues(forms.ModelForm):
    """Mix in first, and print `form.form_mark` inside the page's form.

    A page that does not print the mark saves as before, unless `mark_required` is set.
    """

    form_mark = MarkField()

    mark_name: ClassVar[str] = "form_mark"
    mark_required: ClassVar[bool] = False
    # A place in an order says nothing to compare: a new one stands without a question.
    last_one_wins: ClassVar[frozenset[str]] = frozenset({"sort_order"})
    # A number that is read by another box, as «۲۰» by «درصدی»: typed for the one, it is refused
    # when the other changed meanwhile, or twenty toman would be saved as twenty percent.
    read_with: ClassVar[dict[str, str]] = {}
    # What to say about a value that changed, where the general sentence is not the right one.
    changed_words: ClassVar[dict[str, Any]] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The place this form was sent with, and whether somebody moved it (NewerRowsFormSet).
        # Neither is known of a row without its mark, which is saved as it was sent.
        self.moved = False
        self.sent_place: Any = None
        # What was typed over a newer value: no error of the operator's, only not saved yet.
        self.typed_over: dict[str, Any] = {}
        if self.instance.pk:
            self.initial[self.mark_name] = self._sign(
                {name: _mark(self._value(name)) for name in self._guarded()}
            )

    def _guarded(self) -> list[str]:
        """The boxes of this form that hold a value of the row. A file is replaced or left
        alone by its own rules, and an untouched file box posts nothing."""
        meta = self.instance._meta
        held = [*meta.concrete_fields, *meta.many_to_many]
        return [
            field.name
            for field in held
            if field.name in self.fields and not isinstance(field, models.FileField)
        ]

    def _value(self, name: str, row: models.Model | None = None) -> Any:
        """The stored value of `name`. A many-to-many list is the one the form has read."""
        if self.instance._meta.get_field(name).many_to_many:
            return self.initial.get(name) if row is None else getattr(row, name).all()
        return getattr(row or self.instance, name)

    def _sign(self, marks: dict[str, str]) -> str:
        return signing.dumps(
            {"row": f"{self.instance._meta.label_lower}:{self.instance.pk}", "marks": marks},
            salt=SALT,
        )

    def _opened_with(self, posted: str) -> dict[str, str] | None:
        """The marks this form was opened with. None where the page carries none."""
        if not posted and not self.mark_required:
            return None
        try:
            found = signing.loads(posted, salt=SALT)
        except signing.BadSignature:
            raise ValidationError(NO_LONGER_VALID) from None
        if (
            not isinstance(found, dict)
            or found.get("row") != f"{self.instance._meta.label_lower}:{self.instance.pk}"
            or not isinstance(found.get("marks"), dict)
        ):
            raise ValidationError(NO_LONGER_VALID)
        return dict(found["marks"])

    def locked_row(self) -> models.Model:
        """The row as it is now, locked until the save ends."""
        manager = type(self.instance)._default_manager
        return manager.select_for_update().get(pk=self.instance.pk)

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        if self.instance.pk and connection.in_atomic_block:
            now = self.locked_row()
            self._keep_what_is_not_on_the_form(now)
            opened = self._opened_with(cleaned.get(self.mark_name) or "")
            if opened is not None:
                self._keep_newer(cleaned, opened, now)
        return cleaned

    def _keep_what_is_not_on_the_form(self, now: models.Model) -> None:
        """Django writes the whole row, also the columns this form does not show."""
        if now is self.instance:
            return
        for field in self.instance._meta.concrete_fields:
            if field.name not in self.fields and not isinstance(field, models.FileField):
                setattr(self.instance, field.attname, getattr(now, field.attname))

    def _keep_newer(
        self, cleaned: dict[str, Any], opened: dict[str, str], now: models.Model
    ) -> None:
        guarded, sent, newer = self._guarded(), dict(cleaned), dict[str, Any]()
        # A mark for a box the refused page does not show would have that box read as cleared, once
        # the state of the row brings it back.
        answered = {name: opened[name] for name in guarded if name in opened}
        for name in guarded:
            if name not in cleaned:
                continue
            stored = self._value(name, now)
            if self.fields[name].disabled:
                # Shown and never asked: no answer of this form's to weigh.
                self._leave(cleaned, name, stored)
                continue
            if name not in opened:
                if not cleaned[name]:
                    self._leave(cleaned, name, stored)
                    answered[name], newer[name] = _mark(stored), stored
                continue
            posted, was, current = _mark(cleaned[name]), opened[name], _mark(stored)
            if name in self.last_one_wins:
                self.sent_place, self.moved = cleaned[name], posted != was
                if self.moved:
                    continue
            unit = self.read_with.get(name, "")
            unit_is = _mark(self._value(unit, now)) if unit in opened else ""
            unit_was = opened.get(unit, "")
            unit_sent = _mark(sent[unit]) if unit in opened and unit in sent else unit_was
            # A number left alone under a new unit is a new amount all the same.
            if posted == was and unit_sent == unit_was:
                self._leave(cleaned, name, stored)
                if current != was and name not in self.last_one_wins:
                    answered[name], newer[name] = current, stored
            elif (current, unit_is) not in ((was, unit_was), (posted, unit_sent)):
                self.add_error(name, ValidationError(self._changed_meanwhile(name, now), "changed"))
                answered[name], self.typed_over[name] = current, sent[name]
                if unit in opened:
                    answered[unit], self.typed_over[unit] = unit_is, sent.get(unit)
        for name in newer.keys() - self.typed_over.keys():
            self._show(name, newer[name])
        if answered != opened:
            self._answer(answered)

    def _leave(self, cleaned: dict[str, Any], name: str, stored: Any) -> None:
        """Nobody answered `name` on this form, so the row keeps the value it has."""
        cleaned[name] = stored
        self.changed_data[:] = [other for other in self.changed_data if other != name]

    def _show(self, name: str, value: Any) -> None:
        """Print `value` in the box of `name` on a refused page, whatever was posted for it."""
        self.fields[name].bound_data = lambda data, initial: value  # type: ignore[method-assign]

    def _changed_meanwhile(self, name: str, now: models.Model) -> str:
        return str(self.changed_words.get(name, CHANGED)) % {"value": self.shown_value(now, name)}

    def shown_value(self, row: models.Model, name: str) -> str:
        """`shown`, for a form with a value that needs a unit of its own."""
        return shown(row, name)

    def take_the_sent_place(self, name: str) -> None:
        """Keep the place this row was sent with, also where nobody moved this one row."""
        if self.sent_place is None:
            return
        if name not in self.cleaned_data or self.cleaned_data[name] == self.sent_place:
            return
        self.cleaned_data[name] = self.sent_place
        setattr(self.instance, name, self.sent_place)
        self.changed_data.append(name)

    def _answer(self, marks: dict[str, str]) -> None:
        """The refused page shows or names these values, so its next save may replace them.
        Everything else keeps the mark of the page's first opening."""
        data = cast(Any, self.data).copy()
        data[self.add_prefix(self.mark_name)] = self._sign(marks)
        self.data = data


class NewerRowsFormSet(PaginationInlineFormSet):
    """The rows under one record, where some were deleted or moved while the page stood open.

    Django refuses a row whose record is gone with an error no box shows, on every save, and
    pairs the others with the stored rows by their number, so each stood under another one's name.
    """

    data: Any
    files: Any

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.rows_gone = 0
        if self.is_bound and self.instance.pk is not None:
            self._leave_out_deleted_rows()

    def _record_key(self, number: int) -> str:
        return f"{self.add_prefix(number)}-{self.model._meta.pk.name}"

    def _leave_out_deleted_rows(self) -> None:
        stored = {str(row.pk) for row in self.get_queryset()}
        total = self.total_form_count()
        count = min(self.initial_form_count(), total)
        gone = {
            number
            for number in range(count)
            if self.data.get(self._record_key(number))
            and self.data[self._record_key(number)] not in stored
        }
        if not gone:
            return
        self.rows_gone = len(gone)
        kept = [number for number in range(total) if number not in gone]
        places = {str(old): str(new) for new, old in enumerate(kept)}
        self.data = self._renumbered(self.data, places)
        self.files = self._renumbered(self.files, places)
        self.data[f"{self.prefix}-INITIAL_FORMS"] = str(count - len(gone))
        self.data[f"{self.prefix}-TOTAL_FORMS"] = str(len(kept))
        # Read from the data as it was.
        self.__dict__.pop("management_form", None)

    def _renumbered(self, sent: Any, places: dict[str, str]) -> Any:
        """The posted boxes without those of the rows left out, the others counted again."""
        data: MultiValueDict[str, Any] = MultiValueDict()
        start = f"{self.prefix}-"
        for name in sent:
            number, dash, box = name.removeprefix(start).partition("-")
            if name.startswith(start) and dash and number.isdigit():
                if number not in places:
                    continue
                data.setlist(f"{start}{places[number]}-{box}", sent.getlist(name))
            else:
                data.setlist(name, sent.getlist(name))
        return data

    def get_queryset(self) -> Any:
        """On a page that comes back, the stored rows in the order the form was sent with: the
        admin takes the name above each row from here, by its number."""
        rows = super().get_queryset()
        if not self.is_bound:
            return rows
        if not hasattr(self, "_rows_as_sent"):
            stored = {str(row.pk): row for row in rows}
            sent = [
                row
                for number in range(min(self.initial_form_count(), self.total_form_count()))
                if (row := stored.pop(self.data.get(self._record_key(number), ""), None))
            ]
            self._rows_as_sent = [*sent, *stored.values()]
        return self._rows_as_sent

    def clean(self) -> None:
        super().clean()
        self._keep_one_arrangement()
        if self.rows_gone:
            raise ValidationError(ROWS_GONE % {"rows": to_panel_digits(self.rows_gone)})

    def _keep_one_arrangement(self) -> None:
        """A drag numbers every row. The rows it left on their own number belong to it as much as
        the ones it moved, and must not take the place somebody else gave them meanwhile."""
        rows = [form for form in self.initial_forms if isinstance(form, KeepsNewerValues)]
        if any(form.moved for form in rows):
            for form in rows:
                for name in form.last_one_wins:
                    form.take_the_sent_place(name)
