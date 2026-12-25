"""A staff account sees only the panel parts its permissions open, and the panel's sign-in
always leads back to the panel."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product
from apps.core.admin_site import PASSWORD_BACKEND

pytestmark = pytest.mark.django_db

PASSWORD = "Op3rator!passphrase"  # noqa: S105 - a fixture value, not a credential
VIEW_ONLY = ["view_order", "view_orderitem", "view_product", "view_plan", "view_mailattempt"]


def staff(client, *codenames: str) -> User:
    user = User.objects.create_user(phone="09120000021", is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    client.force_login(user, backend=PASSWORD_BACKEND)
    return user


def sidebar(response) -> dict[str, bool]:
    return {
        str(item["link"]): item["has_permission"]
        for group in response.context["sidebar_navigation"]
        for item in group["items"]
    }


def test_staff_without_permissions_see_no_orders_catalogue_or_mail_counts(client):
    staff(client)

    response = client.get(reverse("admin:index"))

    assert response.status_code == 200
    assert not response.context["work"] and not response.context["attention"]
    assert "mail_quota" not in response.context
    assert sidebar(response)[reverse("admin:orders_order_changelist")] is False
    body = response.content.decode()
    for page in ("orders_order", "catalog_product", "catalog_plan"):
        assert reverse(f"admin:{page}_changelist") not in body


def test_view_only_staff_see_the_counts_their_permissions_open(client):
    staff(client, *VIEW_ONLY)

    response = client.get(reverse("admin:index"))

    assert response.context["work"] and response.context["attention"]
    assert "mail_quota" in response.context
    assert sidebar(response)[reverse("admin:orders_order_changelist")] is True


def test_staff_who_deliver_without_view_rights_still_see_the_order_work(client):
    """Change rights open the order list as view rights do, so its counts come with them."""
    staff(client, "change_order", "change_orderitem")

    response = client.get(reverse("admin:index"))

    assert client.get(reverse("admin:orders_order_changelist")).status_code == 200
    assert response.context["work"]


def test_each_catalogue_and_review_gate_follows_what_its_page_admits(client):
    """The product and plan lists open to change rights as to view rights; the reviews
    page admits view rights only, so change rights alone get no link there."""
    staff(client, "change_product", "change_plan", "change_review")

    response = client.get(reverse("admin:index"))

    for page in ("catalog_product", "catalog_plan"):
        url = reverse(f"admin:{page}_changelist")
        assert client.get(url).status_code == 200
        assert sidebar(response)[url] is True, page
    assert response.context["attention"]
    reviews = reverse("admin:orders_review_changelist")
    assert client.get(reviews).status_code == 403
    assert sidebar(response)[reviews] is False


def test_the_panel_leads_to_a_draft_only_from_its_own_pages(client):
    """Django's shortcut from a record's number to its public address asked for no right."""
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    draft = Product.objects.create(category=category, name="Midjourney", slug="midjourney")
    kind = ContentType.objects.get_for_model(Product)
    shortcut = f"{reverse('admin:index')}r/{kind.pk}/{draft.pk}/"

    staff(client)
    assert client.get(shortcut).status_code == 404

    client.force_login(User.objects.create_superuser("owner@example.test"))
    page = client.get(reverse("admin:catalog_product_change", args=[draft.pk])).text
    preview = reverse("admin:catalog_product_saved", args=[draft.pk])
    assert preview in page and client.get(preview).status_code == 200


@pytest.mark.parametrize("target", ["//evil.example", "https://evil.example/", ""])
def test_an_unsafe_next_after_the_panel_sign_in_leads_to_the_panel(client, target):
    from apps.accounts import totp

    staff = User.objects.create_user(phone="09120000031", password=PASSWORD, is_staff=True)
    secret, _ = totp.provision_for_user(staff)
    url = reverse("admin:login") + f"?next={target}"

    page = client.get(url).content.decode()
    signed_in = client.post(
        url,
        {
            "username": "09120000031",
            "password": PASSWORD,
            "otp_code": totp.code_at(secret),
            "next": target,
        },
    )

    assert f'name="next" value="{reverse("admin:index")}"' in page
    assert signed_in.status_code == 302 and signed_in["Location"] == reverse("admin:index")


def test_an_account_that_lost_panel_access_is_told_so_before_it_signs_in_again(client):
    user = User.objects.create_user(phone="09120000041", password=PASSWORD, is_staff=True)
    client.force_login(user, backend=PASSWORD_BACKEND)
    User.objects.filter(pk=user.pk).update(is_staff=False)
    url = reverse("admin:login") + "?next=/admin/"

    shown = client.get(url).content.decode()
    retried = client.post(
        url,
        {"username": user.phone, "password": PASSWORD, "otp_code": "000000", "next": "/admin/"},
    )

    assert "با حساب \u2068\u2066۰۹۱۲•••۰۰۴۱\u2069\u2069 وارد شدید" in shown
    # The refused sign-in says one thing: that account is not a manager's.
    assert retried.content.decode().count('class="errornote') == 1
    assert "وارد شدید" not in retried.content.decode()
