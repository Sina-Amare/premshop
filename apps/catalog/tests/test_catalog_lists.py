"""The product, plan, category and banner lists, and what a delete says before it happens.

A row has to answer what the list is opened for without opening the row, two products of one
name have to be told apart, and the supplier column belongs to the owner alone. Deleting
says in sentences what is lost, because Django's list of stored names does not.
"""

from __future__ import annotations

import re
from datetime import timedelta
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.cart.models import Cart, CartItem
from apps.catalog.models import (
    Banner,
    Category,
    Plan,
    PlanSupplierLink,
    Product,
    ProductQuestion,
    ProductSection,
    ProductSpec,
    SupplierSnapshot,
)
from apps.catalog.tests.test_admin import catalogue, form_of, operator, plan_prefix  # noqa: F401
from apps.catalog.tests.test_catalog_way_back import helper  # noqa: F401
from apps.catalog.tests.test_plan_matching import make_offer
from apps.core.panel_links import RETURN_PARAM
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.conftest import encryption_keys as encryption_keys

pytestmark = pytest.mark.django_db

PRODUCTS = "admin:catalog_product_changelist"
PLANS = "admin:catalog_plan_changelist"


def body_rows(body: str) -> list[str]:
    return [row for row in re.findall(r"<tr\b.*?</tr>", body, re.S) if "<td" in row]


def cell(body: str, column: str, row: str) -> str:
    """The text and links of one column in the row that names `row`."""
    for found in body_rows(body):
        if row in found:
            match = re.search(
                rf'<td class="[^"]*\bfield-{column}\b[^"]*"[^>]*>(.*?)</td>', found, re.S
            )
            assert match, f"no column {column}"
            return unescape(match.group(1))
    raise AssertionError(f"no row says {row}")


def words(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def link(html: str) -> str:
    found = re.search(r'href="([^"]*)"', html)
    assert found, html
    return found.group(1)


def test_two_products_of_one_name_are_told_apart(client, operator, catalogue):  # noqa: F811
    category = catalogue["live"].category
    for slug in ("chatgpt-plus", "chatgpt-plus-shared"):
        product = Product.objects.create(category=category, name="ChatGPT Plus", slug=slug)
        Plan.objects.create(product=product, title="۱ ماهه", cost_price=1, sale_price=2)

    for page in (PRODUCTS, PLANS):
        body = client.get(reverse(page), {"q": "ChatGPT"}).content.decode()
        rows = [words(row) for row in body_rows(body)]
        assert len(rows) == 2, page
        assert sum("chatgpt-plus-shared" in row for row in rows) == 1, rows
        assert len(set(rows)) == 2, rows


def test_a_product_row_says_what_is_missing_and_opens_the_first_of_it(
    client, operator, catalogue  # noqa: F811
):
    ProductSpec.objects.create(product=catalogue["live"], title="نوع", value="اشتراکی")
    Product.objects.filter(slug="draft").update(aliases="", usage_notes="")
    listing = f"{reverse(PRODUCTS)}?q=dra"

    body = client.get(listing).content.decode()

    missing = cell(body, "missing", 'class="field-product')
    assert words(missing) == "۲ مورد ناقص"
    target = urlsplit(link(missing))
    assert target.fragment == "id_aliases"
    assert parse_qs(target.query)["_changelist_filters"] == ["q=dra"]
    whole = client.get(reverse(PRODUCTS), {"q": "live"}).content.decode()
    assert words(cell(whole, "missing", 'class="field-product')) == "ندارد"


@pytest.mark.parametrize(
    "plan, section, place",
    [
        ({"is_available": False}, "متن", "plans-group"),
        ({"input_type": "unreviewed", "telegram_required": None}, "متن", "plans-group"),
        ({}, "[تصمیم مالک]", "sections-group"),
    ],
)
def test_what_is_missing_in_a_row_of_the_product_opens_those_rows(
    client, operator, catalogue, plan, section, place  # noqa: F811
):
    product = catalogue["live"]
    Plan.objects.filter(product=product).update(**{"is_available": True} | plan)
    ProductSection.objects.create(product=product, kind="benefits", title="امکانات", body=section)

    body = client.get(reverse(PRODUCTS), {"q": "live"}).content.decode()

    target = link(cell(body, "missing", 'class="field-product'))
    assert urlsplit(target).fragment == place
    assert f'id="{place}"' in client.get(target).content.decode()


@pytest.mark.parametrize(
    "fields, status, state, sale",
    [
        ({}, "active", "در حال فروش", "open"),
        ({"is_available": False}, "active", "فروش متوقف", "stopped"),
        ({"stock_quantity": 0}, "active", "موجودی تمام شده", "sold_out"),
        ({"input_type": "unreviewed"}, "active", "اطلاعات فعال‌سازی مشخص نشده", "undecided"),
        ({}, "draft", "محصول: پیش‌نویس", "product"),
        ({}, "unavailable", "محصول: ناموجود", "product"),
    ],
)
def test_a_plan_row_says_why_it_is_not_for_sale_and_only_that_filter_finds_it(
    client, operator, catalogue, fields, status, state, sale  # noqa: F811
):
    """The filter «باز» also found the plans of a draft, which nobody can buy."""
    product = catalogue["live"]
    Product.objects.filter(pk=product.pk).update(status=status)
    Plan.objects.filter(product=product).update(**fields or {"is_available": True})

    body = client.get(reverse(PLANS), {"q": "live"}).content.decode()

    assert words(cell(body, "sale_state", 'class="field-plan')) == state
    found = {
        value
        for value in ("open", "stopped", "sold_out", "undecided", "product")
        if client.get(reverse(PLANS), {"q": "live", "sale": value}).context["cl"].result_count
    }
    assert found == {sale}


def test_the_supplier_column_leads_there_and_back_to_the_same_list(
    client, operator, catalogue  # noqa: F811
):
    plan = catalogue["live"].plans.get()
    for page, column in ((PRODUCTS, "supply_source"), (PLANS, "supply_source")):
        listing = f"{reverse(page)}?q=live"
        bare = cell(client.get(listing).content.decode(), column, "live")
        target = urlsplit(link(bare))
        assert target.path == reverse("admin:catalog_product_supplier_offers")
        assert parse_qs(target.query) == {"plan": [str(plan.pk)], RETURN_PARAM: [listing]}
    PlanSupplierLink.objects.create(plan=plan, supplier_item=make_offer("GPT 1M"), priority=1)
    for page in (PRODUCTS, PLANS):
        linked = cell(client.get(reverse(page), {"q": "live"}).content.decode(), column, "live")
        manage = reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])
        assert urlsplit(link(linked)).path == manage


def test_the_supplier_filter_finds_the_plans_with_nobody(client, operator, catalogue):  # noqa: F811
    plan = catalogue["live"].plans.get()
    PlanSupplierLink.objects.create(plan=plan, supplier_item=make_offer("GPT 1M"), priority=1)
    empty = Product.objects.create(
        category=catalogue["live"].category, name="بی‌پلن", slug="without-plans"
    )

    def names(page: str, value: str) -> set[str]:
        found = client.get(reverse(page), {"supplier": value}).context["cl"].result_list
        return {row.slug if page == PRODUCTS else row.product.slug for row in found}

    assert names(PLANS, "missing") == names(PRODUCTS, "missing") == {"draft", "gone"}
    assert names(PLANS, "linked") == names(PRODUCTS, "linked") == {"live"}
    assert empty.slug not in names(PRODUCTS, "linked"), "with no plan there is nothing to link"


def test_only_the_owner_sees_suppliers_in_the_lists(client, helper, catalogue):  # noqa: F811
    PlanSupplierLink.objects.create(
        plan=catalogue["live"].plans.get(), supplier_item=make_offer("GPT 1M"), priority=1
    )
    for page in (PRODUCTS, PLANS):
        response = client.get(reverse(page))
        body = response.content.decode()
        assert response.status_code == 200
        assert "field-supply_source" not in body
        assert "/suppliers/" not in body and 'name="supplier"' not in body
        assert client.get(reverse(page), {"supplier": "missing"}).status_code == 302


def test_filters_left_on_all_leave_the_address(client, operator, catalogue):  # noqa: F811
    """A plain form sends every select, and Django would look for the status «»."""
    response = client.get(
        reverse(PRODUCTS), {"q": "live", "status__exact": "", "category__id__exact": ""}
    )

    assert (response.status_code, response.url) == (302, f"{reverse(PRODUCTS)}?q=live")


def test_every_filter_has_a_name_and_keeps_the_others(client, operator, catalogue):  # noqa: F811
    listing = f"{reverse(PRODUCTS)}?status__exact=draft&o=1"
    body = client.get(listing).content.decode()
    tools = body[body.index('id="changelist-search"') :].split("</form>", 1)[0]

    ids = re.findall(r'<(?:select|input type="search")[^>]*\bid="([^"]+)"', tools)
    assert len(ids) >= 4, "positive control: the search and the filters were read"
    for field in ids:
        assert re.search(rf'<label[^>]*for="{field}"[^>]*>\s*[^<\s]', tools), field
    chosen = re.search(r'<select[^>]*name="status__exact".*?</select>', tools, re.S)
    assert chosen and re.search(r'<option value="draft" selected', chosen.group(0))
    order = re.search(r'<select[^>]*name="o".*?</select>', tools, re.S)
    assert order and re.search(r'<option value="1" selected', order.group(0))
    assert re.search(
        r'class="panel-chip" href="\?o=1".*?وضعیت: پیش‌نویس', body, re.S
    ), "the filter that is on says so under the bar, and its own link takes it off"


@pytest.mark.parametrize("owner", [True, False])
@pytest.mark.parametrize("page", [PRODUCTS, PLANS])
def test_a_longer_list_costs_no_more_queries(client, page, owner, request):
    if owner:
        request.getfixturevalue("operator")
    else:
        request.getfixturevalue("helper")
    made = request.getfixturevalue("catalogue")

    def grow(count: int) -> None:
        for _ in range(count):
            number = Product.objects.count()
            product = Product.objects.create(
                category=Category.objects.create(name=f"دسته {number}", slug=f"c{number}"),
                name=f"محصول {number}",
                slug=f"p{number}",
                status=Product.Status.ACTIVE,
            )
            ProductSpec.objects.create(product=product, title="نوع", value="آماده")
            for months in (1, 3):
                plan = Plan.objects.create(
                    product=product, title=f"{months} ماهه", cost_price=1, sale_price=2
                )
                PlanSupplierLink.objects.create(
                    plan=plan, supplier_item=make_offer(f"offer {plan.pk}"), priority=1
                )

    def cost() -> int:
        # Without a filter's options, whose own number follows the categories.
        with CaptureQueriesContext(connection) as queries:
            assert client.get(reverse(page)).status_code == 200
        return len(queries)

    assert made
    grow(2)
    cost()
    few = cost()
    grow(6)
    assert cost() == few


def test_an_empty_list_says_what_belongs_there(client, operator):  # noqa: F811
    for model, sentence in (
        ("product", "محصول"),
        ("plan", "پلن‌ها را در صفحه‌ی هر محصول اضافه می‌کنید"),
        ("category", "هر محصول باید دسته‌بندی داشته باشد"),
        ("banner", "بنر پیامی کوتاه با تصویر و لینک است"),
    ):
        body = client.get(reverse(f"admin:catalog_{model}_changelist")).content.decode()
        assert sentence in body, model
        assert 'id="result_list"' not in body, model


def test_a_search_without_a_match_offers_the_whole_list(client, operator, catalogue):  # noqa: F811
    body = client.get(reverse(PRODUCTS), {"q": "nothing-like-it"}).content.decode()

    assert "پیدا نکردیم" in body
    assert f'href="{reverse(PRODUCTS)}"' in body


@pytest.mark.parametrize("page", ["products", "plans", "product_form"])
def test_no_page_reads_a_suppliers_whole_list_to_name_the_supplier(
    client, operator, catalogue, page  # noqa: F811
):
    """The raw list and the logo came along with every linked plan, megabytes for one page."""
    product = catalogue["live"]
    offer = make_offer("GPT 1M")
    SupplierSnapshot.objects.filter(pk=offer.supplier_id).update(
        display_name="Primary Shop", items=[{"name": "Raw offer"}], avatar_data=b"logo"
    )
    PlanSupplierLink.objects.create(plan=product.plans.get(), supplier_item=offer, priority=1)
    url = {
        "products": reverse(PRODUCTS),
        "plans": reverse(PLANS),
        "product_form": reverse("admin:catalog_product_change", args=[product.pk]),
    }[page]

    with CaptureQueriesContext(connection) as queries:
        response = client.get(url)

    assert response.status_code == 200
    read = [query["sql"] for query in queries if '"catalog_suppliersnapshot"' in query["sql"]]
    assert read, "positive control: the page reads the supplier"
    for column in ("items", "avatar_data"):
        assert not any(f'"catalog_suppliersnapshot"."{column}"' in sql for sql in read), column


def test_the_bar_says_all_rows_are_chosen_in_the_words_of_its_link(
    client, operator, catalogue, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(type(admin.site._registry[Product]), "list_per_page", 2)

    bar = words(client.get(reverse(PRODUCTS)).content.decode())

    assert "انتخاب همه‌ی ۳ محصول" in bar
    assert "همه‌ی ۳ محصول انتخاب شد" in bar


# --- Deleting -------------------------------------------------------------------


def delete_page(client, model: str, pk: int) -> str:
    body = client.get(reverse(f"admin:catalog_{model}_delete", args=[pk])).content.decode()
    return unescape(body[body.index('class="delete-page"') :].split("</section>", 1)[0])


def test_deleting_a_product_says_what_goes_with_it(client, operator, catalogue):  # noqa: F811
    product = catalogue["live"]
    Plan.objects.create(product=product, title="۳ ماهه", cost_price=1, sale_price=2)
    ProductQuestion.objects.create(product=product, question="چیست؟", answer="این است.")
    PlanSupplierLink.objects.create(
        plan=product.plans.first(), supplier_item=make_offer("GPT 1M"), priority=1
    )

    page = delete_page(client, "product", product.pk)

    for sentence in (
        "صفحه‌ی محصول از سایت برداشته می‌شود و لینک آن دیگر باز نمی‌شود.",
        "۲ پلن با قیمت و تخفیف آن حذف می‌شود.",
        "۱ اتصال به تأمین‌کننده حذف می‌شود.",
        "متن‌های صفحه هم حذف می‌شود: ۱ سؤال.",
        "حذف برگشت ندارد.",
    ):
        assert sentence in page, sentence
    # The gentler way, and a way out that is not a delete.
    assert f'{reverse("admin:catalog_product_change", args=[product.pk])}#id_status' in page
    assert "انصراف" in page
    # A draft is not on the site, so nothing is taken from it and there is nothing gentler.
    draft = delete_page(client, "product", catalogue["draft"].pk)
    assert "از سایت برداشته" not in draft and "پیش‌نویس" not in draft


def test_deleting_the_last_plan_says_the_product_cannot_be_bought(
    client, operator, catalogue  # noqa: F811
):
    product = catalogue["live"]
    plan = product.plans.get()
    said = "پلن دیگری برای فروش ندارد"
    assert said in delete_page(client, "plan", plan.pk)

    Plan.objects.create(product=product, title="۳ ماهه", cost_price=1, sale_price=2)
    assert said not in delete_page(client, "plan", plan.pk)


def test_a_cart_does_not_keep_a_plan_and_an_order_does(client, operator, catalogue):  # noqa: F811
    """A signed-in customer's cart never ends, and no page of the panel empties one."""
    plan = catalogue["live"].plans.get()
    Client().post(reverse("cart-add"), {"plan": plan.pk, "quantity": "1"})
    assert CartItem.objects.filter(plan=plan).exists()
    pages = (("plan", plan.pk), ("product", plan.product_id))

    for model, pk in pages:
        page = delete_page(client, model, pk)
        assert "از سبد خرید ۱ مشتری هم برداشته می‌شود." in page and "سفارش ثبت شده" not in page
    unsold = Plan.objects.create(product=plan.product, title="۳ ماهه", cost_price=1, sale_price=2)
    Client().post(reverse("cart-add"), {"plan": unsold.pk, "quantity": "1"})
    gone = client.post(reverse("admin:catalog_plan_delete", args=[unsold.pk]), {"post": "yes"})
    assert gone.status_code == 302 and not CartItem.objects.filter(plan_id=unsold.pk).exists()

    # The same two pages once somebody has bought it, with the cart as it was.
    buyer = User.objects.create_user("buyer@example.test")
    place_order(user=buyer, lines=[OrderLine(plan, 1)])
    for model, pk in pages:
        page = delete_page(client, model, pk)
        assert "سفارش ثبت شده" in page and "سبد خرید" not in page, model
        assert "#id_" in page, "it leads to the switch"

    # Once that is done there is nothing left to press, and the page says so.
    Plan.objects.filter(pk=plan.pk).update(is_available=False)
    Product.objects.filter(pk=plan.product_id).update(status=Product.Status.DRAFT)
    for (model, pk), said in zip(pages, ("فروشش خاموش است", "پیش‌نویس است"), strict=True):
        page = delete_page(client, model, pk)
        assert said in page and "#id_" not in page.split('class="delete-page"', 1)[1], model


def test_the_product_form_says_that_a_plan_left_the_carts(
    client, operator, catalogue  # noqa: F811
):
    product = catalogue["live"]
    plan = Plan.objects.create(product=product, title="۳ ماهه", cost_price=1, sale_price=2)
    CartItem.objects.create(cart=Cart.objects.create(user=operator), plan=plan, quantity=1)
    url = reverse("admin:catalog_product_change", args=[product.pk])
    data = form_of(client, url)
    data[f"{plan_prefix(data, plan)}-DELETE"] = "on"
    page = client.post(url, data, follow=True).content.decode()
    assert not CartItem.objects.exists() and not Plan.objects.filter(pk=plan.pk).exists()
    assert "پلن حذف‌شده از سبد خرید ۱ مشتری هم برداشته شد." in page


def test_of_several_the_page_names_the_ones_that_stay(client, operator, catalogue):  # noqa: F811
    sold, unsold = catalogue["live"], catalogue["draft"]
    plan = sold.plans.get()
    for name in ("first", "second"):
        buyer = User.objects.create_user(f"{name}@example.test")
        place_order(user=buyer, lines=[OrderLine(plan, 1)])
    for model, picked, stays in (
        ("product", [sold.pk, unsold.pk], sold.name),
        ("plan", [plan.pk], str(plan)),
        ("category", [sold.category_id], sold.category.name),
    ):
        page = client.post(
            reverse(f"admin:catalog_{model}_changelist"),
            {"action": "delete_selected", "_selected_action": picked, "post": "yes"},
        ).content.decode()
        listed = page.split('class="delete-page__list"', 1)[1].split("</ul>", 1)[0]
        assert listed.count("<li>") == 1 and stays in listed, model
        assert unsold.name not in listed


def test_a_category_with_products_says_why_it_stays(client, operator, catalogue):  # noqa: F811
    category = catalogue["live"].category

    page = delete_page(client, "category", category.pk)

    assert "دسته‌بندی اصلی ۳ محصول همین است" in page
    assert f"{reverse(PRODUCTS)}?category__id__exact={category.pk}" in page
    assert 'type="submit"' not in page
    client.post(reverse("admin:catalog_category_delete", args=[category.pk]), {"post": "yes"})
    assert Category.objects.filter(pk=category.pk).exists()


def test_deleting_a_banner_says_whether_it_is_on_the_site_now(client, operator):  # noqa: F811
    now = timezone.now()
    showing, planned = (
        Banner.objects.create(
            label=label,
            target="/",
            placement=Banner.Placement.values[0],
            starts_at=now + timedelta(days=days),
            ends_at=now + timedelta(days=days + 5),
        )
        for label, days in (("حالا", -1), ("بعد", 3))
    )

    said = "این بنر همین حالا روی سایت است"
    assert said in delete_page(client, "banner", showing.pk)
    assert said not in delete_page(client, "banner", planned.pk)
    response = client.post(
        reverse("admin:catalog_banner_delete", args=[planned.pk]), {"post": "yes"}
    )
    assert response.status_code == 302 and not Banner.objects.filter(pk=planned.pk).exists()


def test_the_delete_page_keeps_suppliers_from_staff_who_are_not_the_owner(
    client, helper, catalogue  # noqa: F811
):
    product = catalogue["live"]
    PlanSupplierLink.objects.create(
        plan=product.plans.get(), supplier_item=make_offer("GPT 1M"), priority=1
    )
    url = reverse("admin:catalog_product_delete", args=[product.pk])
    assert client.get(url).status_code == 403, "positive control: deleting has its own permission"

    helper.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="catalog", codename__startswith="delete_"
        )
    )
    client.force_login(User.objects.get(pk=helper.pk))
    page = delete_page(client, "product", product.pk)
    assert "۱ پلن" in page, "positive control: the losses are shown"
    assert "تأمین‌کننده" not in page and "GPT 1M" not in page
