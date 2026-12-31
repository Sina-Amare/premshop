"""A warranty is «بدون گارانتی», the whole period, or any number of days the operator types."""

# ruff: noqa: F811

from __future__ import annotations

import re
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog import supplier_watch, transfer
from apps.catalog.models import Plan, PlanSupplierLink, Product
from apps.catalog.tests.test_admin import (  # noqa: F401
    FormFields,
    catalogue,
    change_url,
    form_of,
    operator,
    plan_prefix,
)
from apps.catalog.tests.test_supplier_watch import _make_supplier_and_item
from apps.core.tests.test_panel_session import browser_cookies

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("value", "days"),
    [("days_1", 1), ("days_25", 25), ("days_3660", 3660)]
    + [(bad, 0) for bad in ("days_0", "days_025", "days_3661", "days_-3", "days_٢٥", "days_25\n")]
    + [(other, 0) for other in ("none", "full_period", "", None)],
)
def test_only_a_plain_number_of_days_counts(value: str | None, days: int) -> None:
    assert Product.Warranty.fixed_days(value) == days


def test_the_operator_types_the_days_and_the_customer_reads_them(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    product = catalogue["live"]
    url = change_url(product)
    data = form_of(client, url)
    typed = {"warranty": ["days"], "warranty_days": ["۲۵"], "_save": ["1"]}
    assert client.post(url, data | typed).status_code == 302
    product.refresh_from_db()
    assert product.warranty == "days_25"
    shop = client.get(reverse("product", args=[product.slug])).content.decode()
    assert "گارانتی ۲۵ روزه" in shop and "تا ۲۵ روز پس از تحویل" in shop
    # Opened again it holds the same answer, and a save that touches nothing keeps it.
    data = form_of(client, url)
    assert (data["warranty"], data["warranty_days"]) == (["days"], ["25"])
    assert client.post(url, data | {"_save": ["1"]}).status_code == 302
    product.refresh_from_db()
    assert product.warranty == "days_25"
    # The number left in the hidden box says nothing once another kind is chosen.
    data |= {"warranty": ["full_period"], "_save": ["1"]}
    assert client.post(url, data).status_code == 302
    product.refresh_from_db()
    assert product.warranty == "full_period"


@pytest.mark.parametrize("typed", ["", "0", "-3", "3661", "2.5", "یک هفته", "²"])
def test_a_wrong_number_is_refused_beside_the_box_and_stays_in_it(
    client: Client, operator: User, catalogue: dict[str, Product], typed: str
) -> None:
    product = catalogue["live"]
    before, url = product.warranty, change_url(product)
    data = form_of(client, url) | {"warranty": ["days"], "warranty_days": [typed], "_save": ["1"]}
    answer = client.post(url, data)
    assert answer.status_code == 200
    assert "warranty" in answer.context["adminform"].form.errors
    assert "از ۱ تا ۳۶۶۰" in answer.content.decode()
    assert FormFields.read(answer.content.decode(), "product_form")["warranty_days"] == [typed]
    product.refresh_from_db()
    assert product.warranty == before


def test_a_page_opened_before_the_update_still_saves(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    product = catalogue["live"]
    url = change_url(product)
    data = form_of(client, url)
    del data["warranty_days"]
    data |= {"warranty": ["days_28"], "_save": ["1"]}
    # Refused for another reason, it comes back with the same days in the new boxes.
    answer = client.post(url, data | {"name": [""]})
    assert answer.status_code == 200
    again = FormFields.read(answer.content.decode(), "product_form")
    assert (again["warranty"], again["warranty_days"]) == (["days"], ["28"])
    assert client.post(url, data).status_code == 302
    product.refresh_from_db()
    assert product.warranty == "days_28"


def test_a_plan_has_its_own_days_or_its_products(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    product = catalogue["live"]
    Product.objects.filter(pk=product.pk).update(warranty="days_25")
    plan = product.plans.get()
    url = change_url(product)
    data = form_of(client, url)
    prefix = plan_prefix(data, plan)
    assert data[f"{prefix}-warranty"] == [""]
    typed = {f"{prefix}-warranty": ["days"], f"{prefix}-warranty_days": ["3"], "_save": ["1"]}
    assert client.post(url, data | typed).status_code == 302
    plan.refresh_from_db()
    assert plan.warranty == "days_3" and plan.terms.warranty_answer == "تا ۳ روز پس از تحویل"
    own_page = reverse("admin:catalog_plan_change", args=[plan.pk])
    data = form_of(client, own_page, "plan_form") | {"warranty_days": ["9999"], "_save": ["1"]}
    refused = " ".join(client.post(own_page, data).content.decode().split())
    assert "از ۱ تا ۳۶۶۰" in refused and "گارانتی: <" not in refused
    page = client.get(own_page).content.decode()
    assert re.search(r"مثل محصول \(تا ۲۵ روز پس از تحویل\)", page)


def test_a_plan_shorter_than_the_days_promises_its_whole_period(
    client: Client, catalogue: dict[str, Product]
) -> None:
    """The warranty ends with the subscription, so the page may not say sixty days."""
    product = catalogue["live"]
    Product.objects.filter(pk=product.pk).update(warranty="days_60")
    plan = product.plans.get()
    for length, promised in (
        (30, "full_period"),
        (60, "days_60"),
        (90, "days_60"),
        (None, "days_60"),
    ):
        product.plans.update(duration_days=length)
        plan = Plan.objects.select_related("product").get(pk=plan.pk)
        assert plan.terms.warranty == promised, length
        assert plan.product.warranty == "days_60"
    Plan.objects.filter(pk=plan.pk).update(duration_days=30)
    page = client.get(reverse("product", args=[product.slug])).content.decode()
    assert "۶۰ روز" not in page and "گارانتی تا پایان دوره" in page


def test_the_list_offers_the_warranties_in_use(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    Product.objects.filter(pk=catalogue["live"].pk).update(warranty="days_25")
    Product.objects.filter(pk=catalogue["draft"].pk).update(warranty="days_3")
    url = reverse("admin:catalog_product_changelist")
    [spec] = [
        spec
        for spec in client.get(url).context["cl"].filter_specs
        if getattr(spec, "parameter_name", "") == "warranty"
    ]
    values = [value for value, _label in spec.lookup_choices]
    assert values.index("days_3") < values.index("days_25") and "full_period" in values
    found = client.get(url, {"warranty": "days_25"}).context["cl"].queryset
    assert [*found] == [catalogue["live"]]
    # Its last product gone to another number, the list still says what it is filtered by.
    Product.objects.filter(pk=catalogue["live"].pk).update(warranty="days_28")
    [spec] = [
        spec
        for spec in client.get(url, {"warranty": "days_25"}).context["cl"].filter_specs
        if getattr(spec, "parameter_name", "") == "warranty"
    ]
    assert "days_25" in [value for value, _label in spec.lookup_choices]


def test_a_file_brings_any_number_of_days(catalogue: dict[str, Product]) -> None:
    product = catalogue["draft"]
    sent = transfer.product_content(product) | {"warranty": "days_25"}
    assert transfer.save_product(sent).warranty == "days_25"
    sent = transfer.product_content(Product.objects.get(pk=product.pk)) | {"warranty": "days_0"}
    with pytest.raises(transfer.Refused, match="product warranty"):
        transfer.save_product(sent)


@pytest.mark.parametrize(
    ("promised", "bucket", "given", "warned"),
    [
        ("days_7", "short", 7, False),
        ("days_3", "short", 3, False),
        ("days_7", "short", 3, True),
        ("days_3", "short", None, True),
        ("days_3", "none", None, True),
        ("days_25", "days_8_27", 25, False),
        ("days_28", "days_8_27", 25, True),
    ],
)
def test_a_supplier_is_named_short_only_when_it_gives_fewer_days(
    catalogue: dict[str, Product], promised: str, bucket: str, given: int | None, warned: bool
) -> None:
    plan = catalogue["live"].plans.get()
    plan.warranty = promised
    _, item = _make_supplier_and_item(warranty_bucket=bucket, warranty_min_days=given)
    link = PlanSupplierLink(plan=plan, supplier_item=item)
    codes = [code for code, _words in supplier_watch.compare_plan_and_offer(link, plan).warnings]
    assert ("warranty_shorter" in codes) is warned


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [390, 1440])
def test_the_box_for_the_days_shows_only_beside_its_kind(
    client: Client, operator: User, browser: Any, live_server: Any, catalogue: Any, width: int
) -> None:
    with browser.new_context(viewport={"width": width, "height": 900}) as context:
        context.add_cookies(browser_cookies(client, live_server.url))
        page = context.new_page()
        page.goto(live_server.url + change_url(catalogue["live"]))
        page.evaluate("document.querySelectorAll('details').forEach(e => e.open = true)")
        kind, days = page.locator("#id_warranty"), page.locator("[name=warranty_days]")
        kind.select_option("none")
        assert not days.is_visible()
        kind.select_option("days")
        days.fill("۲۵")
        left, right = days.bounding_box(), kind.bounding_box()
        assert abs(left["y"] - right["y"]) < 3 and left["width"] > 60 and right["width"] > 120
        # A range stays as typed, for the server to refuse; joined it would read 710.
        days.fill("7 تا 10")
        assert days.input_value() != "710"
        days.fill("۲۵")
        page.locator("[name=_continue]").first.click()
        page.wait_for_load_state()
        assert days.input_value() in {"25", "۲۵"}
        catalogue["live"].refresh_from_db()
        assert catalogue["live"].warranty == "days_25"
