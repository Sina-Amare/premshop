"""A panel form that does not undo what somebody else saved while it stood open.

A browser posts every box of a form, also the ones nobody touched. A product page opened in the
morning and saved in the afternoon therefore wrote the morning's price back over the one set at
noon, with a green «saved» notice. Django cannot see it: it compares what is posted with the
row as it is now, so the old price looks like a change somebody asked for.

The form carries a signed mark of the values it was opened with. On save, under a lock on the
row, each posted value is one of three: the one the form was opened with, so nobody touched it
and the row keeps what it has now; a new one, on a value that has stayed the same since, which is
saved; or a new one on a value that changed meanwhile, which is refused under its own field with
the value it has now. Saving again after that keeps what was typed.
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
from django.utils.text import Truncator
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.core.formatting import panel_jalali, panel_moment, panel_toman, to_panel_digits

SALT = "panel.form"
NO_LONGER_VALID = _("این فرم دیگر معتبر نیست. صفحه را دوباره باز کنید.")
CHANGED = _(
    "این مقدار از زمان باز کردن فرم عوض شده است. مقدار فعلی: %(value)s. اگر دوباره ذخیره کنید، "
    "مقدار شما جای آن را می‌گیرد."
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
        value = "، ".join(str(item) for item in value.all())
    if value is None or value == "":
        return gettext("خالی")
    if words := getattr(row, f"get_{name}_display", None):
        return str(words())
    if isinstance(value, bool):
        return gettext("بله") if value else gettext("خیر")
    if isinstance(value, Decimal):
        return panel_toman(value)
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
    # Written by dragging, on every row at once: the last arrangement simply stands.
    last_one_wins: ClassVar[frozenset[str]] = frozenset({"sort_order"})
    # What to say about a value that changed, where the general sentence is not the right one.
    changed_words: ClassVar[dict[str, Any]] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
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
            if field.name in self.fields
            and field.name not in self.last_one_wins
            and not isinstance(field, models.FileField)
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
        answered = dict(opened)
        for name in self._guarded():
            if name not in cleaned or name not in opened:
                continue
            posted, was = _mark(cleaned[name]), opened[name]
            stored = self._value(name, now)
            current = _mark(stored)
            if posted == was:
                cleaned[name] = stored
                self.changed_data[:] = [other for other in self.changed_data if other != name]
            elif current not in (was, posted):
                self.add_error(name, ValidationError(self._changed_meanwhile(name, now), "changed"))
                answered[name] = current
        if answered != opened:
            self._answer(answered)

    def _changed_meanwhile(self, name: str, now: models.Model) -> str:
        return str(self.changed_words.get(name, CHANGED)) % {"value": shown(now, name)}

    def _answer(self, marks: dict[str, str]) -> None:
        """The refused page has told the operator about these values, so its next save may
        replace them. Everything else keeps the mark of the page's first opening."""
        data = cast(Any, self.data).copy()
        data[self.add_prefix(self.mark_name)] = self._sign(marks)
        self.data = data
