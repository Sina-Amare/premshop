"""What every list of the panel shares: a sidebar that follows the work, one control per
column, and words where Unfold draws signs."""

import re

import pytest
from django.db import connection
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.cms.models import Page

pytestmark = pytest.mark.django_db

GROUPS = ["عملیات روزانه", "فروشگاه", "تأمین و قیمت", "ویترین و تنظیمات", "گزارش و پیام‌ها"]


@pytest.fixture
def owner(client):
    user = User.objects.create_superuser("lists@example.test")
    client.force_login(user)
    return user


def sidebar(body):
    start = body.index('id="nav-sidebar-apps"')
    return body[start : body.index("</nav>", start)]


def test_the_sidebar_groups_follow_the_work_and_mark_the_open_page(client, owner):
    for name in ("orders_order", "payments_payment", "accounts_user", "orders_discountcode"):
        address = reverse(f"admin:{name}_changelist")
        nav = sidebar(client.get(address).text)
        titles = [title.strip() for title in re.findall(r"<h2[^>]*>\s*([^<]+)", nav)]
        assert titles == GROUPS
        current = re.findall(r'<a href="([^"]+)" aria-current="page"', nav)
        assert current == [address]


def test_the_sidebar_shows_only_what_the_account_may_open(client):
    client.force_login(User.objects.create_user("nothing@example.test", is_staff=True))
    nav = client.get(reverse("admin:index")).text
    assert reverse("admin:orders_order_changelist") not in nav
    assert reverse("admin:accounts_user_changelist") not in nav


def test_a_column_name_is_its_one_sort_control(client, owner):
    """A press sorts by that column alone, and the next turns the order round."""
    address = reverse("admin:accounts_user_changelist")

    def head(query=""):
        body = client.get(address + query.replace("&amp;", "&")).text
        return re.search(r"<thead>.*?</thead>", body, re.S).group(0)

    def press(name, shown):
        return head(re.search(rf'<a class="panel-sort" href="([^"]+)">{name}', shown).group(1))

    def sorted_by(shown):
        return re.findall(r'aria-sort="(\w+)">\s*<a class="panel-sort" href="[^"]+">([^<]+)', shown)

    plain = head()
    assert "arrow_circle" not in plain
    assert sorted_by(plain) == [("descending", "تاریخ عضویت")]
    risen = press("کاربر", plain)
    assert sorted_by(risen) == [("ascending", "کاربر")]
    assert sorted_by(press("کاربر", risen)) == [("descending", "کاربر")]
    # Unfold kept the earlier column as a second sort, with an arrow of its own.
    other = press("تاریخ عضویت", risen)
    assert sorted_by(other) == [("ascending", "تاریخ عضویت")]
    assert other.count('aria-hidden="true">arrow_') == 1


@pytest.mark.parametrize("value, word", [(True, "بله"), (False, "خیر"), (None, "نامشخص")])
def test_yes_and_no_are_words(value, word):
    html = render_to_string("unfold/helpers/boolean.html", {"value": value})
    assert re.sub(r"<[^>]+>", "", html).strip() == word
    assert "material-symbols" not in html


def test_the_add_link_names_what_it_adds(client, owner):
    body = client.get(reverse("admin:orders_discountcode_changelist")).text
    link = re.search(r'<a href="[^"]*/add/[^"]*" class="addlink[^>]*>(.*?)</a>', body, re.S)
    assert re.sub(r"<[^>]+>", "", link.group(1)).split() == ["افزودن", "کد", "تخفیف"]


def test_a_page_says_whether_the_shop_shows_it(client, owner):
    Page.objects.all().delete()
    page = Page.objects.create(slug="terms", title="قوانین", body="متن قوانین")
    address = reverse("admin:cms_page_changelist")
    assert ">پیش‌نویس</span>" in client.get(address).text
    Page.objects.filter(pk=page.pk).update(is_published=True, description="توضیح")
    assert 'data-tone="done">منتشرشده</span>' in client.get(address).text


def test_payments_say_what_will_come_here(client, owner):
    body = client.get(reverse("admin:payments_payment_changelist")).text
    empty = re.search(r"پرداخت[^<]{20,}", body.split('id="changelist"', 1)[1])
    assert empty, "the empty list explains itself"


def test_more_users_cost_no_more_queries(client, owner):
    counts = []
    for start, stop in ((0, 3), (3, 20)):
        for number in range(start, stop):
            User.objects.create_user(phone=f"0912000{number:04}")
        with CaptureQueriesContext(connection) as queries:
            client.get(reverse("admin:accounts_user_changelist"))
        counts.append(len(queries))
    assert counts[0] == counts[1]
