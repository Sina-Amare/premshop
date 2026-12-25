"""What every list of the panel shares: a sidebar that follows the work, one control per
column, and words where Unfold draws signs."""

import re

import pytest
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.db import connection
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog import supplier_feed
from apps.catalog.models import Category, Plan, Product
from apps.cms.models import Page
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.email_log import fingerprint
from apps.core.models import MailAttempt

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


def test_the_tick_of_a_row_says_which_row(client, owner):
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    Product.objects.create(category=category, name="Claude Pro", slug="claude-pro")
    body = client.get(reverse("admin:catalog_product_changelist")).content.decode()

    [tick] = re.findall(r'<input[^>]*name="_selected_action"[^>]*>', body)
    assert 'aria-label="انتخاب Claude Pro"' in tick


@pytest.mark.parametrize(
    ("model", "right", "counted", "column"),
    [
        ("catalog_plan", "view_plan", "_watch_usdt_rate", "sale_price"),
        ("accounts_user", "view_user", "orders_total", "phone"),
    ],
)
def test_the_address_of_a_list_asks_about_its_columns_only(client, model, right, counted, column):
    """What a list works out for its rows is no filter: these accounts are not shown it."""
    supplier_feed.save_shared_usdt_rate(90_000)
    staff = User.objects.create_user("looks@example.test", is_staff=True)
    staff.user_permissions.set(Permission.objects.filter(codename=right))
    client.force_login(staff, backend=PASSWORD_BACKEND)
    address = reverse(f"admin:{model}_changelist")

    for number in ("0", "999999"):
        answer = client.get(address, {f"{counted}__gte": number})
        assert (answer.status_code, answer.get("Location")) == (302, f"{address}?e=1")
    assert client.get(address, {"e": "1"}).status_code == 200
    for name in (column, "pk"):
        assert client.get(address, {f"{name}__gte": "0"}).status_code == 200, name


def test_more_users_cost_no_more_queries(client, owner):
    counts = []
    for start, stop in ((0, 3), (3, 20)):
        for number in range(start, stop):
            User.objects.create_user(phone=f"0912000{number:04}")
        with CaptureQueriesContext(connection) as queries:
            client.get(reverse("admin:accounts_user_changelist"))
        counts.append(len(queries))
    assert counts[0] == counts[1]


# --- One page for every list --------------------------------------------------------


def drafts(count):
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    Product.objects.create(category=category, name="Sold", slug="sold", status="active")
    Product.objects.bulk_create(
        Product(category=category, name=f"Draft {n:02}", slug=f"draft-{n}") for n in range(count)
    )


def test_every_list_has_the_same_page(client, owner):
    """The payments, the accounts and the codes had their filters in a drawer with no name and no
    way to close it, and the catalogue had them above the rows."""
    seen = set()
    for model in admin.site._registry:
        opts = model._meta
        response = client.get(reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist"))
        if response.status_code != 200 or "cl" not in response.context:
            continue  # the reviews and a few others have pages of their own
        seen.add(opts.model_name)
        body = response.text
        assert "css/admin-lists.css" in body and "result-list-wrapper" in body, opts
        assert "filterOpen" not in body, opts
        for select in re.findall(r'<select[^>]*\bid="(filter-[^"]+)"', body):
            assert re.search(rf'<label for="{select}">\s*[^<\s]', body), (opts, select)
    assert seen >= {
        "order", "payment", "discountcode", "user", "page", "notification",
        "mailattempt", "smsattempt", "product", "plan", "category", "banner",
    }  # fmt: skip


@pytest.mark.parametrize("name", ["catalog_product", "accounts_user"])
def test_a_page_past_the_end_keeps_the_filter(client, owner, monkeypatch, name):
    """A page whose last rows were just published is gone, and the list came back whole with no
    word about the filter it had lost."""
    address = reverse(f"admin:{name}_changelist")
    if name == "catalog_product":
        drafts(60)
        query = {"status__exact": "draft"}
        first, last = 50, 10
    else:
        monkeypatch.setattr(type(admin.site._registry[User]), "list_per_page", 3)
        for number in range(5):
            User.objects.create_user(f"past{number}@example.test")
        query = {"is_active__exact": "1"}
        first, last = 3, 3
    assert len(client.get(address, query).context["cl"].result_list) == first

    response = client.get(address, {**query, "p": "99"})

    assert response.status_code == 200
    changelist = response.context["cl"]
    assert (changelist.page_num, len(changelist.result_list)) == (2, last)
    assert 'aria-current="page">۲</span>' in response.text
    assert re.search(r'class="panel-chip"', response.text), "the filter is on, and it says so"


def test_a_page_that_is_no_number_is_still_refused(client, owner):
    drafts(1)
    address = reverse("admin:catalog_product_changelist")
    assert client.get(address, {"p": "last"}).status_code == 200
    assert client.get(address, {"nothing__exact": "1"}).status_code == 302


def test_who_may_only_look_is_not_told_to_drag_and_save(client):
    """The note and the handles were there, and the save was refused."""
    for number in range(3):
        Category.objects.create(name=f"گروه {number}", slug=f"g{number}", sort_order=number)
    address = reverse("admin:catalog_category_changelist")
    looker = User.objects.create_user("looker@example.test", is_staff=True)
    looker.user_permissions.add(
        *Permission.objects.filter(codename__in=["view_category", "view_banner"])
    )
    client.force_login(looker)
    body = client.get(address).text
    assert "گروه ۲" in body or "گروه 2" in body, "positive control: the rows are there"
    assert "کشیدن" not in body and "data-move-row" not in body and "data-order-bar" not in body
    # What the banners' line says is a fact, so it is for everyone.
    assert "panel-list-note" in client.get(reverse("admin:catalog_banner_changelist")).text

    client.force_login(User.objects.create_superuser("mover@example.test"))
    body = client.get(address).text
    assert "کشیدن" in body and body.count("data-move-row") == 3 and "data-order-bar" in body
    # A part of the list cannot be ordered: saving would number only the rows it shows.
    searched = client.get(address, {"q": "گروه"}).text
    assert "data-move-row" not in searched and "data-order-bar" not in searched
    assert "برای تغییر ترتیب، جستجو را پاک کنید." in searched


def test_a_form_that_can_only_be_read_says_so(client):
    drafts(1)
    product = Product.objects.get(slug="sold")
    plan = Plan.objects.create(product=product, title="۱ ماهه", cost_price=1, sale_price=2)
    looker = User.objects.create_user("reader@example.test", is_staff=True)
    looker.user_permissions.add(
        *Permission.objects.filter(codename__in=["view_product", "view_plan"])
    )
    line, switch = (
        "شما فقط اجازه‌ی دیدن این صفحه را دارید.",
        "اگر خاموش باشد، مشتری نمی‌تواند این پلن را بخرد.",
    )
    address = reverse("admin:catalog_plan_change", args=[plan.pk])

    client.force_login(looker)
    body = client.get(address).text
    assert line in body and switch not in body

    client.force_login(User.objects.create_superuser("writer@example.test"))
    body = client.get(address).text
    assert line not in body and switch in body


def test_the_history_page_says_what_it_is(client, owner):
    drafts(0)
    product = Product.objects.get()
    body = client.get(reverse("admin:catalog_product_history", args=[product.pk])).text
    heading = re.search(r"<h1.*?</h1>", body, re.S).group(0)
    form = reverse("admin:catalog_product_change", args=[product.pk])
    assert re.search(rf'<a href="{form}"[^>]*>\s*Sold\s*</a\s*>', heading)
    words = re.sub(r"<span class=\"material.*?</span>|<[^>]+>", " ", heading, flags=re.S).split()
    assert words[-1] == "تاریخچه"


@pytest.mark.parametrize("query", ["?q={}", "?q={}&status__exact=accepted", "?q=a&q={}"])
def test_an_address_typed_into_the_logs_own_address_is_not_repeated(client, owner, query):
    """The log keeps no address, and the page of one asked for by hand held it in its links."""
    address = "someone@example.test"
    MailAttempt.objects.create(
        template="sign_in_code", recipient_hash=fingerprint(address), status="accepted"
    )
    listing = reverse("admin:core_mailattempt_changelist")
    assert client.get(listing).context["cl"].result_count == 1

    response = client.get(listing + query.format(address))

    assert response.status_code == 200
    assert response.context["cl"].result_count == 0
    assert "someone" not in response.text
