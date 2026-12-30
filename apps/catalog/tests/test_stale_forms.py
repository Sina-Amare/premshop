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
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.backends import CODE_SIGN_IN
from apps.accounts.models import User
from apps.catalog.admin import PlanForm
from apps.catalog.models import Banner, Plan, Product, ProductSection, ProductSpec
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

CHANGED = "این قسمت در همین فاصله عوض شده و الان این است:"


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


@pytest.mark.parametrize("plan_form", ["the plan's page"], indirect=True)
def test_a_plan_deleted_while_its_page_is_saved_is_said(client, plan_form, monkeypatch):
    plan, url, data, _prefix = plan_form
    locked = PlanForm.locked_row

    def too_late(form):
        Plan.objects.filter(pk=plan.pk).delete()
        return locked(form)

    monkeypatch.setattr(PlanForm, "locked_row", too_late)
    answer = client.post(url, data | {"_save": ["1"]})
    assert answer.status_code == 200
    assert "صفحه را دوباره باز کنید" in answer.content.decode()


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


def test_a_refused_page_shows_the_cost_the_next_save_keeps(client, plan_form):
    """The old cost stood beside the typed price, so a sale at a loss read as a profit."""
    plan, url, data, prefix = plan_form
    Plan.objects.filter(pk=plan.pk).update(
        sale_price=Decimal("250000"), cost_price=Decimal("210000")
    )
    data[f"{prefix}sale_price"] = ["190000"]

    second = form_of_response(client.post(url, data), url)

    assert second[f"{prefix}cost_price"] == ["210000"]
    assert second[f"{prefix}sale_price"] == ["190000"], "what was typed stays in its own box"
    # Told of the newer cost, the operator may replace it, with the older figure too.
    second[f"{prefix}cost_price"] = data[f"{prefix}cost_price"]
    assert client.post(url, second).status_code == 302
    plan.refresh_from_db()
    assert [f"{plan.cost_price:.0f}"] == data[f"{prefix}cost_price"]
    assert plan.sale_price == Decimal("190000")


def test_a_discount_above_a_price_lowered_meanwhile_is_no_dead_end(client, plan_form):
    """Refused for a sale price that no box showed, on every save, whatever was typed."""
    plan, url, data, prefix = plan_form
    opened = data[f"{prefix}sale_price"]
    lowered = plan.sale_price - 20_000
    Plan.objects.filter(pk=plan.pk).update(sale_price=lowered)
    data[f"{prefix}promo_price"] = [f"{plan.sale_price - 10_000:.0f}"]

    refused = client.post(url, data)

    assert refused.status_code == 200
    second = form_of_response(refused, url)
    assert second[f"{prefix}sale_price"] == [f"{lowered:.0f}"]
    second[f"{prefix}sale_price"] = opened
    again = client.post(url, second)
    assert again.status_code == 302, text_of(again)
    plan.refresh_from_db()
    assert [f"{plan.sale_price:.0f}"] == opened
    assert plan.promo_price == plan.sale_price - 10_000


def test_a_product_whose_notes_were_cleared_meanwhile_can_be_published(
    client, operator, catalogue  # noqa: F811
):
    """The page asked for the notes on every save, above a box that still showed them."""
    product = catalogue["draft"]
    Product.objects.filter(pk=product.pk).update(usage_notes="با ایمیل خودتان وارد شوید.")
    data = form_of(client, change_url(product))
    Product.objects.filter(pk=product.pk).update(usage_notes="")

    refused = client.post(change_url(product), data | {"status": ["active"]})

    assert "usage_notes" in refused.context["adminform"].form.errors
    second = form_of_response(refused, "")
    assert second["usage_notes"] == [""]
    second["usage_notes"] = data["usage_notes"]
    again = client.post(change_url(product), second)
    assert "usage_notes" not in (again.context["adminform"].form.errors if again.context else {})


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
    assert "در همین فاصله، ۱ ردیف از این بخش حذف شده است" in said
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


def test_a_refused_code_shows_the_newer_number_and_kind(client, operator):  # noqa: F811
    code = discount(kind="fixed", value=50)
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    DiscountCode.objects.filter(pk=code.pk).update(kind="percent", value=40)

    refused = client.post(url, data | {"max_uses": ["0"]})

    assert refused.status_code == 200
    second = FormFields.read(refused.content.decode(), "discountcode_form")
    assert (second["kind"], second["value"]) == (["percent"], ["40"])
    assert "۴۰ درصد" in text_of(refused), "the summary and the boxes say the same"


def test_two_people_making_the_same_change_are_not_asked(client, operator):  # noqa: F811
    code = discount(kind="fixed", value=50)
    url = reverse("admin:orders_discountcode_change", args=[code.pk])
    data = form_of(client, url, "discountcode_form")
    DiscountCode.objects.filter(pk=code.pk).update(kind="percent", value=60)
    data |= {"kind": ["percent"], "value": ["60"]}

    assert client.post(url, data).status_code == 302
    code.refresh_from_db()
    assert (code.kind, code.value) == ("percent", 60)


# --- A box the page was opened without, and a row without its mark ---------------------------


@pytest.fixture(params=["Adobe Creative Cloud", "ادوبی"])
def page_of_a_product_unpublished_since(request, client, operator, catalogue):  # noqa: F811
    """(product, posted data) of a page without the box of the address: it was opened while the
    product was published. The first name gives another address, the second gives none."""
    product = catalogue["live"]
    Product.objects.filter(pk=product.pk).update(name=request.param, slug="adobe-cc")
    data = form_of(client, change_url(product))
    assert "slug" not in data
    client.post(
        reverse("admin:catalog_product_changelist"),
        {"action": "unpublish", "_selected_action": [str(product.pk)]},
    )
    product.refresh_from_db()
    assert product.status == Product.Status.DRAFT
    return product, data


def test_a_product_unpublished_meanwhile_keeps_its_address(
    client, page_of_a_product_unpublished_since
):
    product, data = page_of_a_product_unpublished_since
    data["usage_notes"] = ["متن تازه"]

    response = client.post(change_url(product), data)

    assert response.status_code == 302, text_of(response)
    product.refresh_from_db()
    assert (product.slug, product.usage_notes) == ("adobe-cc", "متن تازه")
    assert product.status == Product.Status.DRAFT


def refused_for_its_quantity(client: Client, product: Product, data: dict[str, Any]) -> Any:
    """The boxes of the page that comes back, with the quantity put right."""
    box = f"{plan_prefix(data, product.plans.get())}-max_quantity"
    refused = client.post(change_url(product), data | {box: ["abc"]})
    assert refused.status_code == 200
    return form_of_response(refused, "") | {box: ["4"]}


@pytest.mark.parametrize("typed", [None, "adobe-all"])
def test_a_refused_page_shows_the_address_it_was_opened_without(
    client, page_of_a_product_unpublished_since, typed
):
    product, data = page_of_a_product_unpublished_since
    second = refused_for_its_quantity(client, product, data)
    assert second["slug"] == ["adobe-cc"], "an empty box reads as a product without an address"
    if typed:
        second["slug"] = [typed]

    response = client.post(change_url(product), second)

    assert response.status_code == 302, text_of(response)
    product.refresh_from_db()
    assert product.slug == (typed or "adobe-cc")


def test_an_address_cleared_on_a_refused_page_is_made_from_the_name(
    client, page_of_a_product_unpublished_since
):
    """As the words under the box say, and only a Latin name gives one."""
    product, data = page_of_a_product_unpublished_since
    second = refused_for_its_quantity(client, product, data) | {"slug": [""]}

    response = client.post(change_url(product), second)

    product.refresh_from_db()
    if product.name == "Adobe Creative Cloud":
        assert (response.status_code, product.slug) == (302, "adobe-creative-cloud")
    else:
        assert (response.status_code, product.slug) == (200, "adobe-cc")
        assert "slug" in response.context["adminform"].form.errors


def test_the_address_a_refused_page_shows_is_guarded_like_the_other_boxes(
    client, page_of_a_product_unpublished_since
):
    product, data = page_of_a_product_unpublished_since
    second = refused_for_its_quantity(client, product, data)
    Product.objects.filter(pk=product.pk).update(slug="adobe-now")

    refused = client.post(change_url(product), second | {"slug": ["adobe-all"]})

    assert refused.status_code == 200
    assert f"{CHANGED} adobe-now." in text_of(refused)
    assert client.post(change_url(product), second).status_code == 302
    product.refresh_from_db()
    assert product.slug == "adobe-now"


def test_a_refused_page_without_the_address_does_not_answer_for_it(
    client, operator, catalogue  # noqa: F811
):
    """Opened with the box, refused while the product is published, saved once it is a draft."""
    product = catalogue["draft"]
    Product.objects.filter(pk=product.pk).update(name="Adobe Creative Cloud", slug="adobe-cc")
    data = form_of(client, change_url(product))
    assert data["slug"] == ["adobe-cc"]
    Product.objects.filter(pk=product.pk).update(status=Product.Status.ACTIVE)
    second = refused_for_its_quantity(client, product, data)
    assert "slug" not in second
    Product.objects.filter(pk=product.pk).update(status=Product.Status.DRAFT)

    response = client.post(change_url(product), second)

    assert response.status_code == 302, text_of(response)
    product.refresh_from_db()
    assert product.slug == "adobe-cc"


@pytest.mark.parametrize("published", [True, False])
def test_a_refused_page_shows_the_switch_it_was_opened_without(client, published):
    editor = User.objects.create_user("editor@example.test", "x", is_staff=True)
    allowed = Permission.objects.filter(content_type__app_label="cms")
    editor.user_permissions.set(allowed.filter(codename__in=("view_page", "change_page")))
    client.force_login(editor)
    page = Page.objects.first() or Page.objects.create(slug="terms", title="قوانین")
    Page.objects.filter(pk=page.pk).update(is_published=False, body="متن", description="خلاصه")
    url = reverse("admin:cms_page_change", args=[page.pk])
    data = form_of(client, url, "page_form")
    editor.user_permissions.add(allowed.get(codename="publish_page"))
    Page.objects.filter(pk=page.pk).update(is_published=True)

    refused = client.post(url, data | {"title": [""]})

    assert refused.status_code == 200
    second = FormFields.read(refused.content.decode(), "page_form") | {"title": ["قوانین تازه"]}
    assert second["is_published"] == ["on"], "the page is on the shop, and its switch was off"
    if not published:
        del second["is_published"]
    response = client.post(url, second)
    assert response.status_code == 302, text_of(response)
    page.refresh_from_db()
    assert (page.title, page.is_published) == ("قوانین تازه", published)


def test_a_row_sent_without_its_mark_keeps_the_place_it_was_sent_with(
    client, operator, catalogue  # noqa: F811
):
    product = catalogue["live"]
    for place, title in enumerate(("یک", "دو", "سه")):
        ProductSpec.objects.create(product=product, title=title, value="۱", sort_order=place)
    data = form_of(client, change_url(product))
    assert data["specs-2-form_mark"] != [""]
    data |= {"specs-0-sort_order": ["1"], "specs-1-sort_order": ["0"], "specs-2-form_mark": [""]}

    response = client.post(change_url(product), data)

    assert response.status_code == 302, text_of(response)
    order = product.specs.order_by("sort_order").values_list("title", "sort_order")
    assert list(order) == [("دو", 0), ("یک", 1), ("سه", 2)]


# --- A customer's account -------------------------------------------------------------------


def account(**changes: Any) -> tuple[User, str]:
    user = User.objects.create_user(phone="09121112233", is_verified=True, **changes)
    return user, reverse("admin:accounts_user_change", args=[user.pk])


def account_form(client: Client, url: str) -> dict[str, list[str]]:
    return {**form_of(client, url, "user_form"), "own_password": ["x"]}


def test_an_account_turned_off_meanwhile_stays_off(client, operator):  # noqa: F811
    user, url = account(is_staff=True)
    old_page, newer_page = (account_form(client, url) for _ in range(2))
    del newer_page["is_active"], newer_page["is_staff"]
    assert client.post(url, newer_page).status_code == 302
    old_page["phone"] = ["09124445566"]

    response = client.post(url, old_page)

    assert response.status_code == 302, text_of(response)
    user.refresh_from_db()
    assert not user.is_active and not user.is_staff, "the old page let the person back in"
    assert (user.phone, user.is_verified) == ("09124445566", False)


def test_a_number_moved_meanwhile_does_not_go_back_to_the_lost_one(client, operator):  # noqa: F811
    user, url = account()
    old_page, newer_page = (account_form(client, url) for _ in range(2))
    newer_page["phone"] = ["09124445566"]
    assert client.post(url, newer_page).status_code == 302
    User.objects.filter(pk=user.pk).update(is_verified=True)
    del old_page["is_active"]

    response = client.post(url, old_page)

    assert response.status_code == 302, text_of(response)
    user.refresh_from_db()
    assert (user.phone, user.is_verified) == ("09124445566", True)
    assert not user.is_active, "what was asked for is still saved"


@pytest.mark.parametrize(("meanwhile", "words"), [("09129998877", "۰۹۱۲۹۹۹۸۸۷۷"), (None, "خالی")])
def test_two_people_moving_one_account_are_told(client, operator, meanwhile, words):  # noqa: F811
    user, url = account()
    data = account_form(client, url)
    User.objects.filter(pk=user.pk).update(phone=meanwhile)
    data["phone"] = ["09124445566"]

    refused = client.post(url, data)

    assert refused.status_code == 200
    assert f"{CHANGED} {words}." in text_of(refused)
    user.refresh_from_db()
    assert user.phone == meanwhile
    second = {**FormFields.read(refused.content.decode(), "user_form"), "own_password": ["x"]}
    assert client.post(url, second).status_code == 302
    user.refresh_from_db()
    assert user.phone == "09124445566"


@pytest.mark.parametrize("change", ["turned off", "moved to a new number"])
def test_a_change_on_an_opened_page_still_signs_the_person_out(
    client, operator, change  # noqa: F811
):
    user, url = account()
    person = Client()
    person.force_login(user, backend=CODE_SIGN_IN)
    assert person.get(reverse("account")).status_code == 200
    data = account_form(client, url)
    assert data["form_mark"] != [""]
    if change == "turned off":
        del data["is_active"]
    else:
        data["phone"] = ["09124445566"]

    assert client.post(url, data).status_code == 302

    assert person.get(reverse("account")).status_code == 302
