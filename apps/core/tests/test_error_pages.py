"""The pages a visitor sees when something goes wrong, in the shop's own frame.

Django ships an English 403 and an English CSRF page, and a 500 rendered
without any request context: no hours, no handle, nothing to do next. Each
of these is the moment a buyer decides whether a shop that took their money
is still there.
"""

from __future__ import annotations

from unittest import mock

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.views.defaults import permission_denied

from apps.accounts.models import User
from apps.core import support

pytestmark = pytest.mark.django_db

ENGLISH = ("Forbidden", "CSRF", "Server Error", "Bad Request", "Not Found")


def test_a_permission_error_is_a_persian_page(client):
    request = RequestFactory().get("/")
    request.user = AnonymousUser()

    response = permission_denied(request, PermissionDenied())
    body = response.content.decode()

    assert response.status_code == 403
    assert 'lang="fa"' in body
    assert "به این صفحه دسترسی ندارید" in body
    assert not [word for word in ENGLISH if word in body]


def test_a_refused_panel_page_leads_staff_back_to_the_panel(client):
    """Staff without a permission reach this page from inside the panel; the
    shop's product list is no way back for them."""
    staff = User.objects.create_user("limited@example.test", "x", is_staff=True)
    client.force_login(staff)

    response = client.get(reverse("admin:orders_order_report"))
    body = response.content.decode()

    assert response.status_code == 403
    assert f'href="{reverse("admin:index")}"' in body
    assert "بازگشت به پنل مدیریت" in body


def test_the_sidebar_lists_only_what_the_staff_member_may_open(client):
    from django.contrib.auth.models import Permission

    staff = User.objects.create_user("orders@example.test", "x", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_order"))
    client.force_login(staff)

    body = client.get(reverse("admin:index")).content.decode()

    for link in (
        "catalog_product",
        "catalog_plan",
        "catalog_category",
        "orders_discountcode",
        "accounts_user",
    ):
        assert f'href="{reverse(f"admin:{link}_changelist")}"' not in body, link
    assert f'href="{reverse("admin:orders_order_changelist")}"' in body


def test_a_stale_form_is_a_persian_page_with_a_way_back(db):
    """A form whose token went stale, most often across a sign-in in another
    tab. Django's own page is English and talks about referers to someone who
    wanted to sign in."""
    client = Client(enforce_csrf_checks=True)

    response = client.post(reverse("login-code"), {"email": "a@example.test"})
    body = response.content.decode()

    assert response.status_code == 403
    assert "فرم ثبت نشد" in body
    assert 'href="/"' in body, "a dead end is not an error page"
    assert not [word for word in ENGLISH if word in body]


def test_a_stale_form_in_the_panel_leads_back_to_the_panel(db):
    """The operator's forms fail the same way, and the way back from one of
    them is the panel, not the shop's product list."""
    operator = User.objects.create_user("operator@example.test", "x", is_staff=True)
    client = Client(enforce_csrf_checks=True)
    client.force_login(operator)

    response = client.post(reverse("admin:catalog_category_add"), {"name": "x"})
    body = response.content.decode()

    assert response.status_code == 403
    assert "فرم ثبت نشد" in body
    assert f'href="{reverse("admin:index")}"' in body
    assert "دیدن محصولات" not in body


def test_the_500_page_needs_nothing_that_might_be_what_failed(client):
    """Rendered without a request context: a database outage is the likeliest
    cause of a 500, so the page touches no table, and the support details come
    from their one definition instead of a context processor."""
    client.raise_request_exception = False

    with (
        mock.patch("apps.catalog.views.render", side_effect=RuntimeError("boom")),
        CaptureQueriesContext(connection) as queries,
    ):
        response = client.get(reverse("faq"))
    body = response.content.decode()

    assert response.status_code == 500
    assert not [q["sql"] for q in queries if "catalog_" in q["sql"]], "the page queried the catalog"
    details = support.details()
    assert details["telegram"] in body
    assert details["hours"] in body
    assert "دوباره پرداخت نکنید" in body
    assert not [word for word in ENGLISH if word in body]
    # With no categories to hand, the footer leaves out the shop section, never an empty one.
    assert 'aria-label="دسته‌های فروشگاه"' not in body and "راهنمای فروشگاه" in body


def test_the_panel_500_page_is_for_the_operator_and_needs_no_database_or_session(client, settings):
    """A panel 500 must not show the customer payment-and-support page, and must not
    read the database or session, either of which may be what failed."""
    from django.utils import translation

    from apps.core.errors import server_error

    # Direct call with no session or user attached and zero queries allowed.
    request = RequestFactory().get(reverse("admin:index"))
    with CaptureQueriesContext(connection) as queries:
        response = server_error(request)
    body = response.content.decode()

    assert response.status_code == 500
    assert len(queries) == 0, [q["sql"] for q in queries]
    assert 'dir="rtl"' in body and 'data-palette="graphite"' in body and "۵۰۰" in body
    assert "مشکلی در سرور پیش آمد" in body
    assert "ممکن است ذخیره شده باشد" in body
    assert f'href="{reverse("admin:index")}"' in body
    assert "بازگشت به پنل مدیریت" in body
    assert "دوباره پرداخت نکنید" not in body and "دیدن محصولات" not in body

    # End-to-end through the panel's middleware in both Persian and English.
    staff = User.objects.create_superuser("panel500@example.test", "x")
    client.force_login(staff)
    client.raise_request_exception = False
    with mock.patch("apps.catalog.dashboard.dashboard_callback", side_effect=RuntimeError("boom")):
        fa_resp = client.get(reverse("admin:index"))
        client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        en_resp = client.get(reverse("admin:index"))
    assert fa_resp.status_code == 500
    assert "بازگشت به پنل مدیریت" in fa_resp.content.decode()
    assert "دوباره پرداخت نکنید" not in fa_resp.content.decode()
    en_body = en_resp.content.decode()
    assert en_resp.status_code == 500
    assert 'lang="en"' in en_body and 'dir="ltr"' in en_body and "500" in en_body
    assert "may already be saved" in en_body
    assert "Back to the panel" in en_body
    assert "دوباره پرداخت نکنید" not in en_body
    with translation.override("en"), CaptureQueriesContext(connection) as en_queries:
        direct_en = server_error(RequestFactory().get(reverse("admin:index")))
    assert direct_en.status_code == 500 and len(en_queries) == 0
    assert (
        'dir="ltr"' in direct_en.content.decode()
        and "may already be saved" in direct_en.content.decode()
    )


def test_a_refused_host_is_a_persian_page_without_a_query(client):
    """A Host header the site does not serve is a 400, and Django's own page for it is English."""
    with CaptureQueriesContext(connection) as queries:
        response = client.get("/", HTTP_HOST="invalid.example")
    body = response.content.decode()

    assert response.status_code == 400
    assert 'lang="fa"' in body and "درخواستتان درست نرسید" in body
    assert not [q["sql"] for q in queries if "catalog_" in q["sql"]], "the page queried the catalog"
    assert not [word for word in ENGLISH if word in body]


@pytest.mark.parametrize("url", ["/p/%00/", "/c/%00x/", "/search/?q=a%00b", "/%00"])
def test_a_nul_in_the_address_is_refused_before_the_database(client, url):
    """PostgreSQL refuses a NUL inside a string, so it used to reach the
    database and come back as a 500 on any URL that queried with it."""
    client.raise_request_exception = False

    response = client.get(url)

    assert response.status_code == 404
    assert "این صفحه را پیدا نکردیم" in response.content.decode()


def test_a_nul_in_the_session_cookie_never_reaches_the_database(client, settings):
    """http.cookies reads `\\000` in a quoted cookie as a NUL, and the session
    lookup carried it to PostgreSQL: a 500, on any page, as often as sent."""
    client.raise_request_exception = False

    response = client.get(
        reverse("faq"), HTTP_COOKIE=f'{settings.SESSION_COOKIE_NAME}="abcdefghij\\000"'
    )

    assert response.status_code == 200


class TestStyleguide:
    def test_is_hidden_in_production(self, client, settings):
        settings.DEBUG = False

        assert client.get(reverse("styleguide")).status_code == 404

    def test_is_open_in_development(self, client, settings):
        settings.DEBUG = True

        assert client.get(reverse("styleguide")).status_code == 200


def test_a_stale_form_sent_by_a_script_is_told_to_open_the_page_again(db):
    """The shop's scripts print `message` (cart) or `error` (sign-in, delivery code). A tab
    left open across a sign-in in another one can only be opened again."""
    client = Client(enforce_csrf_checks=True)

    response = client.post(reverse("cart-add"), {"plan": 1}, headers={"accept": "application/json"})

    assert response.status_code == 403
    said = response.json()
    assert said["ok"] is False
    assert said["message"] == said["error"]
    assert "صفحه را دوباره باز کنید" in said["message"]
