"""The steps beside the product form (apps/catalog/admin_guide.py).

Somebody who has never published a product reads them to learn what is missing and where to
fill it, so each link has to end at an element of the form, and a step must not call itself
done while publishing still refuses it.
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Plan, PlanSupplierLink, Product
from apps.catalog.tests.test_admin import (  # noqa: F401
    catalogue,
    change_url,
    form_of,
    operator,
)
from apps.catalog.tests.test_catalog_way_back import helper  # noqa: F401
from apps.catalog.tests.test_plan_matching import make_offer
from apps.core.formatting import panel_toman
from apps.core.panel_links import RETURN_PARAM

pytestmark = pytest.mark.django_db

ORDER = ["basics", "plans", "supply", "delivery", "texts", "media", "search", "publish"]


def guide(body: str) -> str:
    return body[body.index('id="form-guide"') :].split("</section>", 1)[0]


def steps(body: str) -> dict[str, dict[str, Any]]:
    """Each step of the guide: its state, its links and its text."""
    found = {}
    for key, state, inner in re.findall(
        r'<li class="form-guide__step" data-step="(\w+)" data-state="(\w+)">(.*?)'
        r'(?=<li class="form-guide__step"|</ol>)',
        guide(body),
        re.S,
    ):
        found[key] = {
            "state": state,
            "links": [
                (unescape(href), " ".join(re.sub(r"<[^>]+>", "", words).split()))
                for href, words in re.findall(r'<a [^>]*href="([^"]*)"[^>]*>(.*?)</a>', inner, re.S)
            ],
            "text": " ".join(unescape(re.sub(r"<[^>]+>", " ", inner)).split()),
        }
    return found


def ids(body: str) -> set[str]:
    return set(re.findall(r'\sid="([^"]+)"', body))


def test_the_steps_stand_in_working_order_and_lead_into_the_form(
    client, operator, catalogue  # noqa: F811
):
    for url in (change_url(catalogue["draft"]), reverse("admin:catalog_product_add")):
        body = client.get(url).content.decode()
        found = steps(body)
        assert list(found) == ORDER, url
        anchors = {
            href[1:] for step in found.values() for href, _ in step["links"] if href[0] == "#"
        }
        assert len(anchors) >= len(ORDER) - 1, "positive control: the steps link to the form"
        assert anchors <= ids(body), sorted(anchors - ids(body))


def test_a_step_says_what_is_missing_and_opens_the_field(client, operator, catalogue):  # noqa: F811
    draft = catalogue["draft"]
    Product.objects.filter(pk=draft.pk).update(aliases="", usage_notes="")
    Plan.objects.filter(product=draft).update(input_type="unreviewed", telegram_required=None)

    body = client.get(change_url(draft)).content.decode()
    found = steps(body)

    assert {key for key, step in found.items() if step["state"] == "missing"} == {
        "plans",
        "texts",
        "search",
    }
    targets = {href for step in found.values() for href, _ in step["links"]}
    assert {"#id_aliases", "#id_usage_notes", "#id_plans-0-input_type"} <= targets
    assert found["basics"]["state"] == "done"
    assert found["publish"]["state"] == "open"
    # Every gap publishing names is in the guide, and nothing else is called missing.
    gaps = sum(len(step["links"]) for step in found.values() if step["state"] == "missing")
    assert gaps >= len(draft.publish_problems())


def test_the_guide_and_publishing_agree(client, operator, catalogue):  # noqa: F811
    """A guide of finished steps is a promise that «منتشرشده» will be accepted."""
    draft = catalogue["draft"]
    body = client.get(change_url(draft)).content.decode()
    states = {key: step["state"] for key, step in steps(body).items() if key != "supply"}
    assert states.pop("publish") == "open"
    assert set(states.values()) == {"done"}, states

    data = form_of(client, change_url(draft)) | {"status": ["active"], "_save": ["1"]}
    assert client.post(change_url(draft), data).status_code == 302
    draft.refresh_from_db()
    assert draft.status == Product.Status.ACTIVE
    published = steps(client.get(change_url(draft)).content.decode())
    assert published["publish"]["state"] == "done"


def test_a_refused_save_points_at_each_field_it_named(client, operator, catalogue):  # noqa: F811
    url = change_url(catalogue["live"])
    data = form_of(client, url) | {"name": [""], "plans-0-sale_price": [""], "_save": ["1"]}

    body = client.post(url, data).content.decode()

    found = steps(body)
    assert found["basics"]["state"] == found["plans"]["state"] == "missing"
    # «این قسمت را پر کنید.» twice says nothing about where, so each line names its field.
    assert ("#id_name", "نام: این قسمت را پر کنید.") in found["basics"]["links"]
    price = dict(found["plans"]["links"])["#id_plans-0-sale_price"]
    assert price.startswith("۱ ماهه، قیمت فروش") and price.endswith("این قسمت را پر کنید.")
    assert not [
        step for step in found.values() if step["state"] == "done"
    ], "nothing was saved, so nothing is done"


def test_each_plan_says_whether_it_has_a_supplier(client, operator, catalogue):  # noqa: F811
    product = catalogue["live"]
    linked = product.plans.get()
    bare = Plan.objects.create(product=product, title="۳ ماهه", cost_price=1, sale_price=600000)
    PlanSupplierLink.objects.create(plan=linked, supplier_item=make_offer("GPT 1M"), priority=1)

    step = steps(client.get(change_url(product)).content.decode())["supply"]

    assert step["state"] == "open", "one plan still has nobody"
    links = dict((words, href) for href, words in step["links"])
    choose = urlsplit(links["انتخاب تأمین‌کننده"])
    assert choose.path == reverse("admin:catalog_product_supplier_offers")
    query = parse_qs(choose.query)
    assert query["plan"] == [str(bare.pk)]
    assert query[RETURN_PARAM] == [f"{change_url(product)}#plans-group"]
    manage = reverse("admin:catalog_product_supplier_watch_plan", args=[linked.pk])
    assert any(urlsplit(href).path == manage for href, _ in step["links"])


def test_only_the_owner_reads_about_suppliers_on_the_form(client, helper, catalogue):  # noqa: F811
    product = catalogue["live"]
    PlanSupplierLink.objects.create(
        plan=product.plans.get(), supplier_item=make_offer("GPT 1M"), priority=1
    )
    plan_form = reverse("admin:catalog_plan_change", args=[product.plans.get().pk])

    body = client.get(change_url(product)).content.decode()

    assert list(steps(body)) == [key for key in ORDER if key != "supply"]
    for page in (body, client.get(plan_form).content.decode()):
        assert "/suppliers/" not in page
        assert "انتخاب تأمین‌کننده" not in page


def test_the_form_costs_the_same_with_more_plans(client, operator, catalogue):  # noqa: F811
    product = catalogue["live"]

    def cost() -> int:
        with CaptureQueriesContext(connection) as queries:
            assert client.get(change_url(product)).status_code == 200
        return len(queries)

    def grow(count: int) -> None:
        for i in range(count):
            plan = Plan.objects.create(
                product=product, title=f"{i} ماهه", cost_price=1, sale_price=2, sort_order=i
            )
            PlanSupplierLink.objects.create(
                plan=plan, supplier_item=make_offer(f"GPT {plan.pk}"), priority=1
            )

    grow(2)
    cost()
    few = cost()
    grow(4)
    assert cost() == few


def test_somebody_who_may_only_look_gets_a_page_to_read(client, catalogue):  # noqa: F811
    """The same page without its boxes named a hidden field, kept a bar with nothing in it,
    and sent its links to boxes that were not there."""
    viewer = User.objects.create_user("viewer@example.test", "x", is_staff=True)
    viewer.user_permissions.set(
        Permission.objects.filter(content_type__app_label="catalog", codename__startswith="view_")
    )
    client.force_login(viewer)
    draft = catalogue["draft"]
    Product.objects.filter(pk=draft.pk).update(short_description="", usage_notes="")
    plan = Plan.objects.filter(product=draft).get()

    body = client.get(change_url(draft)).content.decode()
    found = steps(body)
    anchors = {href[1:] for step in found.values() for href, _ in step["links"]}
    assert found["texts"]["state"] == "missing", "positive control: there is a gap to link"
    assert anchors <= ids(body), sorted(anchors - ids(body))
    assert "x-sort:handle" not in body, "no row of theirs can be moved"
    assert "نشانی محصول پس از انتشار" not in body, "a draft's address is not fixed"

    plan_page = client.get(reverse("admin:catalog_plan_change", args=[plan.pk])).content.decode()
    for page in (body, plan_page):
        assert 'name="_save"' not in page and 'class="save-bar"' not in page
        assert "Stock version" not in page
        assert panel_toman(plan.sale_price, with_unit=False) in page
