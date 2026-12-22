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

from apps.catalog.models import Banner, Plan, Product, ProductSection
from apps.catalog.tests.test_admin import (  # noqa: F401
    FormFields,
    catalogue,
    change_url,
    form_of,
    operator,
    plan_prefix,
)
from apps.cms.models import Page
from apps.orders.models import DiscountCode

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


# --- The other forms of the shop, and the rows around a change ------------------------------


def discount(**changes: Any) -> DiscountCode:
    facts = {"code": "YALDA", "kind": "percent", "value": 10, "is_active": True}
    return DiscountCode.objects.create(**{**facts, **changes})


def test_a_discount_code_switched_off_meanwhile_stays_off(client, operator):  # noqa: F811
    code = discount(value=40)
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    end = timezone.now().replace(microsecond=0) + dt.timedelta(days=1)
    DiscountCode.objects.filter(pk=code.pk).update(is_active=False, value=5, valid_until=end)
    data["max_uses"] = ["50"]

    response = client.post(url, data)

    assert response.status_code == 302, text_of(response)
    code.refresh_from_db()
    assert (code.is_active, code.value, code.valid_until) == (False, 5, end)
    assert code.max_uses == 50, "what was typed is still saved"


def test_two_people_changing_one_discount_are_told(client, operator):  # noqa: F811
    code = discount(value=10)
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    DiscountCode.objects.filter(pk=code.pk).update(value=20)
    data["value"] = ["30"]

    refused = client.post(url, data)

    assert refused.status_code == 200
    assert CHANGED in text_of(refused) and "۲۰" in text_of(refused)
    code.refresh_from_db()
    assert code.value == 20
    second = FormFields.read(refused.content.decode(), "discountcode_form")
    assert client.post(url, second).status_code == 302
    code.refresh_from_db()
    assert code.value == 30


def test_a_code_that_ended_while_its_form_stood_open_still_saves(client, operator):  # noqa: F811
    """The end nobody touched is not «typed now», also where somebody else moved it."""
    code = discount(valid_until=timezone.now() + dt.timedelta(days=3))
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    ended = timezone.now().replace(microsecond=0) - dt.timedelta(minutes=5)
    DiscountCode.objects.filter(pk=code.pk).update(valid_until=ended)
    data["max_uses"] = ["50"]

    response = client.post(url, data)

    assert response.status_code == 302, text_of(response)
    code.refresh_from_db()
    assert (code.valid_until, code.max_uses) == (ended, 50)


def test_the_products_of_a_code_are_compared_with_the_day_it_was_opened(
    client, operator, catalogue  # noqa: F811
):
    code = discount(scope="selected")
    code.products.set([catalogue["live"]])
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    code.products.set([catalogue["draft"]])
    data["max_uses"] = ["50"]

    assert client.post(url, data).status_code == 302

    assert list(code.products.all()) == [catalogue["draft"]]


def test_a_banner_a_category_and_a_page_keep_what_was_saved_meanwhile(
    client, operator, catalogue  # noqa: F811
):
    now = timezone.now().replace(microsecond=0)
    banner = Banner.objects.create(
        placement="home_primary",
        tone="graphite",
        label="یلدا",
        action_label="خرید",
        target="/",
        image_alt="شب یلدا",
        phone_image="banners/a.webp",
        desktop_image="banners/b.webp",
        starts_at=now,
        ends_at=now + dt.timedelta(days=10),
    )
    category = catalogue["live"].category
    text = Page.objects.first() or Page.objects.create(slug="terms", title="قوانین", body="متن")
    sooner = now + dt.timedelta(days=1)
    for record, changed, box, typed in (
        (banner, {"ends_at": sooner}, "label", "شب یلدا"),
        (category, {"name": "نام دوم", "sort_order": 9}, "seo_title", "عنوان"),
        (text, {"body": "متن دوم"}, "title", "عنوان دیگر"),
    ):
        meta = record._meta
        url = reverse(f"admin:{meta.app_label}_{meta.model_name}_change", args=[record.pk])
        data = form_of(client, url, f"{meta.model_name}_form")
        type(record).objects.filter(pk=record.pk).update(**changed)
        data[box] = [typed]

        response = client.post(url, data)

        assert response.status_code == 302, text_of(response)
        record.refresh_from_db()
        assert {name: getattr(record, name) for name in changed} == changed, meta.model_name
        assert getattr(record, box) == typed


def three_plans(product: Product) -> list[Plan]:
    first = product.plans.get()
    Plan.objects.filter(pk=first.pk).update(sort_order=0)
    return [
        first,
        *(
            Plan.objects.create(
                product=product,
                title=title,
                cost_price=Decimal("100000"),
                sale_price=Decimal("150000"),
                sort_order=place,
            )
            for place, title in enumerate(("سه ماهه", "شش ماهه"), 1)
        ),
    ]


def order_of(product: Product) -> list[int]:
    return list(product.plans.order_by("sort_order", "id").values_list("pk", flat=True))


def test_a_page_whose_rows_nobody_dragged_leaves_the_newer_order(
    client, operator, catalogue  # noqa: F811
):
    product = catalogue["live"]
    one, two, three = three_plans(product)
    data = form_of(client, change_url(product))
    for place, plan in enumerate((three, one, two)):
        Plan.objects.filter(pk=plan.pk).update(sort_order=place)
    data["usage_notes"] = ["متن تازه"]

    assert client.post(change_url(product), data).status_code == 302

    assert order_of(product) == [three.pk, one.pk, two.pk]


def test_the_last_arrangement_of_the_rows_stands_whole(client, operator, catalogue):  # noqa: F811
    """A row that kept its own number in the drag still belongs to the new arrangement."""
    product = catalogue["live"]
    one, two, three = three_plans(product)
    data = form_of(client, change_url(product))
    for place, plan in enumerate((three, one, two)):
        Plan.objects.filter(pk=plan.pk).update(sort_order=place)
    for place, plan in enumerate((two, one, three)):
        data[f"{plan_prefix(data, plan)}-sort_order"] = [str(place)]

    assert client.post(change_url(product), data).status_code == 302

    assert order_of(product) == [two.pk, one.pk, three.pk]


def test_a_plan_added_meanwhile_stays_and_a_deleted_one_does_not_come_back(
    client, operator, catalogue  # noqa: F811
):
    product = catalogue["live"]
    one, two, three = three_plans(product)
    data = form_of(client, change_url(product))
    two.delete()
    added = Plan.objects.create(
        product=product, title="یک ساله", cost_price=1000, sale_price=2000, sort_order=5
    )
    data["usage_notes"] = ["متن تازه"]

    refused = client.post(change_url(product), data)

    assert refused.status_code == 200, "the page says a plan of it is gone"
    said = text_of(refused)
    assert "۱ ردیف این بخش از زمان باز کردن فرم حذف شده" in said
    second = FormFields.read(refused.content.decode(), "product_form")
    saved = client.post(change_url(product), second)
    assert saved.status_code == 302, text_of(saved)
    assert order_of(product) == [one.pk, three.pk, added.pk]


def test_a_save_refused_for_another_reason_keeps_the_guard(client, plan_form):
    plan, url, data, prefix = plan_form
    data[f"{prefix}max_quantity"] = ["abc"]
    refused = client.post(url, data)
    assert refused.status_code == 200
    Plan.objects.filter(pk=plan.pk).update(sale_price=Decimal("250000"))
    second = form_of_response(refused, url)
    second[f"{prefix}max_quantity"] = ["4"]

    assert client.post(url, second).status_code == 302

    plan.refresh_from_db()
    assert (plan.sale_price, plan.max_quantity) == (Decimal("250000"), 4)


def test_a_number_typed_for_toman_is_not_saved_as_a_percent(client, operator):  # noqa: F811
    code = discount(kind="fixed", value=50)
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    DiscountCode.objects.filter(pk=code.pk).update(kind="percent")
    data["value"] = ["80"]

    refused = client.post(url, data)

    assert refused.status_code == 200
    said = text_of(refused)
    assert CHANGED in said and "۵۰ درصد" in said
    assert "۸۰ تومان از جمع سفارش کم می‌کند." in said, "the summary reads what is on the screen"
    code.refresh_from_db()
    assert (code.kind, code.value) == ("percent", 50)
    second = FormFields.read(refused.content.decode(), "discountcode_form")
    assert client.post(url, second).status_code == 302
    code.refresh_from_db()
    assert (code.kind, code.value) == ("fixed", 80), "what the page showed is what was saved"


def test_a_number_left_alone_under_a_new_kind_is_not_swapped_for_a_newer_one(
    client,
    operator,  # noqa: F811
):
    code = discount(kind="fixed", value=50)
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    DiscountCode.objects.filter(pk=code.pk).update(value=80)
    data["kind"] = ["percent"]

    refused = client.post(url, data)

    assert refused.status_code == 200, "fifty percent was on the screen, eighty was saved"
    assert CHANGED in text_of(refused) and "۸۰ تومان" in text_of(refused)
    second = FormFields.read(refused.content.decode(), "discountcode_form")
    assert client.post(url, second).status_code == 302
    code.refresh_from_db()
    assert (code.kind, code.value) == ("percent", 50)


def test_two_people_making_the_same_change_are_not_asked(client, operator):  # noqa: F811
    code = discount(kind="fixed", value=50)
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    DiscountCode.objects.filter(pk=code.pk).update(kind="percent", value=60)
    data |= {"kind": ["percent"], "value": ["60"]}

    assert client.post(url, data).status_code == 302
    code.refresh_from_db()
    assert (code.kind, code.value) == ("percent", 60)
