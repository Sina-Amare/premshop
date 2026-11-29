"""seed_catalog fills an empty catalogue and never rewrites one that is already there."""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command

from apps.catalog.management.commands import seed_catalog
from apps.catalog.models import Category, Product

pytestmark = pytest.mark.django_db


def test_product_introductions_are_editable_content_not_name_based_templates(seed, client):
    seed()
    product = Product.objects.get(slug="spotify-premium")
    section = product.sections.filter(kind="benefits").first()
    assert section is not None
    assert "دانلود" in product.short_description
    product.short_description = "متن معرفیِ ویرایش‌شده در پنل."
    product.seo_description = "توضیح جستجوی ویرایش‌شده."
    product.save()
    section.body = "متن امکاناتِ تنظیم‌شده برای همین محصول."
    section.save()
    seed()
    body = client.get(product.get_absolute_url()).content.decode()
    assert product.short_description in body and section.body in body
    assert 'content="توضیح جستجوی ویرایش‌شده."' in body


@pytest.fixture
def seed(settings, tmp_path, monkeypatch):
    """The command as the developer runs it, with the network refused.

    A mark for every seeded product is already on disk, so a run that attached
    one to a product it did not create would replace the operator's image.
    """
    settings.DEBUG = True
    settings.MEDIA_ROOT = tmp_path
    (tmp_path / "products").mkdir()
    for slug in seed_catalog.MARKS:
        (tmp_path / "products" / f"{slug}.svg").write_bytes(b'<svg viewBox="0 0 1 1"></svg>')

    def offline(*args, **kwargs):
        raise OSError("no network in tests")

    monkeypatch.setattr(seed_catalog.urllib.request, "urlopen", offline)
    return lambda: call_command("seed_catalog", stdout=StringIO(), stderr=StringIO())


def test_an_empty_database_gets_the_whole_mock_shop(seed):
    seed()

    assert Product.objects.count() == len(seed_catalog.PRODUCTS)
    chatgpt = Product.objects.get(slug="chatgpt-plus")
    assert chatgpt.plans.count() == 1
    assert chatgpt.image.name == "products/chatgpt-plus.svg"


def test_a_second_run_keeps_the_operators_edits_and_every_plan(seed):
    """It deleted and recreated every seeded product's plans and specs and wrote
    its own text and mark back over the operator's. From S4a an order line
    holds its plan by PROTECT, so a sold plan's row must outlive any re-seed."""
    seed()
    product = Product.objects.get(slug="chatgpt-plus")
    product.short_description = "متن خود اپراتور."
    product.image.name = "products/uploaded.png"
    product.save()
    category = product.category
    category.description = "مقدمه‌ی خود اپراتور."
    category.save()
    plans = list(product.plans.values_list("pk", "sale_price"))
    specs = list(product.specs.values_list("pk", flat=True))

    seed()

    product.refresh_from_db()
    category.refresh_from_db()
    assert product.short_description == "متن خود اپراتور."
    assert product.image.name == "products/uploaded.png"
    assert category.description == "مقدمه‌ی خود اپراتور."
    assert list(product.plans.values_list("pk", "sale_price")) == plans
    assert list(product.specs.values_list("pk", flat=True)) == specs
    assert Product.objects.count() == len(seed_catalog.PRODUCTS)
    assert Category.objects.count() == len(seed_catalog.CATEGORIES)


def test_reset_with_debug_off_raises_and_deletes_nothing(seed, settings):
    """It printed a refusal and exited 0, so a script that ran it saw a success."""
    from django.core.management.base import CommandError

    seed()
    settings.DEBUG = False

    with pytest.raises(CommandError, match="DEBUG"):
        call_command("seed_catalog", reset=True, no_images=True, stdout=StringIO())

    assert Product.objects.count() == len(seed_catalog.PRODUCTS)
    assert Category.objects.count() == len(seed_catalog.CATEGORIES)


@pytest.mark.parametrize(
    "flag,debug,database",
    [
        (False, True, "premshop_ui_review"),
        (True, False, "premshop_ui_review"),
        (True, True, "premshop"),
    ],
)
def test_extended_catalog_refuses_a_non_review_target(settings, monkeypatch, flag, debug, database):
    from django.core.management.base import CommandError
    from django.db import connection

    settings.DEBUG = debug
    settings.DEMO_CATALOG = flag
    monkeypatch.setitem(connection.settings_dict, "NAME", database)
    with pytest.raises(CommandError):
        call_command("seed_catalog", extended=True, no_images=True, stdout=StringIO())


def test_extended_catalog_has_use_categories_and_preserves_edits(settings, monkeypatch, db):
    from django.db import connection

    settings.DEBUG = True
    settings.DEMO_CATALOG = True
    monkeypatch.setitem(connection.settings_dict, "NAME", "test_premshop_ui_review")
    call_command("seed_catalog", extended=True, no_images=True, stdout=StringIO())
    assert Product.objects.count() == 26
    assert Product.objects.public().count() == 24
    assert [
        category.products.public().count() for category in Category.objects.order_by("sort_order")
    ] == [4, 2, 1, 5, 6, 3, 3]
    youtube = Product.objects.get(slug="youtube-premium")
    assert list(youtube.additional_categories.values_list("slug", flat=True)) == ["music"]
    product = Product.objects.get(slug="perplexity-pro")
    product.short_description = "Edited after seeding"
    product.save()
    plan = product.plans.first()
    plan.sale_price = 987654
    plan.save()
    before = list(Product.objects.values())
    call_command("seed_catalog", extended=True, no_images=True, stdout=StringIO())
    assert list(Product.objects.values()) == before
    plan.refresh_from_db()
    assert plan.sale_price == 987654
