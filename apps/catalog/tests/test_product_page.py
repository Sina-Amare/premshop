"""The product page built from the content model: facts, sections, questions, dates."""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.catalog.models import Category, Plan, Product, ProductQuestion, ProductSection
from apps.catalog.templatetags.product_sections import SCENES, features_of

pytestmark = pytest.mark.django_db

Kind = ProductSection.Kind


@pytest.fixture
def product():
    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    obj = Product.objects.create(
        category=category,
        name="ChatGPT Plus",
        slug="chatgpt-plus",
        short_description="اگر با ChatGPT رایگان به سقف می‌رسید، Plus این سقف را بالا می‌برد.",
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT,
        warranty=Product.Warranty.FULL_PERIOD,
        delivery_hours=12,
        usage_notes="- از ایران در دسترس نیست.\n- روی ایمیل خودتان فعال می‌شود.",
        status=Product.Status.ACTIVE,
    )
    Plan.objects.create(product=obj, title="۱ ماهه", cost_price=1, sale_price=Decimal(1390000))
    return obj


def page(client, product) -> str:
    return client.get(reverse("product", args=[product.slug])).content.decode()


def section(product, kind, body="", **fields) -> ProductSection:
    return ProductSection.objects.create(product=product, kind=kind, body=body, **fields)


def headings(body: str) -> list[str]:
    return [re.sub(r"<[^>]+>", "", h) for h in re.findall(r"<h2[^>]*>(.*?)</h2>", body)]


# --- Sections ---------------------------------------------------------------


def test_sections_follow_the_operators_order_under_their_own_titles(client, product):
    section(product, Kind.AFTER_PAYMENT, "۱. پرداخت\n۲. فعال‌سازی", sort_order=3)
    section(product, Kind.BENEFITS, "- متن بلند", sort_order=1)
    section(product, Kind.INCLUDES, "- آپلود فایل", sort_order=2, title="امکانات Plus")

    titles = headings(page(client, product))

    assert titles.index("مزیت‌ها و کاربردها") < titles.index("امکانات Plus")
    assert titles.index("امکانات Plus") < titles.index("بعد از پرداخت")
    assert titles.index("بعد از پرداخت") < titles.index("پیش از خرید")


def test_a_section_is_restricted_markdown_with_h3_free(client, product):
    section(
        product,
        Kind.COMPARISON,
        "### زیرتیتر\n\n| | Go | Plus |\n|---|---|---|\n| تبلیغ | دارد | ندارد |\n\n<script>alert(1)</script>",
    )

    body = page(client, product)

    assert "<h3>زیرتیتر</h3>" in body
    assert "<th><bdi>Plus</bdi></th>" in body
    assert "<script>alert" not in body and "&lt;<bdi>script</bdi>&gt;" in body


def test_free_text_has_no_heading_unless_the_operator_writes_one(client, product):
    section(product, Kind.FREE, "## از خود متن\n\nپاراگراف")

    body = page(client, product)

    assert "متن آزاد" not in body
    # Untitled, its own heading takes the section's level instead of jumping to h3.
    assert "<h2>از خود متن</h2>" in body


def test_untitled_free_text_never_opens_the_outline_with_a_jump(client, product):
    """«تیتر ###» is what the field's help teaches, and untitled it followed
    the page's h1 as an h3."""
    section(product, Kind.FREE, "### تیتر درون متن\n\nپاراگراف\n\n#### زیرتیتر", sort_order=0)
    section(product, Kind.BENEFITS, "- متن بلند", sort_order=1)

    body = page(client, product)

    levels = [int(level) for level in re.findall(r"<h([1-6])[\s>]", body)]
    outline = levels[levels.index(1) :]
    assert all(b - a <= 1 for a, b in zip(outline, outline[1:], strict=False)), outline
    assert "<h2>تیتر درون متن</h2>" in body and "<h3>زیرتیتر</h3>" in body


def test_the_old_full_description_is_not_printed_beside_its_section(client, product):
    """0020 moved it into a «متن آزاد» section titled «توضیحات»."""
    product.full_description = "متنی که به بخش رفت"
    product.save()

    assert "متنی که به بخش رفت" not in page(client, product)


def test_demo_urls_are_versioned_and_belong_only_to_their_section(
    client, product, settings, tmp_path
):
    import os

    settings.MEDIA_ROOT = tmp_path
    for name in ("demo.mp4", "poster.webp"):
        path = tmp_path / name
        path.write_bytes(b"fixture")
        os.utime(path, (1700000000, 1700000000))
    without_video = section(product, "benefits", title="No film here")
    with_video = section(
        product, "benefits", title="A film", video="demo.mp4", poster="poster.webp"
    )
    section(product, "free", title="Missing film", video="not-there.mp4")

    body = client.get(product.get_absolute_url()).content.decode()
    assert body.count("data-product-demo") == 1
    assert f'id="section-{without_video.pk}"' in body
    assert f'id="section-{with_video.pk}"' in body
    assert 'src="/media/demo.mp4?v=1700000000"' in body
    assert 'poster="/media/poster.webp?v=1700000000"' in body
    (tmp_path / "poster.webp").unlink()
    os.utime(tmp_path / "demo.mp4", (1700000010, 1700000010))
    body = client.get(product.get_absolute_url()).content.decode()
    assert 'src="/media/demo.mp4?v=1700000010"' in body
    assert "poster=" not in body


def test_a_section_image_carries_its_alt_text(client, product, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    shot = section(product, Kind.AFTER_PAYMENT, "۱. تنظیمات", image_alt="صفحه‌ی تنظیمات ChatGPT")
    ProductSection.objects.filter(pk=shot.pk).update(image="sections/settings.png")

    body = page(client, product)

    assert re.search(
        r'<img class="pdp__img" src="/media/sections/settings.png" alt="صفحه‌ی تنظیمات ChatGPT"',
        body,
    )
    # The words under it are the same ones, so a screen reader hears them once.
    assert '<figcaption aria-hidden="true">صفحه‌ی تنظیمات <bdi>ChatGPT</bdi></figcaption>' in body


def test_a_picture_keeps_its_place_and_a_lost_one_does_not_break_the_page(
    client, product, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    row = section(product, Kind.BENEFITS, "### یک\nمتن.\n\n### دو\nمتن.")
    with_pictures(row, 1, 2)
    (tmp_path / "sections").mkdir()
    Image.new("RGB", (1200, 675)).save(tmp_path / "sections/1.png")

    kept, lost = re.findall(r'<img class="pdp__img"[^>]+>', page(client, product))

    assert 'width="1200" height="675"' in kept
    assert "width=" not in lost


def with_pictures(row: ProductSection, *places: int) -> None:
    for place in places:
        name = "image" if place == 1 else f"image_{place}"
        text = {name: f"sections/{place}.png", f"{name}_alt": f"تصویر {place}"}
        ProductSection.objects.filter(pk=row.pk).update(**text)


def outline(body: str) -> list[str]:
    """The film, the headings and the pictures of the first section, as they follow each other."""
    part = body.split('id="section-', 1)[1].split("</section>", 1)[0]
    return re.findall(
        r"data-product-demo|(?<=<h3>)[^<]+|(?<=src=./media/)sections/\d\.png|پایان", part
    )


@pytest.mark.parametrize("kind", [Kind.BENEFITS, Kind.INCLUDES])
def test_the_film_stands_above_the_features_and_each_picture_beside_its_own(
    client, product, settings, tmp_path, kind
):
    settings.MEDIA_ROOT = tmp_path
    (tmp_path / "demo.mp4").write_bytes(b"fixture")
    text = "آغاز.\n\n### یک\nمتن.\n\n### دو\nمتن.\n\n### سه\nمتن."
    row = section(product, kind, text, video="demo.mp4")
    with_pictures(row, 1, 2)

    body = page(client, product)

    assert outline(body) == [
        *("data-product-demo", "یک", "sections/1.png"),
        *("دو", "sections/2.png", "سه"),
    ]
    assert body.count("rich__block--pictured") == 2


def test_features_with_a_picture_stand_above_the_ones_without(client, product):
    row = section(product, Kind.BENEFITS, "### یک\nمتن.\n\n### دو\nمتن.\n\n### سه\nمتن.")
    with_pictures(row, 2)

    assert outline(page(client, product)) == ["دو", "sections/2.png", "یک", "سه"]


def test_a_feature_without_a_picture_is_drawn_by_what_its_heading_says():
    headings = {
        "ساخت ویدیو و تصویر با Grok Imagine": "video",
        "عکس کالا برای پست و استوری": "photo",
        "کدنویسی با چند ایجنت": "code",
        "کدام مدل به کارتان می‌آید": "model",
        "یک عکس دیگر": "spark",  # The drawing of a photo is already there.
        "۴۰۰ گیگابایت فضای ابری": "storage",
        "سهمیه‌ی ۲ برابری": "quota",
        "جواب درست با منبع": "spark",
        "محافظت در برابر هک": "spark",
        "کد گیفت کارت اپل": "spark",
        "ساخت آهنگ با Flow Music": "voice",
    }
    body = "\n\n".join(f"### {heading}\nمتن." for heading in headings)
    features = features_of(ProductSection(kind=Kind.BENEFITS, body=body))["features"]

    assert [feature["scene"] for feature in features] == list(headings.values())
    assert [feature["figure"] for feature in features if feature["figure"]] == [
        "۴۰۰ گیگابایت",
        "۲ برابر",
    ]


@pytest.mark.parametrize(
    ("heading", "text", "of", "blocks"),
    [
        ("۴ برابر سهمیه‌ی Plus و مدل‌های تازه", "متن.", "Plus", 4),
        ("سهمیه‌ی ۲ برابری", "با سهمیه‌ی ۲ برابر نسخه‌ی رایگان کار کنید.", "نسخه‌ی رایگان", 2),
        ("۴ برابر سهمیه‌ی بیشتر", "با سهمیه‌ی ۴ برابری نسبت به Plus کار کنید.", "Plus", 4),
        ("۴ برابر سهمیه", "بیشتر کار کنید.", None, 0),
    ],
)
def test_times_are_drawn_to_scale_and_say_of_what(heading, text, of, blocks):
    section = ProductSection(kind=Kind.BENEFITS, body=f"### {heading}\n{text}")
    times = features_of(section)["features"][0]["times"]

    assert times.get("of") == of
    assert len(times.get("blocks", [])) == blocks


@pytest.mark.parametrize(
    ("heading", "figure"),
    [
        ("۱.۵ برابر نسخه‌ی رایگان", "۱.۵ برابر"),
        ("۱۰٬۰۰۰ اعتبار ماهانه", "۱۰٬۰۰۰ اعتبار"),
        ("۵ تا ۲۰ برابر نسخه‌ی رایگان", ""),
        ("۱۲ برابر Plus", "۱۲ برابر"),
    ],
)
def test_a_printed_figure_is_the_whole_number(heading, figure):
    section = ProductSection(kind=Kind.BENEFITS, body=f"### {heading}\nمتن.")
    feature = features_of(section)["features"][0]

    assert feature["figure"] == figure
    assert not feature.get("times")


def test_every_drawing_a_heading_can_ask_for_is_there():
    drawings = get_template("catalog/sections/_scene.html").template.source
    assert set(re.findall(r'scene == "(\w+)"', drawings)) == set(SCENES)


def test_the_longer_of_two_features_gets_the_wider_tile_and_an_odd_last_one_the_row():
    body = "### یک\nکوتاه.\n\n### دو\nمتنی که بلندتر است.\n\n### سه\nمتن."
    features = features_of(ProductSection(kind=Kind.BENEFITS, body=body))["features"]

    looks = [feature["look"].rpartition("--")[2] for feature in features]
    assert looks == ["drawn", "wide", "row"]


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("متن بی‌تیتر. پایان", ["پایان", "sections/1.png", "sections/2.png", "sections/3.png"]),
        ("### یک\nپایان", ["یک", "پایان", "sections/1.png", "sections/2.png", "sections/3.png"]),
    ],
)
def test_a_picture_without_a_heading_of_its_own_is_still_shown(client, product, text, shown):
    with_pictures(section(product, Kind.BENEFITS, text), 1, 2, 3)

    assert outline(page(client, product)) == shown


def test_the_other_sections_show_all_their_pictures_under_the_text(client, product):
    with_pictures(section(product, Kind.FREE, "### یک\nپایان", title="راهنما"), 1, 2, 3)

    pictures = ["sections/1.png", "sections/2.png", "sections/3.png"]
    assert outline(page(client, product)) == ["یک", "پایان", *pictures]


# --- «پیش از خرید» ------------------------------------------------------------


def before_buying(body: str) -> str:
    return body.split('id="before-buying"', 1)[1].split("</section>", 1)[0]


def test_before_buying_prints_its_facts_with_no_section_at_all(client, product):
    product.refund_note = "پس از فعال‌سازی، مبلغ برنمی‌گردد."
    product.save()

    part = before_buying(page(client, product))

    assert "پیش از خرید" in part
    assert "<dt>گارانتی</dt><dd>تا پایان دوره</dd>" in part
    assert "<dt>بازگشت وجه</dt><dd>پس از فعال‌سازی، مبلغ برنمی‌گردد.</dd>" in part
    assert '<dt>نکات استفاده</dt><dd class="rich"><ul>' in part


def test_before_buying_is_left_out_when_it_would_only_repeat_the_warranty(client, product):
    """The warranty is already beside the title and in the answers. A section
    holding nothing else reads as a placeholder, and nothing may link to it."""
    product.usage_notes = ""
    product.save()

    body = page(client, product)

    assert 'id="before-buying"' not in body
    assert 'id="before-buying-title"' not in body
    assert "#before-buying" not in body
    assert '<dt class="fact__k">گارانتی</dt><dd class="fact__v">تا پایان دوره</dd>' in body


@pytest.mark.parametrize("says", ["refund", "text", "picture"])
def test_before_buying_is_printed_when_it_says_more_than_the_warranty(client, product, says):
    product.usage_notes = ""
    product.refund_note = "پس از فعال‌سازی، مبلغ برنمی‌گردد." if says == "refund" else ""
    product.save()
    if says == "text":
        section(product, Kind.BEFORE_BUYING, "برای کار با API نیست.")
    if says == "picture":
        with_pictures(section(product, Kind.BEFORE_BUYING), 2)

    body = page(client, product)

    assert body.count('id="before-buying"') == 1
    assert '<a href="#before-buying">گارانتی و شرایط خرید</a>' in body


def test_before_buying_puts_the_operators_text_after_the_facts_once(client, product):
    section(
        product,
        Kind.BEFORE_BUYING,
        "**این محصول برای شما نیست اگر** API لازم دارید.",
        sort_order=-5,
    )

    body = page(client, product)
    part = before_buying(body)

    assert part.index("<dt>گارانتی</dt>") < part.index(
        "<strong>این محصول برای شما نیست اگر</strong>"
    )
    assert body.count('id="before-buying"') == 1
    assert headings(body).count("پیش از خرید") == 1
    # Fixed below the other sections whatever its sort order; buyers' reviews follow it.
    assert headings(body.split("</main>", 1)[0])[-3:] == [
        "پیش از خرید",
        "نظر خریداران",
        "سؤال‌های پرتکرار",
    ]


@pytest.mark.parametrize("notes", ["موضوعیت ندارد", "موضوعيت ندارد.", " موضوعیت  ندارد "])
def test_a_product_with_no_usage_notes_prints_none(client, product, notes):
    product.usage_notes = notes
    product.save()

    body = page(client, product)

    assert "نکات استفاده" not in body
    assert "موضوع" not in body


def test_usage_notes_are_printed_once_in_before_buying_as_a_list(client, product):
    """A list of notes fits neither a badge beside the title nor a row in the answers."""
    body = page(client, product)

    assert body.count("از ایران در دسترس نیست.") == 1
    assert "<li>از ایران در دسترس نیست.</li>" in before_buying(body)
    assert "نکات استفاده" not in answers(body)


def test_usage_notes_reach_the_page_only_through_the_markdown_renderer(client, product):
    product.usage_notes = "<script>alert(1)</script> [site](javascript:alert(1))"
    product.save()

    part = before_buying(page(client, product))

    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in re.sub(r"</?bdi>", "", part)
    assert "<script" not in part
    assert 'href="javascript' not in part


# --- The answers index ---------------------------------------------------------


def answers(body: str) -> str:
    return body.split('class="card pdp__facts answers"', 1)[1].split("</dl>", 1)[0]


def test_fact_summary_is_plain_text_and_delivery_answer_remains(client, product):
    steps = section(product, Kind.AFTER_PAYMENT, "۱. فعال‌سازی")
    body = page(client, product)
    summary = answers(body)
    assert "<a " not in summary
    assert '<dt class="fact__k">اکانت</dt>' in summary
    assert "تا ۱۲ ساعت" in summary and "تا پایان دوره" in summary
    assert 'class="v-delivery-details"' not in body
    assert 'id="delivery"' in body and f'id="section-{steps.pk}"' in body
    assert "تمدید" not in summary


def test_a_code_is_not_called_an_account(client, product):
    product.delivery_type = Product.DeliveryType.GIFT_CARD
    product.save()

    index = answers(page(client, product))

    assert '<dt class="fact__k">نوع تحویل</dt><dd class="fact__v">کد گیفت کارت</dd>' in index
    assert "اکانت" not in index


# --- Questions --------------------------------------------------------------------


def test_the_products_questions_come_before_the_shops_own(client, product):
    ProductQuestion.objects.create(
        product=product,
        question="Codex روی Android هم کار می‌کنه؟",
        answer="بله، به‌صورت **پیش‌نمایش**.",
        sort_order=2,
    )
    ProductQuestion.objects.create(
        product=product, question="چندماهه هم دارید؟", answer="نه.", sort_order=1
    )

    body = page(client, product)
    faq = body.split('id="questions-title"', 1)[1]

    assert faq.index("چندماهه هم دارید؟") < faq.index("<bdi>Codex</bdi> روی <bdi>Android</bdi>")
    assert faq.index("<bdi>Android</bdi>") < faq.index('<dt id="delivery">')
    assert "<strong>پیش‌نمایش</strong>" in faq


# --- Dates the page states ------------------------------------------------------------


def test_price_confirmations_remain_internal_even_with_mixed_dates(client, product):
    now = timezone.now()
    Plan.objects.filter(product=product).update(price_confirmed_at=now - timedelta(days=9))
    Plan.objects.create(product=product, title="۳ ماهه", cost_price=1, sale_price=3900000)
    Plan.objects.filter(title="۳ ماهه").update(price_confirmed_at=now)
    # A plan nobody can buy does not hold the date back.
    Plan.objects.create(
        product=product, title="قدیمی", cost_price=1, sale_price=1, is_available=False
    )
    Plan.objects.filter(title="قدیمی").update(price_confirmed_at=now - timedelta(days=90))

    response = client.get(reverse("product", args=[product.slug]))

    oldest = now - timedelta(days=9)
    assert product.plans.get(title="۱ ماهه").price_confirmed_at == oldest
    assert "قیمت‌ها بررسی‌شده" not in response.content.decode()


def test_a_price_nobody_has_confirmed_leaves_the_date_off(client, product):
    Plan.objects.create(product=product, title="۳ ماهه", cost_price=1, sale_price=3900000)
    Plan.objects.filter(title="۱ ماهه").update(price_confirmed_at=None)

    response = client.get(reverse("product", args=[product.slug]))

    assert product.plans.get(title="۱ ماهه").price_confirmed_at is None
    assert "قیمت‌ها بررسی‌شده" not in response.content.decode()


def test_listings_do_not_print_internal_confirmation_dates(client, product):
    week_ago = timezone.now() - timedelta(days=7)
    Plan.objects.filter(product=product).update(price_confirmed_at=week_ago)
    other = Product.objects.create(
        category=product.category,
        name="Claude Pro",
        slug="claude-pro",
        delivery_type=Product.DeliveryType.ON_CUSTOMER_ACCOUNT,
        status=Product.Status.ACTIVE,
    )
    Plan.objects.create(product=other, title="۱ ماهه", cost_price=1, sale_price=900000)

    for url in (reverse("home"), reverse("category", args=["ai"])):
        assert "قیمت‌ها بررسی‌شده" not in client.get(url).content.decode(), url


def test_fact_review_date_is_retained_without_a_public_label(client, product):
    assert "آخرین بررسی" not in page(client, product)

    product.facts_checked_on = date(2026, 10, 19)
    product.save()

    assert "آخرین بررسی:" not in page(client, product)
    product.refresh_from_db()
    assert product.facts_checked_on == date(2026, 10, 19)


def test_the_buy_box_links_to_the_conditions(client, product):
    body = page(client, product)

    assert (
        '<a href="#before-buying">گارانتی و شرایط خرید</a>' in body.split('class="pdp__buy"', 1)[1]
    )


def test_the_buy_box_does_not_repeat_the_shop_under_the_button(client, product):
    """Delivery is already on the page, and toman payment on the home page and footer."""
    body = page(client, product)
    assert "پرداخت تومانی، بدون کارت ارزی" not in body
    assert "در اولین فرصت" not in body


def test_serve_public_media_supports_byte_ranges_and_keeps_suppliers_blocked(tmp_path):
    from django.http import Http404
    from django.test import RequestFactory

    from config.urls import serve_public_media

    payload = b"0123456789abcdef"
    video = tmp_path / "videos" / "clip.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(payload)
    secret = tmp_path / "suppliers" / "secret.png"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_bytes(b"private")

    rf = RequestFactory()

    # Plain GET advertises byte ranges so browsers enable video timeline scrubbing.
    full = serve_public_media(rf.get("/media/videos/clip.mp4"), "videos/clip.mp4", tmp_path)
    assert full.status_code == 200
    assert full["Accept-Ranges"] == "bytes"
    assert b"".join(full.streaming_content) == payload

    # Explicit byte slice.
    part = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE="bytes=0-3"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert part.status_code == 206
    assert part["Accept-Ranges"] == "bytes"
    assert part["Content-Range"] == f"bytes 0-3/{len(payload)}"
    assert part["Content-Length"] == "4"
    assert b"".join(part.streaming_content) == b"0123"

    # Open-ended slice, suffix slice, and clamped end.
    tail = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE="bytes=12-"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert tail.status_code == 206
    assert tail["Content-Range"] == f"bytes 12-15/{len(payload)}"
    assert b"".join(tail.streaming_content) == b"cdef"

    suffix = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE="bytes=-4"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert suffix.status_code == 206
    assert suffix["Content-Range"] == f"bytes 12-15/{len(payload)}"
    assert b"".join(suffix.streaming_content) == b"cdef"

    clamped = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE="bytes=14-999"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert clamped.status_code == 206
    assert clamped["Content-Range"] == f"bytes 14-15/{len(payload)}"
    assert b"".join(clamped.streaming_content) == b"ef"

    # HEAD ignores Range per RFC 9110 §14.2 and returns 200 with full length.
    head = serve_public_media(
        rf.head("/media/videos/clip.mp4", HTTP_RANGE="bytes=0-3"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert head.status_code == 200
    assert head["Accept-Ranges"] == "bytes"
    assert head["Content-Length"] == str(len(payload))
    assert "Content-Range" not in head

    # Conditional GET preconditions run before Range (RFC 9110 §13.2.2).
    unmodified = serve_public_media(
        rf.get(
            "/media/videos/clip.mp4",
            HTTP_RANGE="bytes=0-3",
            HTTP_IF_MODIFIED_SINCE=part["Last-Modified"],
        ),
        "videos/clip.mp4",
        tmp_path,
    )
    assert unmodified.status_code == 304
    modified_since = serve_public_media(
        rf.get(
            "/media/videos/clip.mp4",
            HTTP_RANGE="bytes=0-3",
            HTTP_IF_MODIFIED_SINCE="Wed, 21 Oct 2015 07:28:00 GMT",
        ),
        "videos/clip.mp4",
        tmp_path,
    )
    assert modified_since.status_code == 206
    assert b"".join(modified_since.streaming_content) == b"0123"

    # If-Range matches Last-Modified for 206 and falls back to 200 on mismatch.
    matching = serve_public_media(
        rf.get(
            "/media/videos/clip.mp4",
            HTTP_RANGE="bytes=0-3",
            HTTP_IF_RANGE=part["Last-Modified"],
        ),
        "videos/clip.mp4",
        tmp_path,
    )
    assert matching.status_code == 206
    mismatched = serve_public_media(
        rf.get(
            "/media/videos/clip.mp4",
            HTTP_RANGE="bytes=0-3",
            HTTP_IF_RANGE="Wed, 21 Oct 2015 07:28:00 GMT",
        ),
        "videos/clip.mp4",
        tmp_path,
    )
    assert mismatched.status_code == 200
    assert mismatched["Accept-Ranges"] == "bytes"

    # Unsatisfiable ranges return 416 with total length; malformed or multi-range falls back to 200.
    for bad_range in ("bytes=999-", "bytes=5-2", "bytes=-0"):
        unsat = serve_public_media(
            rf.get("/media/videos/clip.mp4", HTTP_RANGE=bad_range),
            "videos/clip.mp4",
            tmp_path,
        )
        assert unsat.status_code == 416, bad_range
        assert unsat["Content-Range"] == f"bytes */{len(payload)}"

    for ignored in ("bytes=0-1, 2-3", "bytes=-", "items=0-3"):
        fallback = serve_public_media(
            rf.get("/media/videos/clip.mp4", HTTP_RANGE=ignored),
            "videos/clip.mp4",
            tmp_path,
        )
        assert fallback.status_code == 200, ignored
        assert fallback["Accept-Ranges"] == "bytes"

    # Huge offsets beyond Python's int-string digit limit return defined HTTP statuses, not 500.
    huge = "9" * 5000
    zeros = "0" * 5000
    huge_start = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE=f"bytes={huge}-"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert huge_start.status_code == 416
    assert huge_start["Content-Range"] == f"bytes */{len(payload)}"

    huge_end = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE=f"bytes=0-{huge}"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert huge_end.status_code == 206
    assert huge_end["Content-Range"] == f"bytes 0-{len(payload) - 1}/{len(payload)}"
    assert b"".join(huge_end.streaming_content) == payload

    huge_suffix = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE=f"bytes=-{huge}"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert huge_suffix.status_code == 206
    assert huge_suffix["Content-Range"] == f"bytes 0-{len(payload) - 1}/{len(payload)}"
    assert b"".join(huge_suffix.streaming_content) == payload

    zero_suffix = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE=f"bytes=-{zeros}"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert zero_suffix.status_code == 416

    zero_start = serve_public_media(
        rf.get("/media/videos/clip.mp4", HTTP_RANGE=f"bytes={zeros}-3"),
        "videos/clip.mp4",
        tmp_path,
    )
    assert zero_start.status_code == 206
    assert b"".join(zero_start.streaming_content) == b"0123"

    # Range requests never bypass the legacy suppliers/ block.
    with pytest.raises(Http404):
        serve_public_media(
            rf.get("/media/suppliers/secret.png", HTTP_RANGE="bytes=0-3"),
            "suppliers/secret.png",
            tmp_path,
        )


def test_public_media_range_keeps_identity_encoding_through_gzip_middleware(client, tmp_path):
    import importlib
    from pathlib import Path

    from django.test import override_settings

    import config.urls as root_urls

    clip = (Path(__file__).with_name("fixtures") / "product-demo.mp4").read_bytes()
    video = tmp_path / "videos" / "demo.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(clip)

    try:
        with override_settings(DEBUG=True, MEDIA_ROOT=str(tmp_path)):
            importlib.reload(root_urls)
            with override_settings(ROOT_URLCONF=root_urls):
                full = client.get(
                    "/media/videos/demo.mp4",
                    HTTP_ACCEPT_ENCODING="gzip",
                )
                assert full.status_code == 200
                assert full["Accept-Ranges"] == "bytes"
                assert full.get("Content-Encoding") == "identity"
                assert full["Content-Length"] == str(len(clip))
                assert b"".join(full.streaming_content) == clip

                part = client.get(
                    "/media/videos/demo.mp4",
                    HTTP_ACCEPT_ENCODING="gzip",
                    HTTP_RANGE="bytes=0-63",
                )
                assert part.status_code == 206
                assert part["Accept-Ranges"] == "bytes"
                assert part.get("Content-Encoding") == "identity"
                assert part["Content-Range"] == f"bytes 0-63/{len(clip)}"
                assert part["Content-Length"] == "64"
                assert b"".join(part.streaming_content) == clip[:64]

                not_mod = client.get(
                    "/media/videos/demo.mp4",
                    HTTP_IF_MODIFIED_SINCE=full["Last-Modified"],
                    HTTP_RANGE="bytes=0-63",
                )
                assert not_mod.status_code == 304

                head_resp = client.head(
                    "/media/videos/demo.mp4",
                    HTTP_RANGE="bytes=0-63",
                )
                assert head_resp.status_code == 200
                assert head_resp["Accept-Ranges"] == "bytes"
                assert head_resp["Content-Length"] == str(len(clip))
                assert "Content-Range" not in head_resp
    finally:
        importlib.reload(root_urls)
