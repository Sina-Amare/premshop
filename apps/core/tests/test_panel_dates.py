"""The panel's date boxes read and write the Persian calendar (apps/core/panel_dates.py)."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django import forms
from django.contrib import admin
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.core.formatting import input_jalali, parse_panel_date, to_jalali
from apps.core.panel_dates import (
    PanelDateField,
    PanelDateInput,
    PanelSplitDateTimeField,
    PanelSplitDateTimeWidget,
    PanelTimeField,
    ends_the_day,
)

TEHRAN = ZoneInfo("Asia/Tehran")
WINTER = date(2027, 1, 20)


@pytest.mark.parametrize(
    "typed",
    [
        "1405/10/30",
        "1405-10-30",
        "1405.10.30",
        "۱۴۰۵/۱۰/۳۰",
        "۱۴۰۵-۱۰-۳۰",
        "١٤٠٥/١٠/٣٠",
        " 1405/10/30 ",
        "\u200e1405/10/30\u200f",
        "2027-01-20",
        "2027/1/20",
        "۲۰۲۷/۰۱/۲۰",
    ],
)
def test_a_day_is_read_in_either_calendar_and_any_digits(typed):
    assert parse_panel_date(typed) == WINTER
    assert PanelDateField().clean(typed) == WINTER


@pytest.mark.parametrize(
    "typed",
    [
        "1405/13/01",
        "1405/00/01",
        "1405/01/00",
        "140/1/1",
        "784/08/08",
        "0784/08/08",
        "1405/10-30",
        "05/10/30",
        "30/10/1405",
        "دیروز",
    ],
)
def test_what_is_no_date_is_refused_with_an_example(typed):
    """«1405-12-29» used to be stored as a day of the Gregorian year 1405, silently."""
    with pytest.raises(forms.ValidationError) as refused:
        PanelDateField().clean(typed)

    assert refused.value.messages == ["تاریخ را به شکل سال/ماه/روز بنویسید، مثل ۱۴۰۵/۰۹/۱۵."]


@pytest.mark.parametrize(
    "typed, last",
    [
        ("1405/12/30", "۱۴۰۵/۱۲/۲۹"),
        ("۱۴۰۴-۱۲-۳۰", "۱۴۰۴/۱۲/۲۹"),
        ("1403/12/31", "۱۴۰۳/۱۲/۳۰"),  # a leap year
        ("1405/07/31", "۱۴۰۵/۰۷/۳۰"),
        ("1405/01/32", "۱۴۰۵/۰۱/۳۱"),
        ("2027-02-30", "۲۰۲۷/۰۲/۲۸"),
    ],
)
def test_a_day_its_month_does_not_have_is_named_as_that(typed, last):
    """A code meant to end with the year was typed as 30 Esfand, and the answer was an example
    of how a date is written, which is how it had been written."""
    with pytest.raises(forms.ValidationError) as refused:
        PanelDateField().clean(typed)

    assert refused.value.messages == [f"این روز در تقویم نیست. آخرین روز این ماه {last} است."]
    assert PanelDateField().clean("1403/12/30") == date(2025, 3, 20)


def test_every_day_of_twelve_years_comes_back_as_itself():
    """What the box shows is what it reads, the ends of leap and ordinary years included."""
    for ordinal in range(date(2020, 3, 20).toordinal(), date(2032, 3, 21).toordinal()):
        day = date.fromordinal(ordinal)
        shown = input_jalali(day)
        jalali = to_jalali(day)
        assert shown == f"{jalali.year}/{jalali.month:02}/{jalali.day:02}"
        assert parse_panel_date(shown) == day


def test_a_form_may_refuse_a_gregorian_year():
    field = PanelDateField(gregorian=False)

    assert field.clean("1405/10/30") == WINTER
    with pytest.raises(forms.ValidationError) as refused:
        field.clean("2027-01-20")
    assert refused.value.messages == ["این تاریخ میلادی است. شمسی آن ۱۴۰۵/۱۰/۳۰ است."]


@pytest.mark.parametrize(
    "typed, read", [("23:59", time(23, 59)), ("۲۳:۵۹", time(23, 59)), ("9:05:30", time(9, 5, 30))]
)
def test_a_time_is_read_in_any_digits(typed, read):
    assert PanelTimeField().clean(typed) == read


class Period(forms.Form):
    until = PanelSplitDateTimeField(label="پایان", required=False, help_text="خالی = بدون پایان.")


@pytest.mark.parametrize(
    "day, clock, said",
    [
        ("", "23:59", "تاریخ را هم بنویسید، مثل ۱۴۰۵/۰۹/۱۵."),
        ("1405/12/30", "23:59", "این روز در تقویم نیست. آخرین روز این ماه ۱۴۰۵/۱۲/۲۹ است."),
        ("1405/12/29", "24:10", "ساعت را به شکل ساعت:دقیقه بنویسید، مثل ۲۳:۵۹."),
    ],
)
def test_a_wrong_half_is_named(day, clock, said):
    form = Period({"until_0": day, "until_1": clock})

    assert form.errors["until"] == [said]
    boxes = str(form["until"])
    assert f'value="{day}"' in boxes or not day, "what was typed stays in its box"
    assert boxes.count('aria-describedby="id_until_helptext id_until_error"') == 2


@pytest.mark.parametrize("is_end, clock", [(False, (0, 0)), (True, (23, 59))])
def test_a_day_without_an_hour_starts_at_its_first_minute_or_ends_at_its_last(is_end, clock):
    form = Period({"until_0": "1405/12/29", "until_1": ""})
    if is_end:
        ends_the_day(form, "until")

    assert form.is_valid(), form.errors
    assert form.cleaned_data["until"] == datetime(2027, 3, 20, *clock, tzinfo=TEHRAN)


def test_a_moment_is_shown_in_jalali_and_tehran_time_and_is_no_change_when_left_alone():
    until = datetime(2027, 3, 20, 20, 29, 59, 700, tzinfo=ZoneInfo("UTC"))
    page = str(Period(initial={"until": until})["until"])
    assert 'value="1405/12/29"' in page
    assert 'value="23:59:59"' in page

    posted = Period({"until_0": "1405/12/29", "until_1": "23:59:59"}, initial={"until": until})
    assert posted.is_valid() and posted.changed_data == []
    assert posted.cleaned_data["until"] == until.replace(microsecond=0)

    whole = datetime(2027, 3, 20, 23, 59, tzinfo=TEHRAN)
    assert 'value="23:59"' in str(Period(initial={"until": whole})["until"])


def test_both_boxes_are_named_and_the_help_says_how_a_date_is_written():
    bound = Period()["until"]
    boxes = str(bound)

    assert 'aria-label="تاریخ پایان"' in boxes and 'aria-label="ساعت پایان"' in boxes
    assert boxes.count('aria-describedby="id_until_helptext"') == 2
    assert str(bound.help_text) == "تاریخ شمسی، مثل ۱۴۰۵/۰۹/۱۵. خالی = بدون پایان."
    assert bound.id_for_label == "id_until_0"


@pytest.mark.django_db
def test_every_date_of_every_admin_form_has_these_boxes():
    """A form added later cannot bring Django's Gregorian boxes back."""
    request = RequestFactory().get("/admin/")
    request.user = User.objects.create_superuser("operator@example.test")
    found = []
    for model, model_admin in admin.site._registry.items():
        forms_of = [model_admin.get_form(request)] + [
            inline.get_formset(request).form for inline in model_admin.get_inline_instances(request)
        ]
        for form in forms_of:
            for name, field in form.base_fields.items():
                if isinstance(field, forms.SplitDateTimeField | forms.DateTimeField):
                    assert isinstance(field.widget, PanelSplitDateTimeWidget), (model, name)
                elif isinstance(field, forms.DateField):
                    assert isinstance(field.widget, PanelDateInput), (model, name)
                else:
                    continue
                found.append(name)
    assert {"valid_until", "promo_ends_at", "ends_at", "facts_checked_on"} <= set(found)


@pytest.mark.django_db
def test_a_jalali_end_date_is_stored_as_the_day_it_means(client):
    """The worst of it: the code looked saved and had ended in the year 1405 of another calendar."""
    from apps.catalog.tests.test_admin import form_of
    from apps.orders.models import DiscountCode

    client.force_login(User.objects.create_superuser("operator@example.test"))
    url = reverse("admin:orders_discountcode_add")
    data = form_of(client, url, "discountcode_form")
    data |= {"code": ["WINTER"], "kind": ["percent"], "value": ["10"]}
    data |= {"valid_until_0": ["۱۴۰۵/۱۲/۲۹"], "valid_until_1": ["23:59"]}

    response = client.post(url, data)

    assert response.status_code == 302, response.context["adminform"].form.errors
    code = DiscountCode.objects.get()
    assert code.value == Decimal(10)
    assert timezone.localtime(code.valid_until) == datetime(2027, 3, 20, 23, 59, tzinfo=TEHRAN)
