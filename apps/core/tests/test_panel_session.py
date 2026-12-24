"""The panel and the shop keep their own sessions, side by side in one browser.

The panel's password sign-in lives in a cookie of its own, which the browser sends only to
the panel's address, so it signs nobody in on the shop; and the shop never runs a request as
an operator: a staff account's session found on its side is ended there.
"""

from __future__ import annotations

import re
from urllib.parse import urlencode

import pytest
from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.http import HttpRequest, HttpResponse
from django.urls import path, reverse

from apps.accounts.models import User
from apps.core import sms
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.middleware import PANEL_COOKIE, AuthenticationPerSide, SessionPerSide, on_panel

pytestmark = pytest.mark.django_db

PASSWORD = "CorrectHorse!2026"  # noqa: S105 — a fixture value, not a credential
STAFF, CUSTOMER = "09121110001", "09121110002"
CODE_BACKEND = "apps.accounts.backends.CodeSignInBackend"


def shadowing_shop_page(request: HttpRequest) -> HttpResponse:
    return HttpResponse()


# For the one test that needs a shop route under the panel's address.
urlpatterns = [
    path("admin/shadow/", shadowing_shop_page),
    path("admin/", admin.site.urls),
]


@pytest.fixture
def operator() -> User:
    return User.objects.create_superuser("operator@example.test", PASSWORD, phone=STAFF)


def panel_sign_in(client):
    return client.post(reverse("admin:login"), {"username": STAFF, "password": PASSWORD})


def shop_sign_in(client, phone: str = CUSTOMER):
    client.post(reverse("login-code"), {"phone": phone})
    found = re.search(r"\b\d{6}\b", sms.outbox[-1][1])
    assert found, "no code in the sign-in message"
    return client.post(reverse("login-code-verify"), {"code": found.group(0)})


def signed_in_session(user: User, backend: str) -> str:
    """A signed-in session made by hand, for a cookie no sign-in here fills that way."""
    session = SessionStore()
    session[SESSION_KEY] = str(user.pk)
    session[BACKEND_SESSION_KEY] = backend
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    session.save()
    assert session.session_key
    return session.session_key


def panel_session(client) -> SessionStore:
    """The session in the panel's cookie, as `client.session` is the one in the shop's."""
    cookie = client.cookies.get(PANEL_COOKIE)
    return SessionStore(cookie.value if cookie else None)


def browser_cookies(client, url: str) -> list[dict[str, str]]:
    """A test client's cookies for a Playwright context, as the server sets them: the
    panel's session for the panel's address alone, every other for the whole site."""
    panel = reverse("admin:index")
    return [
        {"name": name, "value": morsel.value, "url": url + (panel if name == PANEL_COOKIE else "/")}
        for name, morsel in client.cookies.items()
        if morsel.value
    ]


def signed_in_on_the_shop(client) -> bool:
    return client.get(reverse("account")).status_code == 200


def test_the_panel_sign_in_has_a_cookie_for_the_panel_alone(client, operator):
    response = panel_sign_in(client)

    assert response.status_code == 302
    cookie = response.cookies[PANEL_COOKIE]
    assert cookie["path"] == reverse("admin:index")
    assert cookie["httponly"]
    assert cookie["samesite"] == settings.SESSION_COOKIE_SAMESITE
    assert settings.SESSION_COOKIE_NAME not in response.cookies
    assert client.get(reverse("admin:index")).status_code == 200
    assert not signed_in_on_the_shop(client)


def test_the_panel_cookie_is_secure_wherever_the_shops_is(client, operator, settings):
    settings.SESSION_COOKIE_SECURE = True

    assert panel_sign_in(client).cookies[PANEL_COOKIE]["secure"]


def test_a_customer_and_the_operator_share_a_browser_and_leave_apart(client, operator):
    User.objects.create_user(phone=CUSTOMER)
    shop_sign_in(client)
    panel_sign_in(client)
    assert signed_in_on_the_shop(client)
    assert client.get(reverse("admin:index")).status_code == 200

    client.post(reverse("admin:logout"))

    assert client.get(reverse("admin:index")).status_code == 302
    assert signed_in_on_the_shop(client)


def test_signing_out_of_the_shop_leaves_the_panel_open(client, operator):
    User.objects.create_user(phone=CUSTOMER)
    shop_sign_in(client)
    panel_sign_in(client)

    client.post(reverse("logout"))

    assert not signed_in_on_the_shop(client)
    assert client.get(reverse("admin:index")).status_code == 200


def test_the_panel_takes_no_session_from_the_shops_cookie(client, operator):
    client.cookies[settings.SESSION_COOKIE_NAME] = signed_in_session(operator, PASSWORD_BACKEND)

    response = client.get(reverse("admin:index"))

    assert response.status_code == 302
    assert response["Location"].startswith(reverse("admin:login"))


def test_a_staff_session_on_the_shops_side_is_ended_there(client, operator):
    """The shape every panel sign-in had while the two shared one cookie."""
    key = signed_in_session(operator, PASSWORD_BACKEND)
    client.cookies[settings.SESSION_COOKIE_NAME] = key

    response = client.get(reverse("account"))

    assert response.status_code == 302
    assert not Session.objects.filter(session_key=key).exists()
    assert response.cookies[settings.SESSION_COOKIE_NAME].value == ""


def test_a_customer_made_staff_is_signed_out_of_the_shop(client):
    customer = User.objects.create_user(phone=CUSTOMER)
    shop_sign_in(client)
    assert signed_in_on_the_shop(client)

    User.objects.filter(pk=customer.pk).update(is_staff=True)

    assert not signed_in_on_the_shop(client)


def test_the_shops_async_user_is_never_staff_either(rf, operator):
    request = rf.get(reverse("home"))
    request.COOKIES[settings.SESSION_COOKIE_NAME] = signed_in_session(operator, PASSWORD_BACKEND)
    SessionPerSide(lambda request: HttpResponse()).process_request(request)
    AuthenticationPerSide(lambda request: HttpResponse()).process_request(request)

    assert async_to_sync(request.auser)().is_anonymous
    assert request.user.is_anonymous


def test_a_code_session_in_the_panels_cookie_still_stays_out(client, operator):
    """The panel's own check, behind the cookie: only its password sign-in opens it."""
    client.cookies[PANEL_COOKIE] = signed_in_session(operator, CODE_BACKEND)

    assert client.get(reverse("admin:index")).status_code == 302


@pytest.mark.parametrize(
    "address, panel",
    [
        ("/admin/", True),
        ("/admin/login/", True),
        ("/admin/no/such/page/", True),
        ("/admin", False),
        ("/", False),
        ("/account/", False),
        ("/p/admin/", False),
    ],
)
def test_the_panels_side_is_whatever_routes_to_the_panel(rf, address, panel):
    assert on_panel(rf.get(address)) is panel


@pytest.mark.urls(__name__)
def test_a_shop_route_under_the_panels_address_stays_on_the_shops_side(rf):
    """Routing decides, not the address: a shop page never runs with the panel's session."""
    assert not on_panel(rf.get("/admin/shadow/"))
    assert on_panel(rf.get("/admin/"))


def test_a_panel_form_sent_after_the_sign_in_ended_leads_back_to_its_page(client, operator):
    """Most of the panel's buttons post to an address with no page of its own."""
    page = reverse("admin:orders_order_changelist") + "?q=1043"
    button = reverse("admin:orders_order_support_lookup")

    response = client.post(button, headers={"referer": f"http://testserver{page}"})

    login = f"{reverse('admin:login')}?{urlencode({'next': page}, safe='/')}"
    assert response.status_code == 302 and response["Location"] == login
    assert "درخواستتان ثبت نشد." in client.get(login).content.decode()
    signed_in = client.post(login, {"username": STAFF, "password": PASSWORD, "next": page})
    assert signed_in["Location"] == page

    client.post(reverse("admin:logout"))
    foreign = client.post(button, headers={"referer": "https://elsewhere.test/admin/"})
    assert foreign["Location"] == reverse("admin:login")
