"""The panel's shell on the server side: the palette's cache, the way out, the error pages."""

from __future__ import annotations

import pytest
from django.conf import settings
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product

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
