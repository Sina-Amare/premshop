"""The steps beside the product form (apps/catalog/admin_guide.py).

Somebody who has never published a product reads them to learn what is missing and where to
fill it, so each link has to end at an element of the form, and a step must not call itself
done while publishing still refuses it.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Plan, PlanSupplierLink, Product
from apps.catalog.tests.test_admin import (  # noqa: F401
    FormFields,
    add_row,
    catalogue,
    change_url,
    errors_under,
    form_of,
    media,
    operator,
    png,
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


def test_publishing_on_the_form_needs_what_checkout_needs(
    client, operator, catalogue  # noqa: F811
):
    """The form put a product on the shop whose plans the checkout then refused to sell."""
    draft = catalogue["draft"]
    Plan.objects.filter(product=draft).update(input_type="unreviewed", telegram_required=None)
    url = change_url(draft)
    data = form_of(client, url) | {"status": ["active"], "_save": ["1"]}

    answer = client.post(url, data)

    assert answer.status_code == 200
    draft.refresh_from_db()
    assert draft.status == Product.Status.DRAFT
    links = dict(steps(answer.content.decode())["plans"]["links"])
    assert "نوع اطلاعات فعال‌سازی" in links["#id_plans-0-input_type"]
    # As a draft it may still be saved.
    assert client.post(url, data | {"status": ["draft"]}).status_code == 302


def test_a_refused_publish_keeps_the_link_that_was_typed(client, operator, catalogue):  # noqa: F811
    """The box left the refused form, and the next save made a link from the name instead."""
    draft = catalogue["draft"]
    Product.objects.filter(pk=draft.pk).update(usage_notes="")
    url = change_url(draft)
    data = form_of(client, url) | {"slug": ["typed-link"], "status": ["active"], "_save": ["1"]}

    refused = client.post(url, data)

    assert refused.status_code == 200
    box = re.search(r'<input[^>]*name="slug"[^>]*>', refused.content.decode())
    assert box and 'value="typed-link"' in box[0]
    again = data | {"usage_notes": ["موضوعیت ندارد"]}
    assert client.post(url, again).status_code == 302
    draft.refresh_from_db()
    assert (draft.slug, draft.status) == ("typed-link", Product.Status.ACTIVE)
    # Now it is fixed.
    assert not re.search(r'<input[^>]*name="slug"', client.get(url).content.decode())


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


def test_a_refused_save_asks_for_every_chosen_file_again(
    client, operator, catalogue, media, settings  # noqa: F811
):
    """A browser empties the file boxes of a page that comes back. Nothing said so, and the
    product went live without its logo, its picture and its film."""
    draft = catalogue["draft"]
    clip = settings.BASE_DIR / "apps/catalog/tests/fixtures/product-demo.mp4"
    url = change_url(draft)
    data = form_of(client, url) | {"status": ["active"], "usage_notes": [""], "_save": ["1"]}
    row = add_row(data, "sections", kind="benefits", title="امکانات", image_alt="نمایی از ابزار")
    data["image"] = SimpleUploadedFile("logo.png", png((600, 600)))
    data[f"{row}-image"] = SimpleUploadedFile("step.png", png((800, 500)))
    data[f"{row}-video"] = SimpleUploadedFile("clip.mp4", clip.read_bytes())

    body = client.post(url, data).content.decode()

    for box in ("image", f"{row}-image", f"{row}-video"):
        assert "فایل را دوباره انتخاب کنید." in errors_under(body, box), box
    assert "دوباره انتخاب" not in errors_under(body, f"{row}-poster"), "nothing was chosen here"
    notice = body[body.index('class="errornote') :].split("</div>", 1)[0]
    assert "فایل‌های انتخاب‌شده هم ذخیره نشد. دوباره انتخابشان کنید." in notice
    found = steps(body)
    assert ("#id_image", "تصویر: فایل را دوباره انتخاب کنید.") in found["media"]["links"]
    film = dict(found["texts"]["links"])[f"#id_{row}-video"]
    assert film == "امکانات، ویدیو: فایل را دوباره انتخاب کنید."

    # Only what was asked for is put right, and no file is chosen again.
    again = FormFields.read(body, "product_form") | {"usage_notes": ["موضوعیت ندارد"]}
    refused = client.post(url, again).content.decode()

    assert "این بخش تصویری ندارد." in errors_under(refused, f"{row}-image_alt")
    assert "دوباره انتخابشان کنید" not in refused, "this time no file was sent"
    draft.refresh_from_db()
    assert draft.status == Product.Status.DRAFT


def test_a_file_that_was_itself_refused_is_told_why_and_nothing_else(
    client, operator, catalogue, media  # noqa: F811
):
    url = change_url(catalogue["draft"])
    data = form_of(client, url) | {"image": SimpleUploadedFile("logo.png", b"no picture")}

    under = errors_under(client.post(url, data).content.decode(), "image")

    assert "یا خراب است" in under and "دوباره انتخاب" not in under


def test_a_status_changed_meanwhile_is_still_listed_beside_a_file(
    client, operator, catalogue, media  # noqa: F811
):
    draft = catalogue["draft"]
    url = change_url(draft)
    data = form_of(client, url) | {"status": ["active"]}
    data["image"] = SimpleUploadedFile("logo.png", png((600, 600)))
    Product.objects.filter(pk=draft.pk).update(status=Product.Status.UNAVAILABLE)

    found = steps(client.post(url, data).content.decode())

    assert [href for href, _ in found["publish"]["links"]] == ["#id_status", "#id_status"]
    assert "#id_image" in dict(found["media"]["links"])


def test_a_product_with_no_picture_says_so_when_all_else_is_done(
    client, operator, catalogue, media  # noqa: F811
):
    live = catalogue["live"]
    url = change_url(live)
    before = steps(client.get(url).content.decode())["media"]
    assert before["state"] == "done" and "بدون تصویر" in before["text"]

    data = form_of(client, url) | {"image": SimpleUploadedFile("logo.png", png((600, 600)))}
    assert client.post(url, data).status_code == 302

    assert "بدون تصویر" not in steps(client.get(url).content.decode())["media"]["text"]


def test_enter_in_a_box_saves_and_opens_no_empty_form(client, operator, catalogue):  # noqa: F811
    product = catalogue["live"]
    for url in (
        change_url(product),
        reverse("admin:catalog_category_change", args=[product.category_id]),
        reverse("admin:catalog_product_add"),
    ):
        body = client.get(url).content.decode()
        # A browser presses the first of them for Enter, whether it is on the screen or not.
        first = re.search(r'<button type="submit"[^>]*>', body)
        assert first and "_addanother" not in first[0] and "_continue" not in first[0], url


def test_a_row_that_is_being_deleted_has_nothing_to_put_right(
    client, operator, catalogue  # noqa: F811
):
    url = change_url(catalogue["live"])
    data = form_of(client, url) | {
        "name": [""],
        "plans-0-sale_price": [""],
        "plans-0-DELETE": ["on"],
        "_save": ["1"],
    }

    found = steps(client.post(url, data).content.decode())

    targets = {href for step in found.values() for href, _ in step["links"]}
    assert "#id_name" in targets
    assert "#id_plans-0-sale_price" not in targets


def test_a_message_that_names_no_plan_is_given_its_name(client, operator, catalogue):  # noqa: F811
    """«نیاز به تلگرام را مشخص کنید.» on a product of six plans left five of them to open."""
    product = catalogue["live"]
    url = change_url(product)
    data = form_of(client, url) | {
        "plans-0-input_type": [Plan.InputType.EMAIL],
        "plans-0-requires_customer_input": ["on"],
        "plans-0-telegram_required": [""],
        "_save": ["1"],
    }

    body = client.post(url, data).content.decode()

    links = dict(steps(body)["plans"]["links"])
    assert links["#id_plans-0-telegram_required"].startswith(f"{product.plans.get().title}: ")
    # The line under the title said again what the notice above the form says.
    assert "دوباره ذخیره را بزنید" not in body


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


def test_a_supplier_address_is_kept_from_a_helper_and_by_their_save(
    client, helper, catalogue  # noqa: F811
):
    product = catalogue["live"]
    plan = product.plans.get()
    Plan.objects.filter(pk=plan.pk).update(supplier_url="https://t.example.test/private_shop")
    plan_form = reverse("admin:catalog_plan_change", args=[plan.pk])

    for url in (change_url(product), plan_form):
        body = client.get(url).content.decode()
        assert "private_shop" not in body
        assert "لینک تأمین‌کننده" not in body
        # The cost is a required answer, so whoever edits plans has it (ADR-0014).
        assert "cost_price" in body
        form_id = "plan_form" if url == plan_form else "product_form"
        data = form_of(client, url, form_id) | {"_save": ["1"]}
        assert client.post(url, data).status_code == 302

    plan.refresh_from_db()
    assert plan.supplier_url == "https://t.example.test/private_shop"


def test_who_may_only_look_sees_no_cost_and_no_profit(client, catalogue):  # noqa: F811
    product = catalogue["live"]
    plan = product.plans.get()
    Plan.objects.filter(pk=plan.pk).update(cost_price=123456)
    pages = [
        change_url(product),
        reverse("admin:catalog_plan_change", args=[plan.pk]),
        reverse("admin:catalog_plan_changelist"),
    ]
    viewer = User.objects.create_user("viewer@example.test", "x", is_staff=True)
    viewer.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "view_plan", "view_category"])
    )
    client.force_login(viewer)
    for url in pages:
        response = client.get(url)
        body = response.content.decode()
        assert response.status_code == 200
        assert panel_toman(123456) not in body and "123456" not in body, url
        assert "قیمت تأمین" not in body and "column-margin" not in body, url

    client.force_login(User.objects.create_superuser("owner@example.test"))
    bodies = [client.get(url).content.decode() for url in pages]
    assert "123456" in bodies[0] and "123456" in bodies[1]
    assert "column-margin" in bodies[2], "positive control: the owner's list has the column"


def test_the_plan_list_answers_no_question_about_what_is_hidden(
    client, helper, catalogue  # noqa: F811
):
    """A filter typed into the address found the plan or did not, which gave a hidden cost or
    a supplier's address away piece by piece."""
    plan = catalogue["live"].plans.get()
    Plan.objects.filter(pk=plan.pk).update(
        cost_price=123456,
        min_profit=123456,
        cost_before_stopgap=123456,
        supplier_url="https://t.example.test/private_shop",
    )
    url = reverse("admin:catalog_plan_changelist")
    viewer = User.objects.create_user("viewer@example.test", "x", is_staff=True)
    viewer.user_permissions.set(Permission.objects.filter(codename="view_plan"))
    owner = User.objects.create_superuser("owner@example.test")
    # An editor has the cost on the form; the supplier is the owner's alone (ADR-0014).
    for account, cost, supplier in ((viewer, 400, 400), (helper, 200, 400), (owner, 200, 200)):
        client.force_login(account)
        for name in ("cost_price", "min_profit", "cost_before_stopgap"):
            assert client.get(url, {f"{name}__gte": "123456"}).status_code == cost, account
        asked = {"supplier_url__startswith": "https://t."}
        assert client.get(url, asked).status_code == supplier, account
        assert client.get(url, {"is_available__exact": "1"}).status_code == 200, account


def test_a_date_that_can_only_be_read_is_jalali(client, catalogue):  # noqa: F811
    product = catalogue["live"]
    Product.objects.filter(pk=product.pk).update(facts_checked_on=date(2026, 12, 6))
    begins = datetime(2026, 12, 6, 8, 41, tzinfo=UTC)
    Plan.objects.filter(product=product).update(promo_starts_at=begins, promo_price=150000)
    viewer = User.objects.create_user("viewer@example.test", "x", is_staff=True)
    viewer.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "view_plan", "view_category"])
    )
    client.force_login(viewer)

    body = client.get(change_url(product)).content.decode()

    assert "۱۵ آذر ۱۴۰۵" in body and "۱۵ آذر ۱۴۰۵، ۱۲:۱۱" in body
    assert "2026" not in body.split('id="content"', 1)[1].split("<footer", 1)[0]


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
