"""The panel's shell on the server side: the palette's cache, the way out, the error pages."""

from __future__ import annotations

import re

import pytest
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product
from apps.orders import holiday

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator(client) -> User:
    user = User.objects.create_superuser("shell@example.test", phone="09120001111")
    client.force_login(user)
    return user


def test_the_palette_does_not_serve_one_language_in_the_other(client, operator):
    """Unfold caches a search by user and term alone, so a product found in
    Persian came back with its Persian labels after the switch to English."""
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    Product.objects.create(category=category, name="Claude Pro", slug="claude-pro")
    term = {"s": "claude"}

    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "fa"
    persian = client.get(reverse("admin:search"), term).content.decode()
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    english = client.get(reverse("admin:search"), term).content.decode()

    assert "Claude Pro" in persian and "Claude Pro" in english
    assert "محصول" in persian and "محصول" not in english


def test_a_custom_page_ends_its_breadcrumbs_with_its_own_title(client, operator):
    """The holiday and report pages hand Unfold their model's options, so their
    crumbs stopped at «سفارش‌ها» and never named the page itself."""
    crumb = re.compile(r'min-w-0 truncate tracking-tight">\s*(.*?)\s*</', re.S)
    for name, title in (
        ("admin:orders_order_holiday", "تعطیلی فروشگاه"),
        ("admin:orders_order_report", "گزارش سفارش‌ها"),
        ("admin:notifications_messaging_status", "وضعیت ارسال‌ها"),
    ):
        crumbs = crumb.findall(client.get(reverse(name)).content.decode())
        assert crumbs[-1] == title and len(crumbs) >= 2, (name, crumbs)


def test_the_palette_answers_a_page_that_is_not_a_number_or_does_not_exist(client, operator):
    """Unfold reads the page with int() and Paginator.page(), so a hand-edited address was an
    error page; the palette shows its last page instead, as every other list does."""
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    Product.objects.create(category=category, name="Claude Pro", slug="claude-pro")
    for page in ("abc", "0", "-3", "999"):
        response = client.get(reverse("admin:search"), {"s": "claude", "page": page})
        assert response.status_code == 200 and "Claude Pro" in response.content.decode(), page


def test_a_page_titled_like_its_model_does_not_repeat_the_crumb(client, operator):
    """The review queue hands Unfold its model's options and the model's plural name as its
    title, so the crumbs read «فروشگاه › بررسی نظرها › بررسی نظرها»."""
    crumb = re.compile(r'min-w-0 truncate tracking-tight">\s*(.*?)\s*</', re.S)
    crumbs = crumb.findall(client.get(reverse("admin:orders_review_changelist")).content.decode())
    assert len(crumbs) >= 2 and crumbs[-1] != crumbs[-2], crumbs


def test_the_holiday_banner_does_not_link_to_the_page_it_is_on(client, operator):
    holiday.start(actor=operator, expected_latest=None)
    elsewhere = client.get(reverse("admin:index")).content.decode()
    on_page = client.get(reverse("admin:orders_order_holiday")).content.decode()
    assert "holiday-banner-link" in elsewhere, "positive control: the link is drawn elsewhere"
    assert "data-holiday-banner" in on_page and "holiday-banner-link" not in on_page


SHOP_CHROME = ("v-search", "v-footer", "/account/")


def test_leaving_the_panel_ends_at_the_panels_sign_in(client, operator):
    response = client.post(reverse("admin:logout"))
    assert response.status_code == 302 and response["Location"] == reverse("admin:login")


def test_a_refused_panel_page_is_the_panels_own_with_no_shop_chrome(client):
    staff = User.objects.create_user("limited@example.test", "x", is_staff=True)
    client.force_login(staff)
    response = client.get(reverse("admin:orders_order_report"))
    body = response.content.decode()
    assert response.status_code == 403
    assert "nav-sidebar" in body, "positive control: the panel's frame"
    assert f'href="{reverse("admin:index")}"' in body and "بازگشت به پنل مدیریت" in body
    assert not [mark for mark in SHOP_CHROME if mark in body]


def test_a_missing_panel_page_leads_back_to_the_panel(client, operator):
    response = client.get("/admin/does-not-exist/")
    body = response.content.decode()
    assert response.status_code == 404
    assert "این صفحه را پیدا نکردیم" in body and "بازگشت به پنل مدیریت" in body
    assert not [mark for mark in SHOP_CHROME if mark in body]
    shop = client.get("/no-such-shop-page/")
    assert shop.status_code == 404 and "صفحه‌ی اصلی فروشگاه" in shop.content.decode()


def test_a_stale_panel_sign_in_form_keeps_the_login_layout(db):
    body = Client(enforce_csrf_checks=True).post(reverse("admin:login"), {}).content.decode()
    assert "فرم ثبت نشد" in body and "بازگشت به پنل مدیریت" in body
    assert "nav-sidebar" not in body and not [mark for mark in SHOP_CHROME if mark in body]


def test_the_sidebar_names_an_account_by_its_number_in_persian_digits(client, operator):
    body = client.get(reverse("admin:index")).content.decode()
    assert "۰۹۱۲۰۰۰۱۱۱۱" in body and "09120001111" not in body


def test_the_sidebar_leaves_the_digits_of_an_address_alone(client):
    client.force_login(User.objects.create_superuser("digit7@example.test"))
    assert "digit7@example.test" in client.get(reverse("admin:index")).content.decode()


def test_page_numbers_are_spaced_on_their_inline_end(client, operator, monkeypatch):
    """Unfold's pr-2 and pr-4 are the right side, which in RTL is the side before the
    next number, so the last one touched the count's hyphen."""
    monkeypatch.setattr(type(admin.site._registry[User]), "list_per_page", 2)
    for n in range(4):
        User.objects.create_user(f"page{n}@example.test")
    body = client.get(reverse("admin:accounts_user_changelist")).content.decode()
    assert "panel-page-num--last" in body and "pr-4" not in body and "pr-2" not in body


def test_the_password_done_page_is_in_the_panels_tone_with_a_way_back(client, operator):
    """Unfold's page was a green box in its own colours and no link beyond the sidebar."""
    body = client.get(reverse("admin:password_change_done")).content.decode()
    assert 'data-panel-notice="success"' in body
    assert f'href="{reverse("admin:index")}"' in body and "بازگشت به پنل مدیریت" in body


def test_the_sign_in_page_carries_the_icons_its_hints_draw(client):
    """The phone hint is drawn by script with the alert icon, which was only in the page
    when a message was too."""
    assert 'id="i-alert"' in client.get(reverse("admin:login")).content.decode()


def test_the_report_intro_names_money_only_to_staff_who_see_it(client, operator):
    from django.contrib.auth.models import Permission

    def lead() -> str:
        body = client.get(reverse("admin:orders_order_report")).content.decode()
        return re.search(r'<p class="report-lead">(.*?)</p>', body, re.S)[1]

    assert "پول" in lead(), "positive control: the owner sees the money section"
    reader = User.objects.create_user("reader@example.test", "x", is_staff=True)
    reader.user_permissions.add(Permission.objects.get(codename="view_order"))
    client.force_login(reader)
    assert "پول" not in lead()


def english(client) -> None:
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"


def test_the_english_dashboard_counts_in_latin_digits_and_isolates_its_dates(client, operator):
    """Persian digits and a Jalali date among English words came out as «Since ۱۱ ۱۴۰۵ آذر»:
    the counts follow the language, and each date is one left-to-right run in Latin digits."""
    LogEntry.objects.create(
        user=operator,
        content_type=ContentType.objects.get_for_model(User),
        object_id=operator.pk,
        object_repr=str(operator),
        action_flag=CHANGE,
        change_message="x",
    )

    def stats() -> tuple[str, str]:
        body = client.get(reverse("admin:index")).content.decode()
        return body, "".join(re.findall(r'<dl class="home-facts".*?</dl>', body, re.S))

    _body, persian = stats()
    assert re.search("[۰-۹]", persian), "positive control: Persian counts in Persian"
    english(client)
    body, latin = stats()
    assert not re.search("[۰-۹]", latin) and re.search(r"<dd[^>]*>[0-9]+</dd>", latin)
    recent = body.split('id="recent-actions-module"', 1)[1]
    assert re.search(r"<bdi>\d{1,2} [A-Z][a-z]+ \d{4}, \d\d:\d\d</bdi>", recent)
    assert not re.search("[۰-۹]", recent)


def test_the_english_holiday_banner_isolates_its_date_and_prints_its_hour_in_latin(
    client, operator
):
    holiday.start(actor=operator, expected_latest=None)
    english(client)
    body = client.get(reverse("admin:index")).content.decode()
    banner = re.search(r"<section[^>]*data-holiday-banner.*?</section>", body, re.S)[0]
    assert re.search(r"<bdi>\d{1,2} [A-Z][a-z]+ \d{4}</bdi>, \d\d:\d\d", banner)
    assert not re.search("[۰-۹]", banner)


def test_an_account_with_no_name_and_no_address_still_opens_the_panel(client):
    """The avatar indexed its address, and a staff account that signs in by number alone
    has none, so the sidebar raised and every page of the panel was a 500 for it."""
    client.force_login(
        User.objects.create_user(phone="09125557788", is_staff=True, is_superuser=True)
    )
    body = client.get(reverse("admin:index")).content.decode()
    assert "person</span>" in body


def test_the_no_access_notice_keeps_an_address_as_written_and_a_number_in_the_panels_digits(
    client,
):
    """The sign-in page tells a signed-in account that lost panel access who it is: an email
    loses its digits to a blanket conversion, and English shows a number in Persian digits."""
    for username, kwargs in (
        ("sina0263@example.test", {}),
        (None, {"phone": "09125557788"}),
    ):
        user = User.objects.create_user(username, is_staff=True, **kwargs)
        client.force_login(user)
        User.objects.filter(pk=user.pk).update(is_staff=False)
        english(client)
        body = client.get(reverse("admin:login")).content.decode()
        assert (username or kwargs["phone"]) in body, (username, kwargs)
        assert not re.search("[۰-۹]", body.split("<form", 1)[0]), username
        client.cookies[settings.LANGUAGE_COOKIE_NAME] = "fa"
        body = client.get(reverse("admin:login")).content.decode()
        expected = username or "۰۹۱۲۵۵۵۷۷۸۸"
        assert expected in body, (username, kwargs)
        client.logout()


def test_the_english_orders_pages_count_in_latin_digits(client, operator):
    """The queue tabs, the list's pager and the report's figures are counts among English
    words; they went through the Persian-digit filter and read «Awaiting payment ۰»."""
    english(client)

    def block(name: str, pattern: str) -> str:
        body = client.get(reverse(name)).content.decode()
        found = re.search(pattern, body, re.S)
        assert found, (name, pattern)
        return found[0]

    tabs = block("admin:orders_order_changelist", r'<nav class="order-queue-tabs".*?</nav>')
    pager = block("admin:orders_order_changelist", r'<div class="order-queue-pagination">.*?</div>')
    money = block("admin:orders_order_report", r'<dl class="figure-list report-money">.*?</dl>')
    assert re.search(r"<span>[0-9]+</span>", tabs) and re.search(r"<strong>[0-9]+</strong>", money)
    for part in (tabs, pager, money):
        assert not re.search("[۰-۹]", part), part
