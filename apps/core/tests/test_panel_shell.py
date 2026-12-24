"""The panel's shell on the server side: the palette's cache, the way out, the error pages."""

from __future__ import annotations

import re

import pytest
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation

from apps.accounts.models import User
from apps.catalog.models import Category, Product
from apps.core.admin_site import names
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


@pytest.mark.parametrize(
    ("typed", "page"),
    [
        ("تامين كننده", "تأمین‌کننده‌ها"),
        ("تائید", "تأیید اتصال پلن‌ها"),
        ("درامد", "درآمد"),
        ("صفحۀ اصلی", "صفحه‌ی اصلی"),
        ("سوال", "سؤال‌ها"),
        ("۴۸", "48"),
        ("سفارشات", "سفارش‌ها"),
        ("سفارشا", "سفارش‌ها"),
        ("پلنها", "پلن‌ها و قیمت‌ها"),
    ],
)
def test_the_palette_knows_a_page_in_every_spelling(typed, page):
    assert names(typed, page)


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


@pytest.mark.parametrize("language", ["fa", "en"])
def test_a_lists_tab_carries_the_sections_name(client, operator, language):
    """With several panel tabs open, «سفارش» and «Select Order to view» told none apart."""
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
    for name in ("orders_order", "catalog_product", "accounts_user", "core_mailattempt"):
        page = client.get(reverse(f"admin:{name}_changelist"))
        with translation.override(language):
            plural = str(page.context["cl"].opts.verbose_name_plural)
        title = re.search(r"<title>\s*(.*?)\s*</title>", page.content.decode(), re.S)
        assert title and title[1].startswith(f"{plural} |"), (name, title and title[1])


def test_the_holiday_banner_does_not_link_to_the_page_it_is_on(client, operator):
    holiday.start(actor=operator, expected_latest=None)

    def banner(name):
        body = client.get(reverse(name)).content.decode()
        found = re.search(r"<section[^>]* data-holiday-banner.*?</section>", body, re.S)
        return found[0] if found else ""

    # Every notice above a page ends in a link of this class, so only the banner is read.
    link = 'class="site-notice__go"'
    assert link in banner("admin:index"), "positive control: the link is drawn elsewhere"
    assert link not in banner("admin:orders_order_holiday")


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


def test_every_page_number_is_named_and_none_is_spaced_by_side(client, operator, monkeypatch):
    """Unfold's pr-2 and pr-4 are the right side, which in RTL is the side before the
    next number. The numbers stand in a named list of their own, away from the count;
    their size is measured in test_lists_browser.py."""
    monkeypatch.setattr(type(admin.site._registry[User]), "list_per_page", 2)
    for n in range(4):
        User.objects.create_user(f"page{n}@example.test")
    body = client.get(reverse("admin:accounts_user_changelist")).content.decode()
    pager = re.search(
        r'<nav class="list-pages" aria-label="صفحه‌های کاربران">.*?</nav>', body, re.S
    )
    assert pager, "the pages have a name"
    assert '<span aria-current="page">۱</span>' in pager[0]
    assert re.search(r'<a href="\?p=2">۲</a>', pager[0])
    assert "pr-4" not in body and "pr-2" not in body


def test_the_password_done_page_is_in_the_panels_tone_with_a_way_back(client, operator):
    """Unfold's page was a green box in its own colours and no link beyond the sidebar."""
    body = client.get(reverse("admin:password_change_done")).content.decode()
    assert 'data-panel-notice="success"' in body
    assert f'href="{reverse("admin:index")}"' in body and "بازگشت به پنل مدیریت" in body


def test_the_sign_in_page_carries_the_icons_its_hints_draw(client):
    """The phone hint is drawn by script with the alert icon, which was only in the page
    when a message was too."""
    assert 'id="i-alert"' in client.get(reverse("admin:login")).content.decode()


def test_the_report_names_money_only_to_staff_who_see_it(client, operator):
    from django.contrib.auth.models import Permission

    def report() -> str:
        body = client.get(reverse("admin:orders_order_report")).content.decode()
        return body.split('<div class="report-page">', 1)[1]

    assert "پول" in report(), "positive control: the owner sees the money section"
    reader = User.objects.create_user("reader@example.test", "x", is_staff=True)
    reader.user_permissions.add(Permission.objects.get(codename="view_order"))
    client.force_login(reader)
    assert "پول" not in report()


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
    """The queue tabs, a list's count and the report's figures are counts among English
    words; they went through the Persian-digit filter and read «Awaiting payment ۰»."""
    english(client)

    def block(name: str, pattern: str) -> str:
        body = client.get(reverse(name)).content.decode()
        found = re.search(pattern, body, re.S)
        assert found, (name, pattern)
        return found[0]

    tabs = block("admin:orders_order_changelist", r'<nav class="order-queue-tabs".*?</nav>')
    # Every list counts its rows in the same line; the accounts have one here, the operator.
    count = block("admin:accounts_user_changelist", r'<p class="list-count">.*?</p>')
    money = block("admin:orders_order_report", r'<dl class="figure-list report-money">.*?</dl>')
    assert re.search(r"<span>[0-9]+</span>", tabs) and re.search(r"<strong>[0-9]+</strong>", money)
    assert re.search(r"\b1\b", count), count
    for part in (tabs, count, money):
        assert not re.search("[۰-۹]", part), part


# Copies of Unfold's own templates: each follows the version pinned here, so an upgrade that
# changes the original must be read into the copy before it ships.
UNFOLD_COPIES = {
    # The skip link and the main landmark.
    "admin/base.html": "1fb1f97c2cee2cea180ff04e78076842a7472e7acf570faf7b3d8b731f835e0b",
    # The keys, left out on a touch screen.
    "unfold/helpers/command_help.html": "62e96d75949d9c26806164f92eff4625d5e2fd25f5f4c2b5416dd6f0d50e4391",
    # The bar over ticked rows: Persian digits and a noun that stands after a number.
    "admin/actions.html": "e3c618a2fdd2ec2c9e6dcc126b9103ffe0371efa0f6a1218ab3033475b732856",
    # The rows of a list: no stripes, and a handle only where the order can be saved.
    "admin/change_list_results.html": "877bbe7485fdeb3f4d02206418a04487c1be0192c641a0d85ac860562368db3c",
    # The button under a table of rows.
    "unfold/helpers/edit_inline/inline_add.html": "e8bc669caf9a426b74c35732316c9d10001665e0b676972ba8221231234833d3",
}


@pytest.mark.parametrize("name", UNFOLD_COPIES)
def test_unfolds_template_is_the_one_our_copy_follows(name):
    import hashlib
    from pathlib import Path

    import unfold

    original = Path(unfold.__file__).parent / "templates" / name
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    assert digest == UNFOLD_COPIES[name], f"compare templates/{name} with it, then pin {digest}"
    assert (Path(settings.BASE_DIR) / "templates" / name).is_file()


# `theme` in Unfold's app.js, the data of the whole page. static/js/admin-experience.js wraps it: it
# drops `themeBindings['x-resize.window']`, which closed the menu at every change of the page's size,
# and answers for `sidebarOpen` and `sidebarToggle` itself.
UNFOLD_THEME = "d6f3b2de0ad2ae18f32a8b167b70345aced5f4a86a931c47da9cd79e5d848652"


def test_unfolds_menu_is_the_one_our_script_takes_over():
    import hashlib
    from pathlib import Path

    import unfold

    script = Path(unfold.__file__).parent / "static" / "unfold" / "js" / "app.js"
    theme = re.search(r"^function theme\(.*?^\}", script.read_text(encoding="utf-8"), re.S | re.M)
    assert theme, "the wrapper in static/js/admin-experience.js finds nothing to wrap"
    digest = hashlib.sha256(theme[0].encode()).hexdigest()
    assert (
        digest == UNFOLD_THEME
    ), f"compare it with the wrapper in static/js/admin-experience.js, then pin {digest}"


def test_every_daily_page_has_one_main_and_a_link_to_it(client, operator):
    for name in (
        "admin:index",
        "admin:orders_order_changelist",
        "admin:orders_order_support_lookup",
        "admin:orders_order_holiday",
        "admin:catalog_product_changelist",
        "admin:catalog_product_add",
        "admin:catalog_product_supplier_offers",
        "admin:accounts_user_changelist",
    ):
        body = client.get(reverse(name)).content.decode()
        assert len(re.findall(r"<main\b", body)) == 1, name
        # The path and the account stand above it, in a landmark of their own.
        above = body[: body.index("<main")]
        assert "</h1>" in above[above.index("<header>") : above.index("</header>")], name
        assert 'id="panel-main"' in body and 'href="#panel-main"' in body, name
    popup = client.get(reverse("admin:catalog_category_add"), {"_popup": "1"}).content.decode()
    assert 'href="#panel-main"' not in popup, "a small window has nothing to skip"


def test_the_offers_of_a_plan_that_is_gone_say_so(client, operator):
    """Without a word the whole list looked like the offers for that plan."""
    offers = reverse("admin:catalog_product_supplier_offers")
    gone = client.get(offers, {"plan": 99999})
    [note] = [str(message) for message in gone.context["messages"]]
    assert "این پلن را پیدا نکردیم" in note and note in gone.content.decode()
    assert not list(client.get(offers).context["messages"]), "control: the plain list says nothing"


def test_an_address_of_a_record_that_is_gone_leads_to_its_list(client, operator):
    """It led to the home page with «محصول با کلید «۹۹۹۹۹» وجود ندارد»."""
    for model, name in (
        ("catalog_product", "محصول"),
        ("catalog_plan", "پلن"),
        ("orders_order", "سفارش"),
        ("payments_payment", "پرداخت"),
        ("accounts_user", "کاربر"),
    ):
        response = client.get(reverse(f"admin:{model}_change", args=[99999]), follow=True)
        assert response.redirect_chain[-1][0] == reverse(f"admin:{model}_changelist"), model
        [note] = [str(message) for message in response.context["messages"]]
        assert name in note and "پیدا نکردیم" in note and "99999" not in note, note


def test_the_old_address_for_a_new_plan_explains_where_plans_are_added(client, operator):
    response = client.get(reverse("admin:catalog_plan_add"), follow=True)
    assert response.redirect_chain[-1][0] == reverse("admin:catalog_product_changelist")
    assert "پلن جدید را در صفحه‌ی محصول اضافه کنید." in response.content.decode()

    client.force_login(User.objects.create_user("no-catalog@example.test", is_staff=True))
    assert client.get(reverse("admin:catalog_plan_add")).status_code == 403


def test_the_panel_does_not_read_the_shops_menus(client, operator):
    """Every part of a panel page rendered on its own read the departments and the legal pages,
    up to five times a page, and printed neither."""

    def reads(address):
        with CaptureQueriesContext(connection) as queries:
            assert client.get(address).status_code == 200
        said = [query["sql"] for query in queries]
        return (
            sum("cms_page" in sql for sql in said),
            sum('FROM "catalog_category"' in sql and "product_count" in sql for sql in said),
        )

    for name in ("admin:index", "admin:catalog_product_changelist", "admin:orders_order_holiday"):
        assert reads(reverse(name)) == (0, 0), name
    # Positive control: a page of the shop prints both, and reads each once.
    assert reads("/cart/") == (1, 1)


def test_the_first_page_starts_with_the_work_and_has_one_filled_button(client, operator):
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    draft = Product.objects.create(category=category, name="Claude Pro", slug="claude-pro")
    body = client.get(reverse("admin:index")).content.decode()
    order = [
        body.index(f'id="{name}"')
        for name in (
            "panel-work-title",
            "home-setup-title",
            "home-tasks-title",
            "panel-catalog-title",
        )
    ]
    assert order == sorted(order), "the work, the setup, the frequent jobs, the numbers"
    assert body.count(" data-lead") <= 1
    # The short list of drafts stands under the setup, not in a row of its own.
    assert body.index('id="home-drafts-title"') > order[-1]
    assert reverse("admin:catalog_product_change", args=[draft.pk]) in body


def test_an_account_with_the_catalogue_alone_starts_with_its_first_task(client):
    account = User.objects.create_user("catalog-only@example.test", is_staff=True)
    account.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "view_plan"])
    )
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    Product.objects.create(category=category, name="Claude Pro", slug="claude-pro")
    client.force_login(account)
    body = client.get(reverse("admin:index")).content.decode()
    # Nothing waits for it and it may add nothing: no empty first column, the drafts come up.
    assert "panel-work-title" not in body and "home-setup-title" not in body
    assert "home-drafts-title" in body and "panel-catalog-title" in body


def test_an_account_with_no_rights_is_told_whom_to_ask(client):
    client.force_login(User.objects.create_user("nothing@example.test", is_staff=True))
    body = client.get(reverse("admin:index")).content.decode()
    assert "از مدیر فروشگاه بخواهید دسترسی بدهد" in body


def test_the_holiday_banner_says_that_nothing_is_sold(client, operator):
    holiday.start(actor=operator, expected_latest=None)
    body = client.get(reverse("admin:index")).content.decode()
    banner = re.search(r"<section[^>]*data-holiday-banner.*?</section>", body, re.S)[0]
    assert "سفارش جدید نمی‌گیریم" in banner and "مدیریت تعطیلی" in banner
