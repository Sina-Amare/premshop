"""A product or plan form opened in the middle of another task leads back to it.

The supply pages, the lists and the guide open a form with ``return_to``. It has to survive
what a person really does there: a refused save, «save and continue», the page's own history
and delete links. A filtered list is the same promise, kept by Django's preserved filters.
"""

from __future__ import annotations

import re
from html import unescape
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Plan, Product
from apps.catalog.tests.test_admin import (  # noqa: F401
    catalogue,
    change_url,
    form_of,
    operator,
)
from apps.core.panel_links import RETURN_PARAM

pytestmark = pytest.mark.django_db


def offers_url() -> str:
    return f"{reverse('admin:catalog_product_supplier_offers')}?plan=7&q=spotify"


def opened_from(url: str, back: str) -> str:
    return f"{url}?{urlencode({RETURN_PARAM: back})}"


def way_back_link(body: str) -> tuple[str, str]:
    """The first line of the page: its address and its words. There is one, and no arrow beside it."""
    lines = re.findall(r'<p class="panel-back"><a href="([^"]+)">(.*?)</a>', body, re.S)
    assert len(lines) == 1, lines
    assert "arrow_forward" not in body[: body.index('class="panel-back"')]
    [(address, text)] = lines
    return unescape(address), " ".join(re.sub(r"<[^>]+>", "", text).split())


@pytest.mark.parametrize(
    "place, name",
    [
        ("admin:catalog_product_supplier_offers", "بازگشت به پیشنهادها"),
        ("admin:catalog_plan_changelist", "بازگشت به پلن‌ها"),
        ("admin:catalog_product_supplier_watch", "بازگشت به تأمین و سود پلن‌ها"),
    ],
)
@pytest.mark.parametrize("model", ["product", "plan"])
def test_the_form_names_the_page_it_leads_back_to(
    client, operator, catalogue, model, place, name  # noqa: F811
):
    product = catalogue["live"]
    pk = product.pk if model == "product" else product.plans.get().pk
    back = reverse(place)

    body = client.get(
        opened_from(reverse(f"admin:catalog_{model}_change", args=[pk]), back)
    ).content.decode()

    assert way_back_link(body) == (back, name)


def test_a_form_opened_on_its_own_leads_back_to_its_list(client, operator, catalogue):  # noqa: F811
    listing = reverse("admin:catalog_product_changelist")
    for url in (change_url(catalogue["live"]), reverse("admin:catalog_product_add")):
        body = client.get(url).content.decode()
        assert way_back_link(body) == (listing, "بازگشت به محصولات")

    popup = client.get(reverse("admin:catalog_product_add"), {"_popup": "1"}).content.decode()
    assert "panel-back" not in popup, "a small window is closed, it leads nowhere"


@pytest.mark.parametrize(
    "address", ["https://evil.example/admin/", "//evil.example/admin/", "/cart/", "javascript:x"]
)
def test_a_way_back_outside_the_panel_is_ignored(
    client, operator, catalogue, address  # noqa: F811
):
    product = catalogue["live"]
    url = opened_from(change_url(product), address)

    listing = reverse("admin:catalog_product_changelist")
    assert way_back_link(client.get(url).content.decode())[0] == listing

    response = client.post(url, form_of(client, url) | {"_save": ["1"]})
    assert response.status_code == 302
    assert urlsplit(response.url).path == listing


def test_the_way_back_survives_a_refused_save_and_ends_with_a_save(
    client, operator, catalogue  # noqa: F811
):
    product, back = catalogue["live"], offers_url()
    url = opened_from(change_url(product), back)

    refused = client.post(url, form_of(client, url) | {"name": [""], "_save": ["1"]})
    assert refused.status_code == 200, "positive control: an empty name is refused"
    assert way_back_link(refused.content.decode())[0] == back

    data = form_of(client, url) | {"name": ["نام تازه"], "_save": ["1"]}
    saved = client.post(url, data)
    assert (saved.status_code, saved.url) == (302, back)
    product.refresh_from_db()
    assert product.name == "نام تازه"
    messages = [str(m) for m in client.get(reverse("admin:index")).context["messages"]]
    assert any("نام تازه" in message for message in messages), messages


def test_saving_and_staying_keeps_the_way_back(client, operator, catalogue):  # noqa: F811
    back = offers_url()
    url = opened_from(change_url(catalogue["live"]), back)

    stayed = client.post(url, form_of(client, url) | {"_continue": ["1"]})

    assert stayed.status_code == 302
    assert urlsplit(stayed.url).path == change_url(catalogue["live"])
    assert parse_qs(urlsplit(stayed.url).query)[RETURN_PARAM] == [back]


def test_a_new_product_leads_back_too(client, operator, catalogue):  # noqa: F811
    """The offers page opens «افزودن محصول» for an offer that has none here yet."""
    back = offers_url()
    url = opened_from(reverse("admin:catalog_product_add"), back)
    assert way_back_link(client.get(url).content.decode())[0] == back
    data = form_of(client, url) | {
        "name": ["Canva Pro"],
        "slug": ["canva-pro"],
        "category": [str(catalogue["live"].category_id)],
        "delivery_type": [Product.DeliveryType.READY_ACCOUNT],
        "plans-TOTAL_FORMS": ["0"],
        "specs-TOTAL_FORMS": ["0"],
        "_save": ["1"],
    }

    response = client.post(url, data)

    assert Product.objects.filter(slug="canva-pro").exists(), response.content.decode()[:0]
    assert (response.status_code, response.url) == (302, back)


def test_a_plan_saved_from_the_supply_page_returns_there(client, operator, catalogue):  # noqa: F811
    plan = catalogue["live"].plans.get()
    back = reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])
    url = opened_from(reverse("admin:catalog_plan_change", args=[plan.pk]), back)
    data = form_of(client, url, "plan_form") | {"sale_price": ["250000"], "_save": ["1"]}

    response = client.post(url, data)

    assert (response.status_code, response.url) == (302, back)
    plan.refresh_from_db()
    assert plan.sale_price == 250000


@pytest.mark.parametrize("model", ["product", "plan"])
def test_a_filtered_list_comes_back_with_its_filters(
    client, operator, catalogue, model  # noqa: F811
):
    """The row's link carries the filters; the form's way back and its save both use them."""
    listing = reverse(f"admin:catalog_{model}_changelist")
    filters = "sale=open" if model == "plan" else "status__exact=active"
    kept = f"{filters}&q=live"
    body = client.get(f"{listing}?{kept}").content.decode()
    row = re.search(r'<a href="([^"]*/change/\?_changelist_filters=[^"]*)"', body)
    assert row, "the list has no row that keeps its filters"
    url = unescape(row.group(1))

    form = client.get(url).content.decode()
    assert dict(parse_qsl(urlsplit(way_back_link(form)[0]).query)) == dict(parse_qsl(kept))

    data = form_of(client, url, f"{model}_form") | {"_save": ["1"]}
    response = client.post(url, data)
    assert response.status_code == 302
    assert urlsplit(response.url).path == listing
    assert dict(parse_qsl(urlsplit(response.url).query)) == dict(parse_qsl(kept))


def test_the_history_and_delete_pages_lead_back_to_the_form(
    client, operator, catalogue  # noqa: F811
):
    product, back = catalogue["live"], offers_url()
    for page in ("history", "delete"):
        url = opened_from(reverse(f"admin:catalog_product_{page}", args=[product.pk]), back)
        address, words = way_back_link(client.get(url).content.decode())
        assert words == f"بازگشت به \u2068{product.name}\u2069", page
        assert urlsplit(address).path == change_url(product), page
        assert parse_qs(urlsplit(address).query)[RETURN_PARAM] == [back], page


def test_choosing_a_supplier_keeps_the_way_back_through_the_filters(
    client, operator, catalogue  # noqa: F811
):
    """The guide opens the offers for one plan, and searching there must not lose the form."""
    product = catalogue["live"]
    plan = product.plans.get()
    back = f"{change_url(product)}#plans-group"
    offers = reverse("admin:catalog_product_supplier_offers")

    body = client.get(f"{offers}?plan={plan.pk}&{urlencode({RETURN_PARAM: back})}").content.decode()
    bar = body[body.index('id="supply-plan-bar"') :].split("</section>", 1)[0]
    links = {
        " ".join(re.sub(r"<[^>]+>", "", words).split()): unescape(href)
        for href, words in re.findall(r'<a [^>]*href="([^"]*)"[^>]*>(.*?)</a>', bar, re.S)
    }

    assert links["بازگشت به محصول"] == back
    # The link that opens the same page by another name would lead round in a circle.
    assert "جزئیات محصول" not in links
    assert f'name="{RETURN_PARAM}" value="{back}"' in body, "the search form keeps it"

    elsewhere = client.get(
        f"{offers}?plan={plan.pk}&{RETURN_PARAM}={quote('https://evil.example/', safe='')}"
    ).content.decode()
    assert "evil.example" not in elsewhere


@pytest.fixture
def helper(client) -> User:
    """Staff who may edit the catalogue and is not the owner."""
    staff = User.objects.create_user("helper@example.test", "x", is_staff=True)
    staff.user_permissions.set(
        Permission.objects.filter(
            content_type__app_label="catalog",
            codename__in=[
                f"{action}_{model}"
                for action in ("view", "change")
                for model in ("product", "plan", "category", "banner")
            ],
        )
    )
    client.force_login(staff)
    return staff


def test_a_way_back_grants_nothing(client, helper):
    """The offers page is the owner's. A form may lead there, and the page still asks."""
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    product = Product.objects.create(category=category, name="ChatGPT", slug="chatgpt")
    plan = Plan.objects.create(product=product, title="۱ ماهه", cost_price=1, sale_price=2)
    back = f"{reverse('admin:catalog_product_supplier_offers')}?plan={plan.pk}"

    assert client.get(opened_from(change_url(product), back)).status_code == 200
    assert client.get(back).status_code == 403
