"""A discount code says in words what it does, in the list, on its page and while it is typed."""

import re
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from apps.accounts.models import User
from apps.orders import discount_words
from apps.orders.models import DiscountCode

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(client):
    user = User.objects.create_superuser("codes@example.test")
    client.force_login(user)
    return user


def code(**changes):
    facts = {"code": "NOROOZ", "kind": "percent", "value": Decimal(10), "is_active": True}
    return DiscountCode(**{**facts, **changes})


def words(**changes):
    with translation.override("fa"):
        return " ".join(discount_words.of_code(code(**changes)))


def test_a_code_in_sentences():
    assert words().startswith("۱۰ درصد از قیمت همه‌ی محصولات کم می‌کند.")
    assert "تعداد استفاده محدود نیست." in words()
    fixed = words(kind="fixed", value=Decimal(50000), max_uses=100, per_user_limit=1)
    assert "۵۰,۰۰۰ تومان از جمع سفارش کم می‌کند." in fixed
    assert "در کل ۱۰۰ بار و هر مشتری حداکثر ۱ بار" in fixed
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
    assert read == ["فعال", "غیرفعال", "پایان‌یافته", "هنوز شروع نشده", "ظرفیت تمام شده"]


def test_the_list_and_the_page_read_like_the_code_itself(client, owner):
    saved = code(max_uses=20, used_count=3)
    saved.save()
    row = client.get(reverse("admin:orders_discountcode_changelist")).content.decode()
    assert "۱۰ درصد" in row and "۳ از ۲۰ بار" in row and "بدون پایان" in row
    assert re.search(r'panel-pill" data-tone="done">فعال</span>', row)
    page = client.get(reverse("admin:orders_discountcode_change", args=[saved.pk])).text
    assert "۱۰ درصد از قیمت همه‌ی محصولات کم می‌کند." in page
    # The groups follow the order one thinks in.
    names = ["کد و مقدار تخفیف", "محصولات مشمول", "محدودیت استفاده", "زمان اعتبار"]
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
    assert "با اولین کد، مشتری می‌تواند هنگام پرداخت آن را وارد کند و تخفیف بگیرد." in body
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
