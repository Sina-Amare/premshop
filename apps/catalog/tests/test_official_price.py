"""What a subscription costs at its own maker, beside what it costs here."""

# ruff: noqa: F811

from __future__ import annotations

import io
import json
import re
from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog import transfer
from apps.catalog.models import Plan, Product, ProductSection, SupplierSettings
from apps.catalog.tests.test_admin import (  # noqa: F401
    catalogue,
    change_url,
    form_of,
    operator,
    plan_prefix,
)
from apps.catalog.tests.test_cards import offers  # noqa: F401
from apps.catalog.tests.test_catalog_way_back import helper  # noqa: F401
from apps.catalog.tests.test_plan_terms import give, in_sight, page_of, pair  # noqa: F401

pytestmark = pytest.mark.django_db

OFFICIAL, OPEN = "قیمت رسمی", "دیدن عکس قیمت رسمی"


@pytest.fixture(autouse=True)
def _own_media(settings: Any, tmp_path: Any) -> None:
    settings.MEDIA_ROOT = tmp_path


def rate(toman: int | None) -> None:
    SupplierSettings.objects.update_or_create(pk=1, defaults={"usdt_rate_toman": toman})


def picture(size: tuple[int, int] = (1000, 640)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, "teal").save(out, "PNG")
    return out.getvalue()


def with_picture(product: Product) -> Product:
    product.official_price_image.save("card.png", ContentFile(picture()))
    return product


def compared(client: Client, plan: Plan, chosen: Plan | None = None) -> str:
    """The words of the comparison the buyer sees, or nothing."""
    body = page_of(client, plan, chosen)
    for block in re.split(r"(?=<div data-plan-terms)", body)[1:]:
        if not re.match(r"[^>]* hidden>", block) and 'class="official"' in block:
            return in_sight(block[block.index('<div class="official"') : block.index("</dl>")])
    return ""


# On the page


def test_the_official_price_and_the_saving_are_told_for_the_chosen_plan(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    first, second = pair
    rate(291_000)
    give(first, official_price_usd=20)
    give(second, official_price_usd="54.50")
    assert compared(client, first) == (
        "قیمت رسمی ۲۰ دلار حدود ۵,۸۲۰,۰۰۰ تومان سود شما از این خرید حدود ۴,۳۷۰,۰۰۰ تومان"
    )
    # 15,859,500, less the discounted price that is asked now.
    assert compared(client, first, second) == (
        "قیمت رسمی ۵۴٫۵ دلار حدود ۱۵,۸۶۰,۰۰۰ تومان سود شما از این خرید حدود ۱۲,۰۸۰,۰۰۰ تومان"
    )


def test_the_saving_on_a_plan_sold_in_numbers_is_for_each(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    rate(291_000)
    give(pair[0], official_price_usd=20, max_quantity=3)
    assert "سود شما از هر عدد حدود ۴,۳۷۰,۰۰۰ تومان" in compared(client, pair[0])


def test_it_is_no_discount_and_no_old_price(client: Client, pair: tuple[Plan, Plan]) -> None:
    first, _second = pair
    data = r'<script type="application/ld\+json">.*?</script>'
    rate(291_000)
    before = re.findall(data, page_of(client, first), re.S)
    give(first, official_price_usd=20)
    body = page_of(client, first)
    assert re.findall(data, body, re.S) == before
    block = re.search(r'<div class="official".*?</dl>', body, re.S)[0]
    assert not re.search(r"<(del|s)\b|price__was|٪|تخفیف", block)


@pytest.mark.parametrize(
    ("toman", "values"),
    [
        (291_000, {"official_price_usd": None}),
        (None, {"official_price_usd": 20}),
        # 20 dollars are 1,440,000 toman, and here it costs 1,450,000.
        (72_000, {"official_price_usd": 20}),
        # The same as here, once rounded.
        (72_300, {"official_price_usd": 20}),
        # 1,446,500 toman: less than here, though it rounds to 1,450,000.
        (72_325, {"official_price_usd": 20, "sale_price": 1_449_000}),
    ],
)
def test_nothing_is_drawn_when_there_is_nothing_to_say(
    client: Client, pair: tuple[Plan, Plan], toman: int | None, values: dict[str, Any]
) -> None:
    rate(toman)
    give(pair[0], **values)
    with_picture(pair[0].product)
    # The closed sheet of the picture waits for a rate or a price that changes the answer.
    body = re.sub(r"<dialog.*?</dialog>", "", page_of(client, pair[0]), flags=re.S)
    assert OFFICIAL not in in_sight(body) and 'class="official"' not in body


def test_a_promotion_counts_as_the_price_the_customer_pays(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    """4,200,000 without its discount, 3,780,000 with it. The maker asks 4,000,000."""
    _first, second = pair
    rate(100_000)
    give(second, official_price_usd=40)
    assert "حدود ۴,۰۰۰,۰۰۰ تومان" in compared(client, second, second)
    # On an open page the block leaves with the discount.
    body = page_of(client, second, second)
    assert re.search(r'class="official" data-promotion data-left="\d+"', body)
    assert body.count('class="official"') == 1
    give(second, promo_ends_at=timezone.now() - timedelta(minutes=1))
    assert compared(client, second, second) == ""


def test_the_price_after_a_discount_waits_on_the_page(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    _first, second = pair
    rate(100_000)
    give(second, official_price_usd=60)
    body = page_of(client, second, second)
    blocks = re.findall(r'<div class="official"[^>]*>.*?</dl>', body, re.S)
    # 6,000,000 less 3,780,000 today, and less 4,200,000 once the discount is over.
    assert ["حدود ۲,۲۲۰,۰۰۰" in blocks[0], "حدود ۱,۸۰۰,۰۰۰" in blocks[1]] == [True, True]
    assert [bool(re.match(r"[^>]* hidden>", block)) for block in blocks] == [False, True]


def test_an_open_page_gets_a_new_rate_and_a_new_price(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    first, _second = pair
    rate(291_000)
    give(first, official_price_usd=20)

    def told() -> dict[str, Any]:
        answer = client.get(reverse("cart-availability"), {"plan": first.pk})
        return dict(answer.json()["options"][str(first.pk)])

    page = page_of(client, first)
    before = told()
    assert f'data-official-key="{before["official_key"]}"' in page
    assert "۵,۸۲۰,۰۰۰" in before["official_html"]
    rate(300_000)
    after = told()
    assert after["official_key"] != before["official_key"]
    assert "۶,۰۰۰,۰۰۰" in after["official_html"] and "۴,۵۵۰,۰۰۰" in after["official_html"]
    rate(None)
    assert 'class="official"' not in told()["official_html"]
    rate(300_000)
    give(first, sale_price=7_000_000)
    assert 'class="official"' not in told()["official_html"]


def test_a_plan_nobody_can_buy_is_compared_with_nothing(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    rate(291_000)
    for plan in pair:
        give(plan, official_price_usd=100, stock_quantity=0)
    assert compared(client, pair[0]) == ""


def test_the_rate_is_read_only_for_a_plan_that_has_an_official_price(
    client: Client, pair: tuple[Plan, Plan], django_assert_num_queries: Any
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def asked() -> int:
        with CaptureQueriesContext(connection) as seen:
            page_of(client, pair[0])
        return sum("suppliersettings" in query["sql"] for query in seen)

    rate(291_000)
    asked()
    assert asked() == 0
    for plan in pair:
        give(plan, official_price_usd=20)
    assert asked() == 1


# Its picture


def test_the_picture_opens_from_the_comparison(client: Client, pair: tuple[Plan, Plan]) -> None:
    first, _second = pair
    rate(291_000)
    give(first, official_price_usd=20)
    assert OPEN not in page_of(client, first)
    product = with_picture(first.product)
    body = page_of(client, first)
    # Without a script the link opens the file itself.
    link = re.search(r"<a [^>]*data-official-picture[^>]*>.*?</a>", body, re.S)[0]
    assert f'href="{product.official_price_image.url}"' in link and OPEN in link
    # Nothing of it is loaded before it is asked for.
    sheet = body[body.index('id="official-picture"') :].split("</dialog>")[0]
    assert 'alt="عکس قیمت Claude Pro در سایت رسمی"' in sheet and 'loading="lazy"' in sheet


def test_without_a_price_there_is_no_trace_of_it_with_a_picture_or_without(
    client: Client, pair: tuple[Plan, Plan]
) -> None:
    assert "official" not in page_of(client, pair[0])
    with_picture(pair[0].product)
    assert "official" not in page_of(client, pair[0])


def test_the_panel_says_when_it_is_shown_and_stores_the_picture_redrawn(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    live = catalogue["live"]
    form = client.get(change_url(live)).content.decode()
    assert "مشتری آن را کنار «قیمت رسمی» پلن می‌بیند، پس آن قیمت را هم بنویسید." in form
    assert "نرخ تتر ثبت شده باشد و این قیمت به تومان از قیمت ما بیشتر باشد" in form
    data = form_of(client, change_url(live))
    upload = SimpleUploadedFile("price.png", picture((3200, 2000)), content_type="image/png")
    assert client.post(change_url(live), data | {"official_price_image": upload}).status_code == 302
    live.refresh_from_db()
    kept = Image.open(live.official_price_image.path)
    assert (kept.format, kept.size) == ("WEBP", (1600, 1000))
    data = form_of(client, change_url(live)) | {"official_price_image-clear": ["on"]}
    assert client.post(change_url(live), data).status_code == 302
    live.refresh_from_db()
    assert not live.official_price_image


def test_a_file_that_is_no_picture_is_refused(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    live = catalogue["live"]
    data = form_of(client, change_url(live))
    svg = SimpleUploadedFile("price.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    answer = client.post(change_url(live), data | {"official_price_image": svg})
    assert answer.status_code == 200
    live.refresh_from_db()
    assert not live.official_price_image


def test_the_live_preview_shows_a_price_and_a_picture_not_saved_yet(
    client: Client, operator: User, catalogue: dict[str, Product]
) -> None:
    rate(291_000)
    live = catalogue["live"]
    data = form_of(client, change_url(live))
    prefix = plan_prefix(data, live.plans.get())
    data |= {
        f"{prefix}-official_price_usd": ["2000"],
        "important_note": ["فقط روی یک دستگاه"],
        "official_price_image": SimpleUploadedFile("p.png", picture(), content_type="image/png"),
    }
    body = client.post(
        reverse("admin:catalog_product_preview", args=[live.pk]), data
    ).content.decode()
    assert "۲,۰۰۰ دلار" in body and 'href="data:image/png;base64,' in body
    assert "فقط روی یک دستگاه" in body
    assert 'data-preview-target="official-price"' in body
    assert 'data-preview-target="important-note"' in body
    assert Plan.objects.get(product=live).official_price_usd is None


# Who may change it, and what is a price


def test_only_whoever_may_change_the_sale_price_may_change_it(
    client: Client, helper: User, catalogue: dict[str, Product]
) -> None:
    plan = catalogue["live"].plans.get()
    url = reverse("admin:catalog_plan_change", args=[plan.pk])
    data = form_of(client, url, "plan_form") | {"official_price_usd": ["19.99"], "_save": ["1"]}
    assert client.post(url, data).status_code == 302
    plan.refresh_from_db()
    assert str(plan.official_price_usd) == "19.99"
    helper.user_permissions.set(
        Permission.objects.filter(codename__in=["view_product", "change_product", "view_plan"])
    )
    body = client.get(url).content.decode()
    # Read whole: the panel's prices are whole tomans, and this one is not.
    assert 'name="official_price_usd"' not in body and "۱۹٫۹۹" in body
    assert client.post(url, data | {"official_price_usd": ["5"]}).status_code == 403
    page = change_url(catalogue["live"])
    posted = form_of(client, page) | {"plans-0-official_price_usd": ["5"], "_save": ["1"]}
    client.post(page, posted)
    plan.refresh_from_db()
    assert str(plan.official_price_usd) == "19.99"


@pytest.mark.parametrize("wrong", ["0", "-1", "19.999", "100000"])
def test_an_official_price_is_positive_with_two_places(
    client: Client, operator: User, catalogue: dict[str, Product], wrong: str
) -> None:
    plan = catalogue["live"].plans.get()
    url = reverse("admin:catalog_plan_change", args=[plan.pk])
    data = form_of(client, url, "plan_form") | {"official_price_usd": [wrong], "_save": ["1"]}
    answer = client.post(url, data)
    assert answer.status_code == 200
    body = answer.content.decode()
    assert re.search(r'id="id_official_price_usd_error"|errors field-official_price_usd', body) or (
        "field-official_price_usd" in body and "errorlist" in body
    )
    assert "بدون اعشار" not in body
    with pytest.raises((IntegrityError, ValidationError)), transaction.atomic():
        give(plan, official_price_usd=0)


# A save from outside (ADR-0041)


def test_a_save_from_outside_carries_the_price_and_the_picture_and_wipes_neither(
    pair: tuple[Plan, Plan],
) -> None:
    first, _second = pair
    Product.objects.filter(pk=first.product_id).update(status="draft")

    def told() -> dict[str, Any]:
        found = transfer.product_content(Product.objects.get(pk=first.product_id))
        return dict(json.loads(json.dumps(found)))

    before = told()
    # A page read before there were official prices is still the same page.
    old = {n: v for n, v in before.items() if n != "official_price_image"}
    old["plans"] = [
        {n: v for n, v in plan.items() if n != "official_price_usd"} for plan in old["plans"]
    ]
    assert transfer._mark(old) == before["base"]
    ref = transfer.save_file("claude-pro", "official_price", picture((3200, 2000)))
    sent = before | {"official_price_image": ref}
    sent["plans"][0] |= {"official_price_usd": "19.99"}
    saved = transfer.save_product(sent)
    assert Image.open(saved.official_price_image.path).size == (1600, 1000)
    assert str(saved.plans.all()[0].official_price_usd) == "19.99"
    # Named by nobody, both stay.
    after = told()
    assert after["official_price_image"] == ref
    del after["official_price_image"], after["plans"][0]["official_price_usd"]
    saved = transfer.save_product(after | {"name": "Claude Max"})
    assert saved.name == "Claude Max" and saved.official_price_image
    assert str(saved.plans.all()[0].official_price_usd) == "19.99"
    # However a file writes the price, it is saved, and sent again after a lost answer it is done.
    for written, kept in ((19.99, "19.99"), ("19.9", "19.90"), (20.5, "20.50"), ("20.00", "20.00")):
        sent = told()
        sent["plans"][0]["official_price_usd"] = written
        for _time in range(2):
            saved = transfer.save_product(json.loads(json.dumps(sent)))
            assert str(saved.plans.all()[0].official_price_usd) == kept
    for wrong in (19.999, "19,99", "19 99"):
        sent = told()
        sent["plans"][0]["official_price_usd"] = wrong
        with pytest.raises(transfer.Refused, match="official_price_usd"):
            transfer.save_product(sent)
    # A film or another product's logo is no such picture.
    logo = transfer.save_file("claude-pro", "product", picture())
    with pytest.raises(transfer.Refused):
        transfer.save_product(told() | {"official_price_image": logo})


# In the browser


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("touch", [False, True])
def test_the_picture_opens_large_on_a_phone_and_closes_again(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan], touch: bool
) -> None:
    first, _second = pair
    rate(291_000)
    give(first, official_price_usd=20)
    with_picture(first.product)
    with browser.new_context(
        viewport={"width": 390, "height": 844}, has_touch=touch, is_mobile=touch
    ) as context:
        page = context.new_page()
        page.goto(live_server.url + first.product.get_absolute_url())
        link, sheet = page.locator("[data-official-picture]:visible"), page.locator(
            "#official-picture"
        )
        expect(link).to_have_count(1)
        expect(sheet).to_be_hidden()
        button = page.locator(".buybox__cta")
        place = "element => Math.round(element.getBoundingClientRect().top + scrollY)"
        at = button.evaluate(place)
        if touch:
            # The header folds just after a scroll and moves the page under the finger.
            link.scroll_into_view_if_needed()
            expect(page.locator(".v-header")).to_have_class(re.compile("v-header--compact"))
        for close in ("button", "outside") if touch else ("button", "escape"):
            if touch:
                link.tap()
            else:
                link.focus()
                page.keyboard.press("Enter")
            expect(sheet).to_be_visible()
            shown = sheet.locator("img")
            expect(shown).to_be_visible()
            shown.evaluate("image => image.decode()")
            assert shown.bounding_box()["width"] >= 340
            if close == "escape":
                page.keyboard.press("Escape")
            elif close == "outside":
                page.touchscreen.tap(195, 20)
            elif touch:
                sheet.locator("button").tap()
            else:
                page.keyboard.press("Enter")
            expect(sheet).to_be_hidden()
            assert page.url.endswith(first.product.get_absolute_url())
            if not touch:
                expect(link).to_be_focused()
        assert button.evaluate(place) == at


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_an_open_page_follows_the_rate(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan]
) -> None:
    first, _second = pair
    rate(291_000)
    give(first, official_price_usd=20)
    with browser.new_page(viewport={"width": 390, "height": 844}) as page:
        page.clock.install()
        page.goto(live_server.url + first.product.get_absolute_url())
        block = page.locator(".official:visible")
        expect(block).to_contain_text("۵,۸۲۰,۰۰۰")
        rate(300_000)
        page.clock.run_for(16_000)
        expect(block).to_contain_text("۶,۰۰۰,۰۰۰")
        rate(None)
        page.clock.run_for(16_000)
        expect(block).to_have_count(0)
        # Taken off sale, there is no price of ours to compare. Back on sale, there is.
        rate(291_000)
        page.clock.run_for(16_000)
        expect(block).to_contain_text("۵,۸۲۰,۰۰۰")
        for status, shown in (("unavailable", 0), ("active", 1)):
            Product.objects.filter(pk=first.product_id).update(status=status)
            page.clock.run_for(16_000)
            expect(block).to_have_count(shown)


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_a_buy_box_taller_than_the_window_still_shows_its_button(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan]
) -> None:
    first, second = pair
    rate(291_000)
    for plan in pair:
        give(plan, official_price_usd=60)
    product = with_picture(first.product)
    Product.objects.filter(pk=product.pk).update(
        important_note="این اشتراک فقط Claude را باز می‌کند. " * 6
    )
    ProductSection.objects.create(product=product, kind="benefits", body="متن\n\n" * 120)
    with browser.new_page(viewport={"width": 1366, "height": 640}) as page:
        page.goto(live_server.url + product.get_absolute_url())
        box, button = page.locator(".pdp__buy"), page.locator(".buybox__cta")
        assert box.bounding_box()["height"] > 640
        page.evaluate("scrollTo({top: 900, behavior: 'instant'})")
        expect(button).to_be_in_viewport(ratio=1)
        # One that fits stays under the header.
        page.set_viewport_size({"width": 1366, "height": 1300})
        expect(box).to_be_in_viewport(ratio=1)
        assert box.bounding_box()["y"] >= page.locator(".v-header").bounding_box()["height"]


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_a_buy_box_whose_button_fits_stays_below_the_header(
    browser: Any, live_server: Any, pair: tuple[Plan, Plan]
) -> None:
    """Only the link under the box is past the window's end: its top is not hidden for that."""
    product = pair[0].product
    ProductSection.objects.create(product=product, kind="benefits", body="متن\n\n" * 120)
    with browser.new_page(viewport={"width": 1366, "height": 700}) as page:
        page.goto(live_server.url + product.get_absolute_url())
        box = page.locator(".pdp__buy")
        page.evaluate("scrollTo({top: 900, behavior: 'instant'})")
        expect(page.locator(".buybox__cta")).to_be_in_viewport(ratio=1)
        found = box.bounding_box()
        header = page.locator(".v-header").evaluate("e => e.getBoundingClientRect().bottom")
        assert found["y"] + found["height"] > 700 - 24, "positive control: it does not fit whole"
        assert found["y"] >= header, (found, header)
