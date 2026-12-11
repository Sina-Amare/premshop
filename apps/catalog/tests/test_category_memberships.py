import re
from pathlib import Path

import pytest
from django.conf import settings
from django.db.models import ProtectedError
from django.urls import reverse

from apps.catalog.models import Category, Product
from apps.catalog.tests.test_admin import catalogue as catalogue
from apps.catalog.tests.test_admin import form_of
from apps.catalog.tests.test_admin import operator as operator

pytestmark = pytest.mark.django_db


def test_secondary_listing_uses_public_products_and_main_breadcrumb(client, catalogue):
    live = catalogue["live"]
    main = live.category
    secondary = Category.objects.create(name="Music", slug="music")
    live.additional_categories.add(main, secondary)
    catalogue["draft"].additional_categories.add(secondary)
    catalogue["gone"].additional_categories.add(secondary)

    for category in (main, secondary):
        response = client.get(reverse("category", args=[category.slug]))
        assert response.context["products"] == [live]
        assert {row.pk: row.product_count for row in response.context["nav_categories"]} == {
            main.pk: 1,
            secondary.pk: 1,
        }

    detail = client.get(live.get_absolute_url())
    assert f'href="/c/{main.slug}/"' in detail.content.decode()
    assert detail.context["structured_data"]["itemListElement"][1]["name"] == main.name
    assert f'data-dept-tone="{main.tone}"' in detail.content.decode()
    home = client.get(reverse("home"))
    assert [(category, rows) for category, rows in home.context["by_category"]] == [(main, [live])]


def test_home_band_counts_every_product_its_category_page_lists(client, catalogue):
    main = catalogue["live"].category
    music = Category.objects.create(name="Music", slug="music")
    own = Product.objects.create(slug="own", name="own", status="active", category=music)
    own.additional_categories.add(main)
    listed = len(client.get(reverse("category", args=[main.slug])).context["products"])
    home = client.get(reverse("home"))
    nav = {category.slug: category.product_count for category in home.context["nav_categories"]}
    bands = {category.slug: category.product_count for category, _ in home.context["by_category"]}
    assert bands == nav == {main.slug: listed, "music": 1}


def test_the_all_products_menu_lists_each_public_product_in_every_department_it_is_in(
    client, catalogue
):
    live = catalogue["live"]
    music = Category.objects.create(name="Music", slug="music")
    live.additional_categories.add(music)
    catalogue["draft"].additional_categories.add(music)
    catalogue["gone"].additional_categories.add(music)
    first = Product.objects.create(
        slug="aardvark", name="aardvark", status="active", category=music
    )
    page = client.get(reverse("home"))
    menu = {group["category"].slug: group["products"] for group in page.context["nav_directory"]}
    # Department by department as the header orders them, each product by name.
    assert list(menu) == [category.slug for category in page.context["nav_categories"]]
    assert menu == {live.category.slug: [live], "music": [first, live]}
    body = page.content.decode()
    assert body.count(f'href="{first.get_absolute_url()}"') >= 2  # the wide menu and the narrow one


def test_panel_saves_memberships_and_rejects_repeating_main(client, operator, catalogue):
    product = catalogue["live"]
    extra = Category.objects.create(name="Music", slug="music")
    url = reverse("admin:catalog_product_change", args=[product.pk])
    data = form_of(client, url)
    data["additional_categories"] = [str(extra.pk)]
    assert client.post(url, data).status_code == 302
    assert list(product.additional_categories.all()) == [extra]

    data["additional_categories"] = [str(product.category_id)]
    response = client.post(url, data)
    assert "additional_categories" in response.context["adminform"].form.errors
    assert list(product.additional_categories.all()) == [extra]


def test_search_finds_a_product_by_each_category_that_lists_it(client, operator, catalogue):
    product = catalogue["live"]
    extra = Category.objects.create(name="موسیقی", slug="music")
    url = reverse("admin:catalog_product_change", args=[product.pk])
    data = form_of(client, url)
    data["additional_categories"] = [str(extra.pk)]
    assert client.post(url, data).status_code == 302
    catalogue["draft"].additional_categories.add(extra)
    assert list(Product.objects.public().search("موسیقی")) == [product]

    extra.name = "پادکست"
    extra.save()
    assert list(Product.objects.public().search("پادکست")) == [product]

    product.additional_categories.remove(extra)
    assert not Product.objects.public().search("پادکست").exists()


def test_category_visuals_are_selected_in_panel_and_previewed_before_save(
    client, operator, catalogue
):
    add = reverse("admin:catalog_category_add")
    data = {
        "name": "Audio",
        "slug": "audio",
        "sort_order": "0",
        "icon": "music",
        "tone": "plum",
        "art": "headphones",
    }
    preview = client.post(reverse("admin:catalog_category_add_preview"), data)
    assert preview.status_code == 200
    assert 'data-dept-tone="plum"' in preview.content.decode()
    assert "#i-music" in preview.content.decode()
    assert 'data-dept-art="headphones"' in preview.content.decode()
    assert not Category.objects.filter(slug="audio").exists()

    assert client.post(add, data).status_code == 302
    live = catalogue["live"]
    live.additional_categories.add(Category.objects.get(slug="audio"))
    page = client.get(reverse("category", args=["audio"])).content.decode()
    assert 'data-dept-tone="plum"' in page
    assert "#i-music" in page
    assert 'data-dept-art="headphones"' in page

    data.update(slug="collection", icon="game", tone="olive", art="generic")
    assert client.post(add, data).status_code == 302
    live.additional_categories.add(Category.objects.get(slug="collection"))
    generic = client.get(reverse("category", args=["collection"])).content.decode()
    assert 'data-dept-tone="olive"' in generic
    assert 'href="#i-game"' in generic
    assert 'data-dept-art="generic"' in generic

    data.update(slug="forged", tone="#fff", icon="unknown", art="../base")
    response = client.post(add, data)
    assert set(response.context["adminform"].form.errors) >= {"tone", "icon", "art"}
    assert not Category.objects.filter(slug="forged").exists()


def test_main_category_is_protected_when_there_are_additional_categories(catalogue):
    product = catalogue["live"]
    extra = Category.objects.create(name="Music", slug="music")
    product.additional_categories.add(extra)

    with pytest.raises(ProtectedError):
        product.category.delete()
    extra.delete()
    product.refresh_from_db()
    assert product.category.slug == "ai"


def test_category_tones_keep_aa_contrast_under_banner_highlights():
    stylesheet = (Path(settings.BASE_DIR) / "static/css/storefront.css").read_text(encoding="utf-8")
    tones = dict(re.findall(r"--category-([a-z]+):#([0-9a-f]{6});", stylesheet))
    assert tones.keys() == set(Category.Tone.values)

    def linear(channel):
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    for tone, colour in tones.items():
        # White behind the text reaches 26% at the lightest stop.
        components = [int(colour[i : i + 2], 16) / 255 for i in (0, 2, 4)]
        red, green, blue = (linear(0.26 + channel * 0.74) for channel in components)
        luminance = 0.2126 * red + 0.7152 * green + 0.0722 * blue
        assert 1.05 / (luminance + 0.05) >= 4.5, tone
