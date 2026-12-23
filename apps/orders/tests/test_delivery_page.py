"""The delivery page: what to order and from whom, and an action that was refused."""

import re
from datetime import date
from decimal import Decimal
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Plan, PlanSupplierLink, Product, SupplierItem, SupplierSettings
from apps.catalog.tests.test_plan_matching import make_offer
from apps.orders.tests.test_delivery import deliver, delivery_url, form_data, queued, staff_with
from apps.orders.tests.test_input_clock import event_id
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel
from apps.orders.tests.test_replacement import claim, item_action_url

pytestmark = pytest.mark.django_db(transaction=True)

DELIVERERS = ("view_order", "change_order", "view_orderitem", "change_orderitem")


def supply_box(body: str) -> str:
    return body.split('id="delivery-supply-title"', 1)[1].split("</section>", 1)[0]


def link_offers(plan, *names):
    for priority, name in enumerate(names, start=1):
        offer = make_offer(name, stock_status="in_stock", available=4)
        PlanSupplierLink.objects.create(plan=plan, supplier_item=offer, priority=priority)


def test_the_owner_sees_which_offer_to_order_and_from_whom(client, buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    link_offers(plan, "Main offer 1M", "Stand-in offer 1M", "Third offer 1M")
    SupplierSettings.objects.update_or_create(pk=1, defaults={"usdt_rate_toman": Decimal(100000)})
    client.force_login(operator)
    box = supply_box(client.get(delivery_url(item)).content.decode())
    assert box.index("Main offer 1M") < box.index("Stand-in offer 1M")
    # The third is a press away, not a third block of facts.
    assert "Third offer 1M" not in box
    more = unescape(re.search(r'href="([^"]+)">مشاهده‌ی ۱ پیشنهاد دیگر', box)[1])
    plan_page = reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk])
    assert urlsplit(more).path == plan_page
    assert "در انتظار تأیید" in box and "۴ موجود" in box and "حدود ۲۰۰,۰۰۰ تومان" in box
    main = PlanSupplierLink.objects.get(plan=plan, priority=1).supplier_item
    assert f">{main.product_id}</code>" in box
    supplier = reverse("admin:catalog_product_supplier_detail", args=[main.supplier.key])
    link = urlsplit(unescape(re.search(rf'href="({re.escape(supplier)}[^"]*)"', box)[1]))
    assert parse_qs(link.query)["return_to"] == [delivery_url(item)]


def test_the_supply_box_costs_the_same_however_many_offers_are_linked(
    client, buyer, plan, operator
):
    _, item = queued(buyer, plan, operator)
    client.force_login(operator)
    link_offers(plan, "One 1M")
    client.get(delivery_url(item))
    with CaptureQueriesContext(connection) as one:
        client.get(delivery_url(item))
    PlanSupplierLink.objects.filter(plan=plan).delete()
    link_offers(plan, *(f"Offer {n} 1M" for n in range(6)))
    with CaptureQueriesContext(connection) as six:
        client.get(delivery_url(item))
    assert len(six) == len(one)


def test_a_plan_without_an_offer_leads_the_owner_to_the_offers_and_back(
    client, buyer, plan, operator
):
    _, item = queued(buyer, plan, operator)
    client.force_login(operator)
    came_from = f"{reverse('admin:orders_order_changelist')}?tab=queued"
    page = client.get(delivery_url(item), {"return_to": came_from})
    box = supply_box(page.content.decode())
    href = unescape(re.search(r'href="([^"]+)">انتخاب تأمین‌کننده<', box)[1])
    target = urlsplit(href)
    assert target.path == reverse("admin:catalog_product_supplier_offers")
    query = parse_qs(target.query)
    assert query["plan"] == [str(plan.pk)]
    # The way back is this page, which still knows the queue it was opened from.
    back = urlsplit(query["return_to"][0])
    assert back.path == delivery_url(item) and parse_qs(back.query)["return_to"] == [came_from]


ASK_THE_OWNER = "محل خرید این محصول را از مدیر فروشگاه بپرسید."


@pytest.mark.parametrize("address", ["", "https://supplier.example/listing"])
def test_who_delivers_is_told_whom_to_ask_and_not_whether_there_is_an_address(
    client, buyer, plan, operator, address
):
    _, item = queued(buyer, plan, operator)
    link_offers(plan, "Main offer 1M")
    Plan.objects.filter(pk=plan.pk).update(supplier_url=address)
    client.force_login(staff_with(*DELIVERERS, "view_plan", "change_plan", "view_product"))
    box = supply_box(client.get(delivery_url(item)).content.decode())
    assert "Main offer 1M" not in box and "supplier" not in box and "href" not in box
    assert ASK_THE_OWNER in box
    # The product's own note is written for whoever delivers, so it stands in place of the line.
    Product.objects.filter(pk=plan.product_id).update(delivery_template="ایمیل و رمز")
    box = supply_box(client.get(delivery_url(item)).content.decode())
    assert "ایمیل و رمز" in box and ASK_THE_OWNER not in box and "supplier" not in box


def test_the_suppliers_address_reaches_only_the_owner_whatever_the_page_is_for(
    client, buyer, plan, operator
):
    _, item = queued(buyer, plan, operator)
    address = "https://supplier.example/listing"
    Plan.objects.filter(pk=plan.pk).update(supplier_url=address)
    deliverer = staff_with(*DELIVERERS, "add_refund", "view_plan", "change_plan")

    def pages(user):
        client.force_login(user)
        refused = {"expected_event_id": event_id(item), "note": ""}
        action = "claim" if item.status == "DELIVERED" else "cancel"
        yield client.get(delivery_url(item))
        yield client.post(delivery_url(item), form_data(item, "preview"))
        yield client.post(item_action_url(item, action), refused)

    for state in ("QUEUED", "DELIVERED", "REPLACEMENT_REQUESTED", "CANCELLED"):
        if state == "DELIVERED":
            deliver(item, operator)
        elif state == "REPLACEMENT_REQUESTED":
            claim(item, operator)
        elif state == "CANCELLED":
            cancel(item, operator, "warranty_refund")
        item.refresh_from_db()
        assert item.status == state
        for page in pages(operator):
            assert address in page.content.decode(), state
        for page in pages(deliverer):
            assert page.status_code in (200, 400)
            assert "supplier.example" not in page.content.decode(), state


def test_an_offer_the_supplier_removed_never_reads_as_in_stock(client, buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    link_offers(plan, "Main offer 1M")
    client.force_login(operator)
    assert "<dd>۴ موجود</dd>" in supply_box(client.get(delivery_url(item)).content.decode())
    # A refresh marks the offer and leaves the stock it last had.
    SupplierItem.objects.update(is_active=False, removed_at=timezone.now())
    box = supply_box(client.get(delivery_url(item)).content.decode())
    assert "۴ موجود" not in box and '<dd data-tone="problem">ناموجود</dd>' in box


def test_a_delivered_product_with_nothing_to_supply_has_no_supply_box(
    client, buyer, plan, operator
):
    _, item = queued(buyer, plan, operator)
    deliver(item, operator)
    client.force_login(operator)
    assert "delivery-supply-title" not in client.get(delivery_url(item)).content.decode()


@pytest.mark.parametrize(
    ("action", "data", "said", "kept"),
    [
        (
            "delay",
            {"hours": "90", "note": "تأمین‌کننده جواب نداد"},
            {"hours": "عددی از ۱ تا ۷۲"},
            'value="90"',
        ),
        (
            "cancel",
            {"reason": "supply_failure", "note": ""},
            {"note": "توضیح لغو را بنویسید."},
            "",
        ),
        ("delay", {"hours": "5", "note": ""}, {"note": "دلیل تأخیر را بنویسید."}, 'value="5"'),
        ("reject", {"note": ""}, {"note": "دلیل رد درخواست را بنویسید."}, ""),
        (
            "claim",
            {"reason": "", "note": "رمز کار نمی‌کند"},
            {"reason": "یکی از دلیل‌ها را انتخاب کنید."},
            "رمز کار نمی‌کند</textarea>",
        ),
        (
            "claim",
            {"reason": "", "note": ""},
            {"reason": "یکی از دلیل‌ها را انتخاب کنید.", "note": "یادداشت را بنویسید."},
            "",
        ),
    ],
)
def test_a_refused_action_returns_its_form_open_with_what_was_typed(
    client, buyer, plan, operator, action, data, said, kept
):
    _, item = queued(buyer, plan, operator)
    if action in ("claim", "reject"):
        deliver(item, operator)
    if action == "reject":
        claim(item, operator)
    client.force_login(operator)
    response = client.post(
        item_action_url(item, action), {"expected_event_id": event_id(item), **data}
    )
    body = response.content.decode()
    assert response.status_code == 400
    # The whole page of the product, not a page with one sentence and a way back.
    assert "delivery.html" in str([template.name for template in response.templates])
    form = body.split(f'action="{item_action_url(item, action)}"', 1)[1].split("</form>", 1)[0]
    # Each wrong box says what is wrong with it, under itself; the first one has the focus.
    for box, message in said.items():
        error = f"{action}-{box}-error"
        assert message in form.split(f'<ul class="errorlist" id="{error}">')[1].split("</ul>")[0]
        assert f'aria-invalid="true" aria-describedby="{error}"' in form
    assert form.count('aria-invalid="true"') == len(said)
    assert form.count("autofocus data-focus-on-load") == 1
    assert kept in form and data["note"] in form
    if action != "claim":
        assert body.count("<details open>") == 1
    # Coming back to it opens the page itself, not an address that takes no visit.
    assert f'data-posted="{delivery_url(item)}"' in body


def test_every_mistake_of_a_delivery_is_told_at_once_at_its_own_box(client, buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    client.force_login(operator)
    half = {"title_0": "ایمیل", "value_0": "", "title_1": "", "value_1": "secret"}
    data = form_data(item, step="preview", expires_on="2027/01/20", actual_cost="", **half)
    response = client.post(delivery_url(item), data)
    assert response.status_code == 400
    line = "در هر سطر، عنوان و مقدار را وارد کنید."
    errors = response.context["form"].errors
    assert errors["value_0"] == errors["title_1"] == [line]
    assert "title_0" not in errors and "value_1" not in errors and "__all__" not in errors
    assert errors["expires_on"] and errors["actual_cost"]
    # The first box to correct is the first in the page, whatever order the form checks them in.
    marked = re.findall(r'name="(\w+)"[^>]*aria-invalid="true"', response.content.decode())
    assert marked == ["value_0", "title_1", "expires_on", "actual_cost"]

    lines = dict.fromkeys(["title_0", "value_0", "title_1", "value_1"], "")
    empty = client.post(delivery_url(item), form_data(item, step="preview", **lines))
    assert empty.context["form"].errors == {"title_0": ["دست‌کم یک سطر اطلاعات تحویل بنویسید."]}
    past = client.post(delivery_url(item), form_data(item, step="preview", expires_on="1404/01/20"))
    assert past.context["form"].errors == {"expires_on": ["تاریخ پایان اشتراک گذشته است."]}


def test_a_refused_action_the_page_no_longer_offers_is_explained_at_its_top(
    client, buyer, plan, operator
):
    _, item = queued(buyer, plan, operator)
    stale = event_id(item)
    deliver(item, operator)
    client.force_login(operator)
    response = client.post(
        item_action_url(item, "delay"), {"expected_event_id": stale, "hours": "3", "note": "دیر شد"}
    )
    body = response.content.decode()
    assert response.status_code == 400
    assert body.count('role="alert"') == 1
    assert 'id="delay-hours"' not in body


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ("2027-01-01", "این تاریخ میلادی است. شمسی آن ۱۴۰۵/۱۰/۱۱ است."),
        ("0705/01/01", "تاریخ را به شکل سال/ماه/روز بنویسید"),
        ("1405/13/01", "تاریخ را به شکل سال/ماه/روز بنویسید"),
    ],
)
def test_the_end_of_a_subscription_is_read_as_jalali_only(
    client, buyer, plan, operator, typed, said
):
    _, item = queued(buyer, plan, operator)
    client.force_login(operator)
    response = client.post(delivery_url(item), form_data(item, "preview", expires_on=typed))
    assert response.status_code == 400
    [error] = response.context["form"].errors["expires_on"]
    assert said in error


def test_the_preview_always_says_when_the_subscription_ends(client, buyer, plan, operator):
    _, item = queued(buyer, plan, operator)
    client.force_login(operator)
    dated = client.post(delivery_url(item), form_data(item, "preview", expires_on="1405-10-30"))
    assert dated.context["preview"].expires_at == date(2027, 1, 20)
    assert "پایان اشتراک: ۳۰ دی ۱۴۰۵" in dated.content.decode()
    open_ended = client.post(delivery_url(item), form_data(item, "preview", expires_on=""))
    body = open_ended.content.decode()
    card = body.split("data-delivery-card", 1)[1].split("</section>", 1)[0]
    assert "پایان اشتراک: ندارد" in card
    # The real cost is the shop's own, so it stands outside the card the customer will see.
    assert "قیمت تأمین واقعی" not in card and "فقط در پنل، قیمت تأمین واقعی:" in body


def test_a_recorded_action_is_reported_as_done(client, buyer, plan, operator):
    """Green for what was finished, as on every other page of the panel."""
    _, item = queued(buyer, plan, operator)
    client.force_login(operator)

    def notice(response):
        [message] = response.context["messages"]
        return message.level_tag, str(message)

    delay = {"expected_event_id": event_id(item), "hours": "۳", "note": "دیر می‌رسد"}
    assert notice(client.post(item_action_url(item, "delay"), delay, follow=True)) == (
        "success",
        "تأخیر ثبت شد و مهلت تحویل عقب رفت.",
    )
    done = client.post(delivery_url(item), form_data(item, "confirm"), follow=True)
    assert notice(done) == ("success", "تحویل ثبت شد.")
    asked = {
        "expected_event_id": event_id(item),
        "reason": "details_failed",
        "note": "رمز کار نمی‌کند",
    }
    level, _ = notice(client.post(item_action_url(item, "claim"), asked, follow=True))
    assert level == "success"
    replaced = client.post(delivery_url(item), form_data(item, "confirm"), follow=True)
    assert notice(replaced) == ("success", "تعویض ثبت شد.")
