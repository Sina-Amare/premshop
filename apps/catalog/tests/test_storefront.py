"""The storefront shell: the shelf, the shelves row, the promise, the marks.

These pin the parts of the 2026-10-14 redesign that would fail silently. A
brand mark that quietly reverts to a grey glyph, a promise stated twice with
two different numbers, a Latin product name that loses its bidi isolation —
none of them raise, and all three are the kind of small wrongness this shop
cannot afford on the pages where someone decides whether to pay a stranger.
"""

from __future__ import annotations

import re
from base64 import b64decode, b64encode
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.catalog.management.commands.seed_catalog import MARKS, PRODUCTS, _normalise_mark
from apps.catalog.models import Category, Plan, Product
from apps.core import support

pytestmark = pytest.mark.django_db


@pytest.fixture
def shop():
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    product = Product.objects.create(
        category=category,
        name="ChatGPT Plus",
        slug="chatgpt-plus",
        short_description="اشتراک چت‌جی‌پی‌تی پلاس",
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT,
        warranty=Product.Warranty.FULL_PERIOD,
        delivery_hours=12,
        status=Product.Status.ACTIVE,
    )
    Plan.objects.create(
        product=product,
        title="۱ ماهه",
        duration_days=30,
        cost_price=Decimal(850000),
        sale_price=Decimal(1390000),
    )
    return product


def test_every_card_names_the_shop_and_a_small_tile_does_not(client, shop):
    # The owner's choice, listed in docs/design-language.md: removing it fails here.
    for url in (
        reverse("home"),
        reverse("category", args=[shop.category.slug]),
        reverse("search") + "?q=" + shop.name,
    ):
        page = client.get(url).content.decode()
        assert '<span class="pcard__shop" aria-hidden="true">PremShop</span>' in page, url

    client.post(reverse("cart-add"), {"plan": shop.plans.get().pk})
    assert "pcard__shop" not in client.get(reverse("cart")).content.decode()


# --- The shelf ---------------------------------------------------------------


ORBIT_NODE = re.compile(r'<li class="po-node[ "].*?</li>', re.DOTALL)


def test_the_hero_shows_the_shelfs_first_twelve_services_each_a_link(client, shop):
    """Twelve logos fill the two rings; every other service is in its department below."""
    for i in range(13):
        Product.objects.create(
            category=shop.category, name=f"Service {i}", slug=f"service-{i}", status="active"
        )
    nodes = ORBIT_NODE.findall(client.get(reverse("home")).content.decode())

    assert len(nodes) == 12
    assert f'<a class="po-tile" data-showcase-trigger href="{shop.get_absolute_url()}"' in nodes[0]


def test_each_logo_names_its_service_price_and_delivery(client, shop):
    """A link whose only content is an image has no name without one; the logo's
    name also says what the centre card shows, for a reader who never sees it."""
    node = ORBIT_NODE.search(client.get(reverse("home")).content.decode()).group(0)
    link = node[: node.index("</a>")]

    assert f"<bdi>{shop.name}</bdi>" in link, "the visible label must name the link"
    assert "۱,۳۹۰,۰۰۰" in link and "تومان" in link and "تحویل تا ۱۲ ساعت" in link


def test_the_showcase_starts_closed_and_keeps_every_service_in_its_templates(client, shop):
    body = client.get(reverse("home")).content.decode()
    assert '<li class="po-card" id="hero-showcase-card" data-showcase-card hidden></li>' in body
    node = ORBIT_NODE.search(body).group(0)
    template = re.search(r'<template data-from="0">(.*?)</template>', node, re.DOTALL).group(1)

    assert shop.category.name in template and f"<bdi>{shop.name}</bdi>" in template
    assert "۱,۳۹۰,۰۰۰" in template and "تحویل تا ۱۲ ساعت" in template
    assert f'href="{shop.get_absolute_url()}"' in template and "دیدن محصول" in template
    assert template.index("دیدن محصول") < template.index('aria-label="بستن"')


def test_a_logo_carries_the_price_its_discount_ends_into(client, shop):
    """Like a card, the orbit holds the price after each discount with the seconds
    until it starts, so the centre never shows a price that has run out."""
    plan = shop.plans.get()
    plan.promo_price = Decimal(1190000)
    plan.promo_ends_at = timezone.now() + timedelta(hours=1)
    plan.save()
    node = ORBIT_NODE.search(client.get(reverse("home")).content.decode()).group(0)
    steps = re.findall(r'<template data-from="([\d.]+)">(.*?)</template>', node, re.DOTALL)

    assert float(steps[0][0]) == 0
    assert 3590 <= float(steps[1][0]) <= 3600
    assert "۱,۱۹۰,۰۰۰" in steps[0][1] and "۱,۳۹۰,۰۰۰" in steps[1][1]


def test_showcase_price_offsets_count_from_request_start_and_keep_fractional_seconds(
    client, shop, monkeypatch
):
    from django.shortcuts import render as django_render

    import apps.catalog.views as catalog_views

    t0 = timezone.now()
    plan = shop.plans.get()
    plan.promo_price = Decimal(1190000)
    plan.promo_ends_at = t0 + timedelta(seconds=5.6)
    plan.save()

    clock = {"now": t0}
    monkeypatch.setattr("django.utils.timezone.now", lambda: clock["now"])

    def slow_render(request, template_name, context=None, *args, **kwargs):
        clock["now"] = t0 + timedelta(seconds=3)
        return django_render(request, template_name, context, *args, **kwargs)

    monkeypatch.setattr(catalog_views, "render", slow_render)
    node = ORBIT_NODE.search(client.get(reverse("home")).content.decode()).group(0)
    steps = re.findall(r'<template data-from="([\d.]+)">(.*?)</template>', node, re.DOTALL)

    assert [start for start, _ in steps] == ["0", "5.6"]
    assert "۱,۱۹۰,۰۰۰" in steps[0][1] and "۱,۳۹۰,۰۰۰" in steps[1][1]


def test_a_draft_product_is_not_in_the_hero(client, shop):
    Product.objects.create(
        category=shop.category,
        name="Secret",
        slug="secret",
        delivery_type=Product.DeliveryType.CODE_LICENSE,
        delivery_hours=24,
        status=Product.Status.DRAFT,
    )

    body = client.get(reverse("home")).content.decode()

    assert "Secret" not in body
    assert len(ORBIT_NODE.findall(body)) == 1


def test_the_shelves_row_lists_only_departments_that_have_something_in_them(client, shop):
    """An empty department in the header is a dead end dressed as a section."""
    Category.objects.create(name="خالی", slug="empty")

    body = client.get(reverse("home")).content.decode()

    assert "هوش مصنوعی" in body
    assert "خالی" not in body


# --- One promise, one number -------------------------------------------------


def test_the_answering_hours_are_stated_once_and_agree_everywhere(client, shop):
    """The header strip, the footer and the product FAQ all claim the shop's
    answering hours. Three literals would eventually be three different
    numbers, and on a shop with no نماد اعتماد that is a trust defect, not a
    typo — so all three read the same context value."""
    hours = support.details()["hours_range"]
    for url in [reverse("home"), reverse("product", args=[shop.slug]), reverse("faq")]:
        body = client.get(url).content.decode()
        assert hours in body, url
        # Any other opening-hours range means a second literal crept back.
        # A range followed by «ساعت» is a delivery window («۱ تا ۷۲ ساعت»),
        # which is a different fact and is allowed to differ.
        ranges = set(re.findall(r"[۰-۹]+ تا [۰-۹]+(?![۰-۹])(?! ساعت)", body))
        assert ranges <= {hours}, (url, ranges)


def test_the_footer_links_somewhere_that_exists(client, shop):
    """Every footer link used to point at `/`. A buyer who clicks «شرایط
    بازگشت وجه» and lands back on the home page has been told something."""
    body = client.get(reverse("home")).content.decode()
    footer = body[body.index('aria-label="راهنمای فروشگاه"') :]
    hrefs = re.findall(r'href="([^"]+)"', footer[: footer.index("</nav>")])

    assert hrefs
    for href in hrefs:
        if href.startswith("/"):
            assert client.get(href).status_code == 200, href


def test_the_faq_answers_the_questions_a_buyer_asks_before_paying(client, shop):
    body = client.get(reverse("faq")).content.decode()

    assert "<details" in body, "it must open without JavaScript"
    # The questions buyers in this market actually ask, from the FAQ pages of
    # shops already selling these products. «باید حساب بسازم؟» and «پرداخت
    # چطور انجام می‌شود؟» were here and are not questions anyone has. This
    # list held «درگاه بانکی», «گارانتی» and «برمی‌گرده» too, which kept a
    # gateway and a refund nobody had built on the page; test_promises.py
    # now holds the opposite.
    for topic in ["رمز اکانت", "اشتراکی", "تحویل", "تمدید"]:
        assert topic in body, topic
    for obvious in ["باید حساب بسازم", "بله، چون"]:
        assert obvious not in body, obvious


# --- Bidi --------------------------------------------------------------------

BIDI_PAGES = ["home", "search", "faq"]


# Each assertion names the element, not just the page. An earlier version of
# this test looked for the isolated name anywhere in the body, and passed with
# the card's isolation deleted — the shelf's copy of the same name satisfied
# it. A guard that another element can satisfy is not guarding anything.
ISOLATED = [
    ("home", 'class="pcard__name"><bdi>{name}</bdi>'),
    ("product", 'class="pdp__title"><bdi>{name}</bdi>'),
]


@pytest.mark.parametrize(("page", "shape"), ISOLATED)
def test_every_latin_product_name_is_isolated(client, shop, page, shape):
    """Unisolated, «اشتراک Netflix.» puts the full stop on the wrong side and
    «(Spotify)» renders «)Spotify(». Every product name in this shop is a
    Latin run inside a Persian sentence, so the isolation is not optional."""
    url = reverse(page, args=[shop.slug] if page == "product" else [])

    body = client.get(url).content.decode()

    assert shape.format(name=shop.name) in body


def test_a_mixed_name_is_isolated_too(client, shop):
    """bdi infers direction per run, so wrapping is unconditional — a template
    that only isolates names it thinks are Latin is a template that will meet
    a mixed name and get it wrong."""
    shop.name = "اشتراک Netflix"
    shop.save()

    body = client.get(reverse("home")).content.decode()

    assert 'class="pcard__name"><bdi>اشتراک Netflix</bdi>' in body


# --- Empty states and the length of an answer --------------------------------


def test_a_search_miss_shows_the_shelf_instead_of_advice(client, shop):
    """Every credible Iranian site answers an empty search with one concrete
    next thing. At ten products that is the catalogue: someone who typed
    «چت جپت» sees ChatGPT without touching the keyboard again."""
    body = client.get(reverse("search"), {"q": "zzzqqq"}).content.decode()

    assert shop.name in body, "the shelf is not on the page"
    assert 'class="pcard"' in body


@pytest.mark.parametrize("scolding", ["املا", "اشتباه تایپ", "دوباره بنویس"])
def test_no_page_tells_the_visitor_they_typed_it_wrong(client, shop, scolding):
    """«املا» is what a teacher marks on a child's dictation — it accuses, and
    it is advice rather than an answer. Divar's «نگارش کلمه‌ها» survives only
    because it sits under a heading that claims the *exact* match is missing,
    with an action above it. Ours had neither."""
    for url in [reverse("search") + "?q=zzzqqq", reverse("home"), "/no-such-page/"]:
        assert scolding not in client.get(url).content.decode(), url


def test_the_shop_takes_the_blame_for_a_miss(client, shop):
    """digikala «پیدا نکردیم», basalam «چیزی پیدا نکردیم», modiseh «پیدا
    نکردیم» — first person plural, every time. «پیدا نشد» is the passive that
    puts it on the visitor."""
    body = client.get(reverse("search"), {"q": "zzzqqq"}).content.decode()

    assert "پیدا نشد" not in body


def test_every_faq_answer_is_short(client, shop):
    """Measured, not felt: across 126 answers on real Iranian shop FAQ pages,
    61% are one sentence and 87% are two or fewer, median 25 words. A third
    sentence puts this shop in the worst-written 12% of its market."""
    body = client.get(reverse("faq")).content.decode()
    answers = re.findall(r'<div class="qa__a"><p class="prose">(.*?)</p>', body, re.S)

    assert len(answers) >= 5, "the FAQ lost its answers"
    for answer in answers:
        plain = re.sub(r"<[^>]+>", "", answer).strip()
        words = len(plain.split())
        sentences = len([part for part in re.split(r"[.؟!]", plain) if part.strip()])
        assert words <= 30, f"{words} words: {plain[:60]}"
        assert sentences <= 2, f"{sentences} sentences: {plain[:60]}"


def test_the_faq_says_a_refund_after_delivery_pays_for_the_unused_days(client, shop):
    body = client.get(reverse("faq")).content.decode()
    assert "اگر اشتراکم وسط دوره قطع بشه، چی می‌شه؟" in body
    assert "مبلغ روزهای استفاده‌نشده رو برمی‌گردونیم." in body


def test_the_home_page_and_the_faq_share_one_card_and_one_answer_per_question(client, shop):
    def cards(path: str) -> dict[str, str]:
        body = client.get(path).content.decode()
        card = (
            r'<summary class="qa__q">(.*?)</summary><div class="qa__a"><p class="prose">(.*?)</p>'
        )
        return dict(re.findall(card, body, re.S))

    home, faq = cards(reverse("home")), cards(reverse("faq"))

    assert len(home) == 3 and len(faq) >= 5
    shared = home.keys() & faq.keys()
    assert len(shared) == 2, "the activation and delivery questions sit on both pages"
    assert {q: home[q] for q in shared} == {q: faq[q] for q in shared}


# --- The brand marks ---------------------------------------------------------


def test_every_seeded_product_has_a_mark_source():
    """The seeder used to build one CDN URL from a slug, and three brands were
    404 there — which is why ChatGPT, Adobe and Midjourney rendered as a
    letter. One source per brand means this mapping must stay complete."""
    assert {p["slug"] for p in PRODUCTS} == set(MARKS)


def test_the_marks_are_normalised_so_a_shelf_of_them_looks_even():
    """Padding is applied by widening the viewBox around its own centre: the
    artwork shrinks inside an unchanged box and no path is touched."""
    svg = b'<?xml version="1.0"?><svg viewBox="0 0 256 200" fill="#FA0F00"><path d="M0 0"/></svg>'

    padded = _normalise_mark(svg, 0.25)

    assert b'viewBox="-64 -92 384 384"' in padded
    assert b'width="384"' in padded and b'height="384"' in padded
    assert b'fill="#FA0F00"' in padded, "colour must survive — it is the point"
    assert b'<path d="M0 0"/>' in padded
    square = _normalise_mark(svg, 0)
    assert b'viewBox="0 -28 256 256"' in square
    assert b'width="256"' in square and b'height="256"' in square


def test_an_em_sized_mark_gets_numeric_dimensions():
    svg = b'<svg width="1em" height="1em" viewBox="0 0 24 24"><path/></svg>'
    mark = _normalise_mark(svg, 0)
    assert b'width="24"' in mark and b'height="24"' in mark
    assert b"1em" not in mark


def test_a_mark_without_a_viewbox_is_passed_through_rather_than_mangled():
    svg = b'<svg><path d="M0 0"/></svg>'

    assert _normalise_mark(svg, 0.2) == svg


def _has_colour(body):
    embedded = re.search(rb'data:image/png;base64,([^"\s]+)', body)
    if embedded:
        with Image.open(BytesIO(b64decode(embedded[1]))) as image:
            return any(
                r != g or g != b for r, g, b, a in image.convert("RGBA").get_flattened_data() if a
            )
    return bool(re.search(rb"#(?!000000\b|000\b)[0-9A-Fa-f]{3,6}", body))


def test_the_retained_marks_all_normalise_to_numeric_square_boxes():
    for slug, (source, pad) in MARKS.items():
        body = _normalise_mark(source.read_bytes(), pad)
        box = re.search(rb'viewBox="([^"]+)"', body)[1].split()
        assert box[2] == box[3], slug
        assert b'width="' + box[2] + b'"' in body, slug
        assert b'height="' + box[3] + b'"' in body, slug
        assert b"1em" not in body, slug
    source, pad = MARKS["netflix"]
    assert _has_colour(_normalise_mark(source.read_bytes(), pad))


@pytest.mark.parametrize(
    "pixel,expected", [((229, 9, 20, 255), True), ((0, 0, 0, 255), False), ((229, 9, 20, 0), False)]
)
def test_the_colour_check_reads_embedded_pixels(pixel, expected):
    output = BytesIO()
    Image.new("RGBA", (1, 1), pixel).save(output, format="PNG")
    body = b'<image href="data:image/png;base64,' + b64encode(output.getvalue()) + b'"/>'
    assert _has_colour(body) is expected


@pytest.mark.skipif(
    not (Path(settings.MEDIA_ROOT) / "products").exists(), reason="catalog not seeded"
)
def test_the_downloaded_marks_are_svgs_in_their_own_colours():
    """A positive control over the files the seeder actually wrote. The old
    seeder cached a failed fetch forever, so an HTML error page could sit in
    MEDIA_ROOT named `.svg` and nothing would ever notice."""
    files = list((Path(settings.MEDIA_ROOT) / "products").glob("*.svg"))
    assert files, "seed the catalog first"

    monochrome = {
        "amazon-gift-card",
        "apple-gift-card",
        "chatgpt-plus",
        "cursor-pro",
        "github-copilot",
        "github-pro",
        "runway",
    }
    for path in files:
        body = path.read_bytes()
        assert b"<svg" in body[:400], path.name
        assert b"viewBox" in body, path.name
        assert b"<html" not in body[:400].lower(), f"{path.name} is an error page"
        if path.stem not in monochrome:
            assert _has_colour(body), path.name


# --- Performance budget ------------------------------------------------------


def test_the_web_fonts_stay_inside_their_budget():
    """Fonts were 81% of the home page's bytes before they were subset. This
    is a budget, not a measurement: a full unsubset face dropped back into
    static/fonts/ would otherwise cost 180 KB and nobody would see it until a
    customer on a slow link did."""
    total = sum(f.stat().st_size for f in (settings.BASE_DIR / "static" / "fonts").glob("*.woff2"))

    assert total < 160_000, f"{total} bytes of web fonts; subset them (scripts/subset_fonts.py)"


def test_every_preloaded_face_is_one_the_shell_actually_paints(client, shop):
    """The page preloaded Estedad-ExtraBold — which only the price numeral
    uses — while every heading waited on Estedad-SemiBold, discovered a round
    trip later. Preloading a face nobody needs is worse than not preloading."""
    body = client.get(reverse("home")).content.decode()
    preloaded = set(re.findall(r'rel="preload" href="[^"]*fonts/([^"?]+?)\.woff2', body))
    css = (settings.BASE_DIR / "static" / "css" / "input.css").read_text(encoding="utf-8")

    assert preloaded, "the shell preloads no fonts at all"
    for face in preloaded:
        assert f"{face}.woff2" in css, f"{face} is preloaded but no @font-face uses it"
