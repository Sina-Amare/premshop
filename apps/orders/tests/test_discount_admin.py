"""A discount code says in words what it does, in the list, on its page and while it is typed."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Event

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from apps.accounts.models import User
from apps.catalog.models import Plan, Product
from apps.catalog.tests.test_admin import form_of
from apps.orders import discount_words
from apps.orders.models import DiscountCode
from apps.orders.services import OrderLine, place_order

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(client):
    user = User.objects.create_superuser("codes@example.test")
    client.force_login(user)
    return user


def code(**changes):
    facts = {"code": "NOROOZ", "kind": "percent", "value": Decimal(10), "is_active": True}
    return DiscountCode(**{**facts, **changes})


def html_words(response):
    return " ".join(re.sub(r"<[^>]+>", " ", response.content.decode()).split())


def words(**changes):
    with translation.override("fa"):
        return " ".join(discount_words.of_code(code(**changes)))


def test_a_code_in_sentences():
    assert words().startswith("۱۰ درصد از قیمت همه‌ی محصولات کم می‌کند.")
    assert "تعداد استفاده محدود نیست." in words()
    fixed = words(kind="fixed", value=Decimal(50000), max_uses=100, per_user_limit=1)
    assert "۵۰,۰۰۰ تومان از جمع سفارش کم می‌کند." in fixed
    assert "در کل ۱۰۰ بار کار می‌کند و هر مشتری حداکثر ۱ بار" in fixed
    assert "فقط برای سفارش‌های ۲۰۰,۰۰۰ تومان به بالا." in words(min_order_amount=Decimal(200000))
    assert "مشتری نمی‌تواند از آن استفاده کند" in words(is_active=False)


def test_the_state_of_a_code_in_one_word():
    now = timezone.now()
    day = timedelta(days=1)
    with translation.override("fa"):
        read = [
            discount_words.state(code(**changes), now)[0]
            for changes in (
                {},
                {"is_active": False},
                {"valid_until": now - day},
                {"valid_from": now + day},
                {"max_uses": 5, "used_count": 5},
            )
        ]
    assert read == ["فعال", "غیرفعال", "تمام شده", "هنوز شروع نشده", "ظرفیت تمام شده"]


def test_the_list_and_the_page_read_like_the_code_itself(client, owner):
    saved = code(max_uses=20, used_count=3)
    saved.save()
    row = client.get(reverse("admin:orders_discountcode_changelist")).content.decode()
    # What it is taken from stands beside the amount: a code for one product read like any other.
    assert "۱۰ درصد، همه‌ی محصولات" in row and "۳ از ۲۰ بار" in row and "بدون پایان" in row
    assert re.search(r'panel-pill" data-tone="done">فعال</span>', row)
    page = client.get(reverse("admin:orders_discountcode_change", args=[saved.pk])).text
    assert "۱۰ درصد از قیمت همه‌ی محصولات کم می‌کند." in page
    # The groups follow the order one thinks in.
    names = ["کد و مقدار تخفیف", "محصولات این کد", "محدودیت استفاده", "زمان اعتبار"]
    places = [page.index(name) for name in names]
    assert places == sorted(places)


def test_the_summary_follows_the_form_and_saves_nothing(client, owner):
    url = reverse("admin:orders_discountcode_summary")
    typed = {"code": "SAVE", "kind": "percent", "value": "۱۵", "scope": "all", "is_active": "on"}
    body = client.post(url, typed).content.decode()
    assert "۱۵ درصد از قیمت همه‌ی محصولات کم می‌کند." in body
    # A figure that is still wrong is left out instead of being promised.
    assert "درصد از قیمت" not in client.post(url, {**typed, "value": "0"}).content.decode()
    assert not DiscountCode.objects.exists()
    assert client.get(url).status_code == 405


@pytest.mark.parametrize(
    "wrong, unsaid",
    [
        ({"valid_until_0": "1410/12/29"}, "بدون پایان"),
        (
            {
                "valid_from_0": "1410/12/29",
                "valid_from_1": "10:00",
                "valid_until_0": "1410/01/01",
                "valid_until_1": "10:00",
            },
            "تاریخ پایان ندارد",
        ),
        ({"max_uses": "0"}, "تعداد استفاده محدود نیست"),
        ({"per_user_limit": "-3"}, "تعداد استفاده محدود نیست"),
    ],
)
def test_a_wrong_field_is_not_read_as_no_limit(client, owner, wrong, unsaid):
    """Beside a red field, the summary promised a code with no end and no limit."""
    url = reverse("admin:orders_discountcode_summary")
    typed = {"code": "SAVE", "kind": "percent", "value": "15", "scope": "all", "is_active": "on"}
    whole = client.post(url, typed).content.decode()
    assert "تاریخ پایان ندارد" in whole and "تعداد استفاده محدود نیست" in whole, "positive control"

    body = client.post(url, {**typed, **wrong}).content.decode()

    assert unsaid not in body
    assert "۱۵ درصد از قیمت همه‌ی محصولات کم می‌کند." in body


def posted(client, url, **typed):
    data = form_of(client, url, "discountcode_form")
    return client.post(url, {**data, **typed})


def test_a_refused_code_still_says_what_was_typed(client, owner):
    page = posted(client, reverse("admin:orders_discountcode_add"), code="AB", value="15")

    assert page.status_code == 200
    body = page.content.decode()
    assert "کد باید ۴ تا ۸ حرف انگلیسی یا عدد باشد." in body
    assert "۱۵ درصد از قیمت همه‌ی محصولات کم می‌کند." in body


def test_a_long_code_is_refused_and_not_cut(client, owner):
    url = reverse("admin:orders_discountcode_add")
    body = client.get(url).content.decode()
    box = re.search(r'<input[^>]*name="code"[^>]*>', body)
    assert box and "maxlength" not in box[0], "the browser stopped taking letters in silence"
    assert "۴ تا ۸ حرف انگلیسی یا عدد." in body

    refused = posted(client, url, code="NOWRUZ1405", value="15")

    assert refused.context["adminform"].form.errors["code"] == [
        "کد باید ۴ تا ۸ حرف انگلیسی یا عدد باشد."
    ]
    assert not DiscountCode.objects.exists()


def test_an_end_in_the_past_is_refused_only_when_it_is_typed_now(client, owner):
    refused = posted(
        client,
        reverse("admin:orders_discountcode_add"),
        code="WINTER",
        value="15",
        valid_until_0="1404/12/29",
        valid_until_1="23:59",
    )
    assert refused.context["adminform"].form.errors["valid_until"] == ["این تاریخ گذشته است."]

    ended = code(valid_until=timezone.now() - timedelta(days=30))
    ended.save()
    saved = posted(client, reverse("admin:orders_discountcode_change", args=[ended.pk]), value="20")
    assert saved.status_code == 302, saved.context["adminform"].form.errors
    ended.refresh_from_db()
    assert ended.value == 20


def test_a_day_the_month_does_not_have_is_named_with_its_field(client, owner):
    url = reverse("admin:orders_discountcode_add")
    data = form_of(client, url, "discountcode_form")
    data |= {"code": "NOROOZ", "value": "10", "valid_until_0": "۱۴۰۴/۱۲/۳۰"}

    refused = client.post(url, data)

    said = html_words(refused)
    assert "پایان اعتبار: این روز در تقویم نیست. آخرین روز این ماه ۱۴۰۴/۱۲/۲۹ است." in said


def test_a_fixed_code_on_some_products_says_it_is_taken_off_once(buyer, plan):
    other = Product.objects.create(
        category=plan.product.category,
        name="سرویس دوم",
        slug="second",
        delivery_type=plan.product.delivery_type,
        status=Product.Status.ACTIVE,
    )
    second = Plan.objects.create(
        product=other,
        title="۱ ماهه",
        cost_price=Decimal(100),
        sale_price=Decimal(200000),
        input_type="none",
        telegram_required=False,
    )
    fixed = code(kind="fixed", value=Decimal(50000), scope="selected")
    fixed.save()
    fixed.products.set([plan.product, other])

    with translation.override("fa"):
        said = discount_words.of_code(fixed)[0]
    assert said.startswith("در هر سفارش، یک بار ۵۰,۰۰۰ تومان از جمع این محصولات کم می‌کند: ")

    order = place_order(
        user=buyer, lines=[OrderLine(plan, 1), OrderLine(second, 1)], discount_code=fixed.code
    )
    assert order.discount_amount == Decimal(50000)
    assert order.total_amount == order.subtotal - Decimal(50000)


def test_the_summary_keeps_the_forms_permissions_and_its_token(client, owner):
    url = reverse("admin:orders_discountcode_summary")
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(owner)
    assert strict.post(url, {"value": "5"}).status_code == 403
    reader = User.objects.create_user("code-reader@example.test", is_staff=True)
    reader.user_permissions.add(Permission.objects.get(codename="view_discountcode"))
    client.force_login(reader)
    assert client.post(url, {"value": "5"}).status_code == 403


def test_an_empty_list_says_what_a_code_is_for(client, owner):
    body = client.get(reverse("admin:orders_discountcode_changelist")).content.decode()
    assert "یک کد بسازید تا مشتری هنگام پرداخت آن را وارد کند و تخفیف بگیرد." in body
    assert re.search(r'href="/admin/orders/discountcode/add/[^"]*"[^>]*>\s*افزودن کد تخفیف', body)


def test_more_codes_cost_no_more_queries(client, owner):
    counts = []
    for start, stop in ((0, 3), (3, 15)):
        for number in range(start, stop):
            code(code=f"CODE{number}").save()
        with CaptureQueriesContext(connection) as queries:
            client.get(reverse("admin:orders_discountcode_changelist"))
        counts.append(len(queries))
    assert counts[0] == counts[1]


@pytest.mark.django_db(transaction=True)
def test_saving_an_old_page_and_a_checkout_do_not_wait_for_each_other(client, owner, buyer, plan):
    """Checkout takes the products and then the code. The save of a page opened before a product
    was added to the code came back for that product with the code already in hand."""
    added = Product.objects.create(
        category=plan.product.category,
        name="سرویس دوم",
        slug="second",
        status=Product.Status.ACTIVE,
    )
    bought = Plan.objects.create(
        product=added,
        title="۱ ماهه",
        cost_price=Decimal(100),
        sale_price=Decimal(200000),
        input_type="none",
        telegram_required=False,
    )
    saved = code(scope="selected")
    saved.save()
    saved.products.set([plan.product])
    url = reverse("admin:orders_discountcode_change", args=[saved.pk])
    old_page = form_of(client, url, "discountcode_form")
    newer_page = form_of(client, url, "discountcode_form")
    newer_page["products"] = [str(plan.product_id), str(added.pk)]
    assert client.post(url, newer_page).status_code == 302
    old_page["max_uses"] = ["50"]
    panel_has_the_code, checkout_has_the_product = Event(), Event()

    def locks(sql, model):
        return "FOR UPDATE" in sql and f'FROM "{model._meta.db_table}"' in sql

    def in_the_panel(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if locks(sql, DiscountCode) and not panel_has_the_code.is_set():
            # Sooner than PostgreSQL looks for a deadlock, which ends either side.
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '500ms'")
            panel_has_the_code.set()
            assert checkout_has_the_product.wait(10)
        return result

    def in_the_checkout(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if locks(sql, Product):
            checkout_has_the_product.set()
        return result

    def buy():
        try:
            assert panel_has_the_code.wait(10)
            with connection.execute_wrapper(in_the_checkout):
                return place_order(
                    user=buyer, lines=[OrderLine(bought, 1)], discount_code=saved.code
                )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        checkout = pool.submit(buy)
        with connection.execute_wrapper(in_the_panel):
            response = client.post(url, old_page)
        order = checkout.result(timeout=20)

    assert response.status_code == 302
    assert order.discount_amount == Decimal(20000)
    saved.refresh_from_db()
    assert (saved.max_uses, saved.used_count) == (50, 1)
    assert set(saved.products.all()) == {plan.product, added}


def test_a_mistake_on_a_used_code_is_named_and_what_was_typed_stays(client, owner, buyer, plan):
    used = code(value=Decimal(10))
    used.save()
    place_order(user=buyer, lines=[OrderLine(plan, 1)], discount_code=used.code)

    refused = posted(
        client, reverse("admin:orders_discountcode_change", args=[used.pk]), value="500"
    )

    assert refused.status_code == 200
    assert "value" in refused.context["adminform"].form.errors
    assert re.search(r'<input[^>]*name="value"[^>]*value="500"', refused.content.decode())
