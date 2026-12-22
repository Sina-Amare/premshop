"""A product or plan page left open does not undo what was saved meanwhile.

The browser posts every box of the page, also the ones nobody touched, so a page opened before
a price changed used to put the old price back on the shop with a green «saved» notice.
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal
from html import unescape
from typing import Any

import pytest
from django.contrib.admin.models import LogEntry
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Plan, Product, ProductSection
from apps.catalog.tests.test_admin import (  # noqa: F401
    catalogue,
    change_url,
    form_of,
    operator,
    plan_prefix,
)

pytestmark = pytest.mark.django_db

CHANGED = "این مقدار از زمان باز کردن فرم عوض شده است."


def text_of(response: Any) -> str:
    return unescape(re.sub(r"<[^>]+>", " ", response.content.decode()))


@pytest.fixture(params=["the plan's page", "a row of the product's page"])
def plan_form(request, client, operator, catalogue):  # noqa: F811
    """One plan's boxes on either page: (plan, address, posted data, prefix of its boxes)."""
    plan = catalogue["live"].plans.get()
    if request.param == "the plan's page":
        url = reverse("admin:catalog_plan_change", args=[plan.pk])
        return plan, url, form_of(client, url, "plan_form"), ""
    url = change_url(catalogue["live"])
    data = form_of(client, url)
    return plan, url, data, plan_prefix(data, plan) + "-"


def test_a_page_opened_earlier_does_not_put_the_old_price_back(client, plan_form):
    plan, url, data, prefix = plan_form
    promo_end = timezone.now().replace(microsecond=123456) + dt.timedelta(days=9)
    Plan.objects.filter(pk=plan.pk).update(
        sale_price=Decimal("250000"),
        cost_price=Decimal("140000"),
        promo_price=Decimal("230000"),
        promo_ends_at=promo_end,
        title="یک ماهه",
        telegram_required=True,
    )
    data[f"{prefix}max_quantity"] = ["7"]

    response = client.post(url, data)

    assert response.status_code == 302, re.findall(
        r"errorlist.*?</ul>", response.content.decode(), re.S
    )
    plan.refresh_from_db()
    assert plan.sale_price == Decimal("250000")
    assert plan.cost_price == Decimal("140000")
    assert plan.promo_price == Decimal("230000")
    assert plan.promo_ends_at == promo_end
    assert (plan.title, plan.telegram_required) == ("یک ماهه", True)
    assert plan.max_quantity == 7, "what was typed is still saved"
    history = " ".join(LogEntry.objects.values_list("change_message", flat=True))
    assert "250,000" not in history and "۲۵۰" not in history, "the history names no price change"


def test_two_people_changing_one_price_are_told(client, plan_form):
    plan, url, data, prefix = plan_form
    Plan.objects.filter(pk=plan.pk).update(sale_price=Decimal("250000"))
    data[f"{prefix}sale_price"] = ["190000"]

    refused = client.post(url, data)

    assert refused.status_code == 200
    said = text_of(refused)
    assert CHANGED in said and "۲۵۰,۰۰۰ تومان" in said
    plan.refresh_from_db()
    assert plan.sale_price == Decimal("250000")

    # The page now shows the newer price beside the typed one. Saving again is a decision.
    again = client.post(url, form_of_response(refused, url))

    assert again.status_code == 302, text_of(again)
    plan.refresh_from_db()
    assert plan.sale_price == Decimal("190000")


def test_a_refused_page_still_guards_what_nobody_touched(client, plan_form):
    plan, url, data, prefix = plan_form
    Plan.objects.filter(pk=plan.pk).update(
        sale_price=Decimal("250000"), cost_price=Decimal("140000")
    )
    data[f"{prefix}sale_price"] = ["190000"]
    refused = client.post(url, data)

    client.post(url, form_of_response(refused, url))

    plan.refresh_from_db()
    assert plan.cost_price == Decimal("140000"), "the second save put the old cost back"


def test_a_price_nobody_else_changed_saves_as_before(client, plan_form):
    plan, url, data, prefix = plan_form
    data[f"{prefix}sale_price"] = ["190000"]

    assert client.post(url, data).status_code == 302

    plan.refresh_from_db()
    assert plan.sale_price == Decimal("190000")


def form_of_response(response: Any, url: str) -> dict[str, Any]:
    from apps.catalog.tests.test_admin import FormFields

    form_id = "plan_form" if "/plan/" in url else "product_form"
    return FormFields.read(response.content.decode(), form_id)


def test_a_product_page_opened_earlier_keeps_the_newer_words(
    client, operator, catalogue  # noqa: F811
):
    product = catalogue["live"]
    section = ProductSection.objects.create(
        product=product, kind="free", title="درباره", body="متن اول", sort_order=0
    )
    data = form_of(client, change_url(product))
    Product.objects.filter(pk=product.pk).update(
        short_description="متن تازه", status=Product.Status.UNAVAILABLE
    )
    ProductSection.objects.filter(pk=section.pk).update(body="متن دوم")
    data["usage_notes"] = ["از این پس با ایمیل خودتان وارد شوید."]

    response = client.post(change_url(product), data)

    assert response.status_code == 302, re.findall(
        r"errorlist.*?</ul>", response.content.decode(), re.S
    )
    product.refresh_from_db()
    section.refresh_from_db()
    assert product.short_description == "متن تازه"
    assert product.status == Product.Status.UNAVAILABLE, "taken off sale, and it stays off"
    assert product.usage_notes == "از این پس با ایمیل خودتان وارد شوید."
    assert section.body == "متن دوم"


def test_two_people_writing_one_text_are_told(client, operator, catalogue):  # noqa: F811
    product = catalogue["live"]
    data = form_of(client, change_url(product))
    Product.objects.filter(pk=product.pk).update(short_description="متن تازه")
    data["short_description"] = ["متن من"]

    refused = client.post(change_url(product), data)

    assert refused.status_code == 200
    assert CHANGED in text_of(refused) and "متن تازه" in text_of(refused)
    assert client.post(change_url(product), form_of_response(refused, "")).status_code == 302
    product.refresh_from_db()
    assert product.short_description == "متن من"


@pytest.mark.parametrize("typed", ["0", "-1000"])
def test_a_plan_is_never_sold_for_nothing(client, plan_form, typed):
    plan, url, data, prefix = plan_form
    data[f"{prefix}sale_price"] = [typed]

    response = client.post(url, data)

    assert response.status_code == 200
    assert "قیمت فروش باید بیشتر از صفر باشد." in text_of(response)
    plan.refresh_from_db()
    assert plan.sale_price == Decimal("200000")


def test_a_plan_already_priced_at_zero_reads_as_a_loss(client, operator, catalogue):  # noqa: F811
    catalogue["live"].plans.update(sale_price=Decimal("0"), cost_price=Decimal("150000"))

    body = client.get(reverse("admin:catalog_plan_changelist")).content.decode()

    loss = re.search(r'<span class="panel-loss">([^<]*)</span>', body)
    assert loss and loss[1] == "ضرر ۱۵۰,۰۰۰ تومان"
