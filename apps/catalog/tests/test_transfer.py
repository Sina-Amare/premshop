"""The catalogue filled from outside: what its key opens, and what stays shut (ADR-0041)."""

# ruff: noqa: F811

from __future__ import annotations

import io
import json
import threading
import time
from datetime import timedelta
from typing import Any

import pytest
import time_machine
from django.contrib.admin.models import LogEntry
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.catalog import transfer
from apps.catalog.admin import LEAVES_UNSEEN, SEE_IT_FIRST
from apps.catalog.models import (
    CatalogueKey,
    Category,
    Plan,
    PlanSupplierLink,
    Product,
    ProductSection,
    SupplierItem,
    SupplierSnapshot,
)
from apps.catalog.tests.test_admin import (  # noqa: F401
    FormFields,
    catalogue,
    change_url,
    form_of,
    operator,
    plan_prefix,
)
from apps.catalog.tests.test_plan_follows_supplier import (  # noqa: F401
    RATE,
    _link,
    order,
    suppliers,
)

pytestmark = pytest.mark.django_db
FILM = b"\0\0\0\x18ftypmp42" + b"\0" * 64


def picture() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (64, 48), "navy").save(out, "PNG")
    return out.getvalue()


@pytest.fixture(autouse=True)
def _own_media(settings: Any, tmp_path: Any) -> None:
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def holder() -> Client:
    return Client(
        enforce_csrf_checks=True, headers={"authorization": f"Bearer {transfer.make_key(14)}"}
    )


def send(holder: Client, content: dict[str, Any], slug: str | None = None) -> Any:
    where = f"/catalogue/{slug or content['slug']}/"
    return holder.post(where, {"content": json.dumps(content)})


def send_file(holder: Client, kind: str, data: bytes, slug: str = "claude-pro") -> Any:
    file = SimpleUploadedFile("anything", data)
    return holder.post(f"/catalogue/{slug}/", {"kind": kind, "file": file})


def of(holder: Client, slug: str) -> dict[str, Any]:
    found = {one["slug"]: one for one in holder.get("/catalogue/").json()["products"]}
    return dict(found[slug])


def new_product(**changes: Any) -> dict[str, Any]:
    return {
        "slug": "claude-pro",
        "base": "new",
        "category": "ai",
        "name": "Claude Pro",
        "short_description": "دستیار نوشتن و کدنویسی",
        "delivery_type": Product.DeliveryType.READY_ACCOUNT.value,
        "plans": [
            {"title": "۱ ماهه", "duration_days": 30, "cost_price": 2_000_000}
            | {"sale_price": 2_600_000, "min_profit": 400_000}
            | {"input_type": "none", "telegram_required": False}
        ],
        "questions": [{"question": "کِی می‌رسد؟", "answer": "همان روز."}],
    } | changes


def test_without_its_key_the_address_is_one_nobody_has(catalogue: Any) -> None:
    old = transfer.make_key(14)
    key = transfer.make_key(14)
    assert key not in str(CatalogueKey.objects.values().get())
    for given in ("", "Bearer ", "Bearer None", f"Bearer {old}", f"Token {key}", key):
        for path in ("/catalogue/", "/catalogue/live/"):
            assert Client(headers={"authorization": given}).get(path).status_code == 404
            assert Client(headers={"authorization": given}).post(path).status_code == 404
    right = {"authorization": f"Bearer {key}"}
    assert Client(headers=right).get("/catalogue/").status_code == 200
    assert transfer.end_key() and not transfer.end_key()
    assert Client(headers=right).get("/catalogue/").status_code == 404


def test_the_command_makes_a_key_with_an_end_and_ends_it(capsys: Any) -> None:
    call_command("catalogue_key", days=3)
    right = {"authorization": f"Bearer {capsys.readouterr().out.split()[0]}"}
    with time_machine.travel(timezone.now() + timedelta(days=2, hours=23)):
        assert Client(headers=right).get("/catalogue/").status_code == 200
    with time_machine.travel(timezone.now() + timedelta(days=3, seconds=1)):
        assert Client(headers=right).get("/catalogue/").status_code == 404
    call_command("catalogue_key", off=True)
    assert Client(headers=right).get("/catalogue/").status_code == 404
    call_command("catalogue_key", off=True)
    assert "no key" in capsys.readouterr().out
    for days in (0, 31):
        with pytest.raises(CommandError):
            call_command("catalogue_key", days=days)


def test_it_reads_the_catalogue_and_the_offers(
    holder: Client,
    catalogue: Any,
    suppliers: Any,
) -> None:
    suppliers.says("first", 20, 5)
    told = holder.get("/catalogue/")
    assert told.headers["Cache-Control"].count("no-store") == 1
    content = told.json()
    assert set(content) == {"categories", "products", "offers"}
    assert {one["slug"]: one["status"] for one in content["products"]}["draft"] == "draft"
    assert [(o["supplier"], o["available"]) for o in content["offers"]] == [("first", 5)]


def test_reading_the_offers_leaves_each_suppliers_whole_list_in_the_database(
    holder: Client, catalogue: Any
) -> None:
    """Every offer once carried its supplier's whole list along: 1.25 GB for 4,609 offers."""
    supplier = SupplierSnapshot.objects.create(
        key="large", display_name="Large", items=["a whole list" * 10], avatar_data=b"a picture"
    )
    SupplierItem.objects.bulk_create(
        SupplierItem(supplier=supplier, product_id=str(n), name=f"Offer {n}", price_amount=5)
        for n in range(3)
    )
    with CaptureQueriesContext(connection) as asked:
        offers = holder.get("/catalogue/").json()["offers"]
    assert [(o["supplier"], o["name"]) for o in offers] == [("Large", f"Offer {n}") for n in "012"]
    of_offers = [q["sql"] for q in asked if '"catalog_supplieritem"' in q["sql"]]
    assert len(of_offers) == 1
    for heavy in ('"items"', '"avatar_data"', '"description"', '"search_text"'):
        assert heavy not in of_offers[0]


def test_a_new_product_arrives_whole_and_as_a_draft(holder: Client, catalogue: Any) -> None:
    image = send_file(holder, "product", picture()).json()["file"]
    film = send_file(holder, "video", FILM).json()["file"]
    poster = send_file(holder, "poster", picture()).json()["file"]
    assert send_file(holder, "video", FILM).json()["file"] == film
    section = {"kind": "benefits", "title": "کجا به کارتان می‌آید", "body": "**نوشتن**"}
    content = new_product(
        image=image,
        status="active",  # Said by a copy of a product on sale. Nobody but the operator publishes.
        additional_categories=[],
        sections=[section | {"image": "", "video": film, "poster": poster, "image_alt": "فیلم"}],
    )
    told = send(holder, content)
    assert told.status_code == 200, told.content.decode()
    product = Product.objects.get(slug="claude-pro")
    assert (product.status, told.json()["product"]["status"]) == ("draft", "draft")
    assert any("نکات استفاده" in one for one in told.json()["before_publishing"])
    assert default_storage.exists(product.image.name) and "media:" + product.image.name == image
    plan, section_row = product.plans.get(), product.sections.get()
    assert (plan.sale_price, plan.min_profit, plan.is_available) == (2_600_000, 400_000, True)
    assert "media:" + section_row.video.name == film
    assert told.json()["product"] == of(holder, "claude-pro")
    # Sent again as it was read, it changes nothing.
    again = send(holder, of(holder, "claude-pro"))
    assert again.json() == told.json()
    assert product.sections.get().pk == section_row.pk


def test_a_change_made_in_the_panel_since_is_kept(holder: Client, catalogue: Any) -> None:
    content = of(holder, "draft")
    Product.objects.filter(slug="draft").update(short_description="نوشته‌ی پنل")
    refused = send(holder, content | {"short_description": "نوشته‌ی بیرون"})
    assert refused.status_code == 409 and "read it again" in refused.json()["refused"]
    assert Product.objects.get(slug="draft").short_description == "نوشته‌ی پنل"
    now = of(holder, "draft")
    assert send(holder, now | {"short_description": "نوشته‌ی بیرون"}).status_code == 200
    # A deleted one does not come back by an old copy, nor is one there made twice.
    Product.objects.filter(slug="draft").delete()
    assert send(holder, now).status_code == 409
    assert send(holder, of(holder, "live") | {"base": "new"}).status_code == 409


@pytest.mark.parametrize("slug", ["live", "gone"])
@pytest.mark.parametrize(
    "change",
    [
        {"short_description": "نوشته‌ی تازه"},
        {"warranty": "full_period", "delivery_hours": 1},
        {"delivery_type": Product.DeliveryType.GIFT_CARD.value},
        {"category": "new", "additional_categories": []},
        {"plans": [new_product()["plans"][0] | {"title": "۳ ماهه"}]},
    ],
)
def test_what_customers_see_does_not_change(
    holder: Client, catalogue: Any, slug: str, change: dict[str, Any]
) -> None:
    Category.objects.create(name="تازه", slug="new")
    before = of(holder, slug)
    refused = send(holder, before | change)
    assert refused.status_code == 409 and "in the panel" in refused.json()["refused"]
    assert of(holder, slug) == before


def test_a_draft_somebody_ordered_does_not_change(
    holder: Client, catalogue: Any, order: Any
) -> None:
    """Whoever delivers that order reads the supplier's page and the cost from its plan."""
    live = catalogue["live"]
    order(live.plans.first())
    Product.objects.filter(pk=live.pk).update(status=Product.Status.DRAFT)
    before = of(holder, "live")
    plans = [plan | {"supplier_url": "https://example.com/other"} for plan in before["plans"]]
    refused = send(holder, before | {"plans": plans})
    assert refused.status_code == 409 and "in the panel" in refused.json()["refused"]
    assert of(holder, "live") == before


def test_an_answer_that_was_lost_can_be_asked_again(holder: Client, catalogue: Any) -> None:
    first = send(holder, new_product())
    assert send(holder, new_product()).json() == first.json()
    changed = of(holder, "claude-pro") | {"short_description": "دستیار نوشتن"}
    assert send(holder, changed).json() == send(holder, changed).json()


def test_a_plan_is_neither_lost_nor_doubled_by_another_title(
    holder: Client, catalogue: Any
) -> None:
    content = of(holder, "draft")
    content["plans"][0]["title"] = "یک‌ماهه"
    refused = send(holder, content)
    assert refused.status_code == 409 and "۱ ماهه" in refused.json()["refused"]
    assert Plan.objects.filter(product__slug="draft").count() == 1


def test_every_kind_of_section_can_be_read_changed_and_sent(holder: Client, catalogue: Any) -> None:
    kinds = ProductSection.Kind.values
    sections = [{"kind": kind, "title": f"بخش {kind}", "body": "متن"} for kind in kinds]
    assert send(holder, new_product(sections=sections)).status_code == 200
    ids = dict(ProductSection.objects.values_list("kind", "pk"))
    content = of(holder, "claude-pro")
    content["sections"].reverse()
    content["sections"][0]["body"] = "متن تازه"
    told = send(holder, content)
    assert told.status_code == 200, told.content.decode()
    assert [one["kind"] for one in of(holder, "claude-pro")["sections"]] == kinds[::-1]
    # The same rows, which a form open in the panel knows by their ids.
    assert dict(ProductSection.objects.values_list("kind", "pk")) == ids
    assert send(holder, of(holder, "claude-pro") | {"sections": []}).status_code == 200
    assert not ProductSection.objects.exists()


def test_a_row_takes_nothing_from_the_one_it_replaces(holder: Client, catalogue: Any) -> None:
    rows = {
        "sections": [{"kind": "benefits", "title": "تیتر", "body": "متن", "image_alt": "عکس"}],
        "specs": [{"title": "ریجن", "value": "جهانی", "is_key": True}],
    }
    assert send(holder, new_product(**rows)).status_code == 200
    other = {
        "sections": [{"kind": "after_payment", "body": "متن"}],
        "specs": [{"title": "دستگاه", "value": "۲"}],
    }
    assert send(holder, of(holder, "claude-pro") | other).status_code == 200
    now = of(holder, "claude-pro")
    assert (now["sections"][0]["title"], now["sections"][0]["image_alt"]) == ("", "")
    assert now["specs"] == [{"title": "دستگاه", "value": "۲", "is_key": False}]


def test_a_field_left_out_is_empty_when_nothing_else_changed(
    holder: Client, catalogue: Any
) -> None:
    film = send_file(holder, "video", FILM).json()["file"]
    section = {"kind": "free", "title": "a", "body": "متن"}
    rows = {
        "sections": [section | {"video": film, "image_alt": "عکس"}],
        "specs": [{"title": "ریجن", "value": "جهانی", "is_key": True}],
    }
    assert send(holder, new_product(**rows)).status_code == 200
    less = {"sections": [section], "specs": [{"title": "ریجن", "value": "جهانی"}]}
    assert send(holder, of(holder, "claude-pro") | less).status_code == 200
    now = of(holder, "claude-pro")
    assert (now["sections"][0]["video"], now["sections"][0]["image_alt"]) == ("", "")
    assert now["specs"][0]["is_key"] is False


def test_a_section_takes_three_pictures(holder: Client, catalogue: Any) -> None:
    file = send_file(holder, "section", picture()).json()["file"]
    section = {"kind": "benefits", "title": "امکانات", "body": "### یک\n\n### دو\n\n### سه"}
    pictures = {name: file for name in ProductSection.PICTURES}
    texts = {f"{name}_alt": f"تصویر {name}" for name in ProductSection.PICTURES}
    told = send(holder, new_product(sections=[section | pictures | texts]))
    assert told.status_code == 200, told.content.decode()
    row = ProductSection.objects.get()
    assert {name: "media:" + str(getattr(row, name)) for name in pictures} == pictures
    now = of(holder, "claude-pro")
    assert {name: now["sections"][0][name] for name in texts} == texts
    # One left out is gone, and a picture never comes without its words.
    less = section | {"image": file, "image_alt": "تصویر"}
    assert send(holder, now | {"sections": [less]}).status_code == 200
    assert not ProductSection.objects.get().image_2
    refused = send(holder, of(holder, "claude-pro") | {"sections": [less | {"image_3": file}]})
    assert refused.status_code == 409 and "image_3_alt" in refused.json()["refused"]


def test_a_section_without_the_later_pictures_keeps_the_base_it_had(
    holder: Client, catalogue: Any
) -> None:
    """A product.json made before those two came is still what the shop has."""
    ProductSection.objects.create(product=catalogue["draft"], kind="benefits", body="متن")
    now = of(holder, "draft")
    before = [
        {name: value for name, value in row.items() if not name.startswith(("image_2", "image_3"))}
        for row in now["sections"]
    ]
    assert len(before[0]) == len(now["sections"][0]) - 4
    assert transfer._mark(now | {"sections": before}) == now["base"]
    ProductSection.objects.update(image_2="sections/a.png", image_2_alt="تصویر")
    assert of(holder, "draft")["base"] != now["base"]


def test_files_put_there_by_the_panel_stay_named(holder: Client, catalogue: Any) -> None:
    name = default_storage.save("videos/draft/معرفی_کلاد.mp4", ContentFile(FILM))
    ProductSection.objects.create(
        product=catalogue["draft"], kind="benefits", title="فیلم", body="متن", video=name
    )
    content = of(holder, "draft")
    content["sections"][0]["body"] = "متن تازه"
    told = send(holder, content)
    assert told.status_code == 200, told.content.decode()
    assert ProductSection.objects.get().video.name == name


def test_a_supplied_plan_keeps_its_suppliers_cost(
    holder: Client,
    catalogue: Any,
    suppliers: Any,
) -> None:
    plans = [new_product()["plans"][0] | {"sale_price": 9_000_000}]
    assert send(holder, new_product(plans=plans)).status_code == 200
    plan = Plan.objects.get(product__slug="claude-pro")
    _link(plan, suppliers.says("first", 21, 5))
    content = of(holder, "claude-pro")
    assert content["plans"][0]["cost_price"] == 21 * RATE
    # The supplier's price moves on its own, which is no change of the page.
    suppliers.says("first", 22, 5)
    content["plans"][0] |= {"cost_price": 1, "sale_price": 8_000_000}
    assert send(holder, content).status_code == 200
    plan.refresh_from_db()
    assert (plan.cost_price, plan.sale_price) == (22 * RATE, 8_000_000)
    assert PlanSupplierLink.objects.filter(plan=plan).count() == 1


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"is_featured": True}, "unknown in product: is_featured"),
        ({"plans": [new_product()["plans"][0] | {"is_available": True}]}, "unknown in plan"),
        ({"plans": [new_product()["plans"][0] | {"sale_price": 0}]}, "above zero"),
        ({"plans": [new_product()["plans"][0]] * 2}, "one title"),
        ({"category": "nowhere"}, "no category nowhere"),
        ({"name": ""}, "product name: "),
        ({"delivery_note": None}, "product delivery_note: "),
        ({"facts_checked_on": "1405/10/06"}, "product facts_checked_on: "),
        ({"name": "Claude\0Pro"}, "zero"),
        # The panel could not show such a day, nor open the page to correct it.
        ({"facts_checked_on": "0621-01-01"}, "product facts_checked_on: a year"),
        *(
            ({"plans": [new_product()["plans"][0] | {name: day}]}, f"plan {name}: a year")
            for name in ("promo_starts_at", "promo_ends_at")
            for day in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00", "0300-01-01")
        ),
        ({"plans": [{"title": "a"}, {"title": "a "}]}, "two plans have one title"),
        ({"additional_categories": ["ai"]}, "main category"),
        ({"plans": [new_product()["plans"][0] | {"sale_price": "2,600,000"}]}, "plan sale_price: "),
        ({"plans": [new_product()["plans"][0] | {"duration_days": 9_000}]}, "3660 days"),
        (
            {
                "plans": [
                    new_product()["plans"][0]
                    | {"promo_price": 2_500_000, "promo_ends_at": "2020-01-01T00:00:00Z"}
                ]
            },
            "has passed",
        ),
        ({"image": "media:../../etc/passwd"}, "no file"),
        ({"image": "media:products/../../secret.png"}, "no file"),
        ({"image": "media:suppliers/one.png"}, "no file"),
        ({"image": "media:products/not-there.png"}, "no file"),
        ({"image": "media:products/."}, "no file"),
        ({"image": "https://example.com/one.png"}, "no file"),
        ({"questions": [{"question": "چرا؟", "answer": "چون.", "product": 1}]}, "unknown in"),
    ],
)
def test_what_does_not_fit_is_refused_and_saves_nothing(
    holder: Client,
    catalogue: Any,
    change: dict[str, Any],
    why: str,
) -> None:
    refused = send(holder, new_product(**change))
    assert refused.status_code == 409, refused.content.decode()
    assert why in refused.json()["refused"]
    assert not Product.objects.filter(slug="claude-pro").exists()


def test_a_price_that_is_a_huge_number_is_refused_at_once(holder: Client, catalogue: Any) -> None:
    """Written out, it has three million digits, and the whole worker waits for them."""
    start = time.monotonic()
    plans = [new_product()["plans"][0] | {"sale_price": "1E+3000000"}]
    assert send(holder, new_product(plans=plans)).status_code == 409
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("name", ["plans", "sections", "specs", "questions"])
def test_a_list_has_an_end(holder: Client, catalogue: Any, name: str) -> None:
    """Two million letters where a list belongs would be two million rows to make."""
    start = time.monotonic()
    for much in ("x" * 2_000_000, [{}] * 101):
        refused = send(holder, new_product(**{name: much}))
        assert refused.status_code == 409 and "100 at most" in refused.json()["refused"]
    assert time.monotonic() - start < 3


def test_the_main_category_alone_is_checked_too(holder: Client, catalogue: Any) -> None:
    Category.objects.create(name="تازه", slug="new")
    assert send(holder, new_product(additional_categories=["new"])).status_code == 200
    base = of(holder, "claude-pro")["base"]
    refused = send(holder, {"slug": "claude-pro", "base": base, "category": "new"})
    assert refused.status_code == 409 and "main category" in refused.json()["refused"]


def test_a_slug_the_panel_took_can_have_files(holder: Client, catalogue: Any) -> None:
    Product.objects.filter(slug="draft").update(slug="Draft_1")
    image = send_file(holder, "product", picture(), slug="Draft_1")
    assert image.status_code == 200
    told = send(holder, of(holder, "Draft_1") | {"image": image.json()["file"]})
    assert told.status_code == 200, told.content.decode()


def test_a_picture_is_no_film_and_a_name_has_an_end(holder: Client, catalogue: Any) -> None:
    film = send_file(holder, "video", FILM).json()["file"]
    assert send(holder, new_product(image=film)).status_code == 409
    section = {"kind": "benefits", "title": "فیلم", "body": "متن", "video": film}
    assert send(holder, new_product(sections=[section])).status_code == 200
    # Nor when it is the product's own.
    assert send(holder, of(holder, "claude-pro") | {"image": film}).status_code == 409
    long = send_file(holder, "product", picture(), slug="a" * 90)
    assert long.status_code == 409 and "too long" in long.json()["refused"]


def test_what_is_not_in_the_format_is_refused(holder: Client, catalogue: Any) -> None:
    whole = json.dumps(new_product())
    for body in (
        *("", "not json", "[]", "3", '{"slug": "claude-pro"}', "[" * 200_000),
        whole.replace('"duration_days": 30', '"duration_days": Infinity'),
        whole.replace('"duration_days": 30', '"duration_days": 1e999'),
    ):
        assert holder.post("/catalogue/claude-pro/", {"content": body}).status_code in {400, 409}
    assert holder.post("/catalogue/claude-pro/").status_code == 400
    assert holder.post("/catalogue/", {"content": '[{"name": "x"}]'}).status_code == 400
    assert send(holder, new_product(), slug="another").status_code == 409
    assert send(holder, new_product(plans=[3])).status_code == 400
    assert send(holder, new_product(base=None)).status_code == 409
    assert not Product.objects.filter(slug="claude-pro").exists()


def test_only_pictures_and_films_are_kept(holder: Client) -> None:
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    for kind, data in (
        *(("product", svg), ("section", FILM), ("poster", b""), ("video", picture())),
        *(("video", FILM + b"\0" * transfer.MAX_FILM_BYTES), ("anything", picture())),
    ):
        assert send_file(holder, kind, data).status_code in {400, 409}, kind
    assert default_storage.listdir("") == ([], [])


def send_categories(holder: Client, *sent: dict[str, Any]) -> Any:
    return holder.post("/catalogue/", {"content": json.dumps(sent)})


def test_categories_are_added_and_changed_until_customers_see_them(
    holder: Client, catalogue: Any
) -> None:
    def there(slug: str) -> dict[str, Any]:
        return {one["slug"]: one for one in holder.get("/catalogue/").json()["categories"]}[slug]

    music = {"slug": "music", "base": "new", "name": "موسیقی", "sort_order": 7}
    told = send_categories(holder, music)
    assert told.status_code == 200, told.content.decode()
    assert there("music") in told.json()["categories"]
    assert send_categories(holder, music).status_code == 200  # Its answer was lost.
    old = there("music")
    assert send_categories(holder, old | {"intro": "برای شنیدن"}).status_code == 200
    # What somebody wrote in the panel meanwhile stays.
    Category.objects.filter(slug="music").update(name="موسیقی و صدا")
    refused = send_categories(holder, old | {"tone": "blue"})
    assert refused.status_code == 409 and "read it again" in refused.json()["refused"]
    assert Category.objects.get(slug="music").intro == "برای شنیدن"
    # A product on sale stands in this one.
    seen = send_categories(holder, there("ai") | {"name": "نام دیگر"})
    assert seen.status_code == 409 and "in the panel" in seen.json()["refused"]
    # All or none.
    games = {"slug": "games", "base": "new", "name": "بازی"}
    assert send_categories(holder, games, games | {"slug": "x", "tone": "?"}).status_code == 409
    assert not Category.objects.filter(slug="games").exists()


def test_nothing_else_is_done_there(holder: Client, catalogue: Any) -> None:
    for method in ("get", "put", "patch", "delete"):
        assert getattr(holder, method)("/catalogue/live/").status_code == 405
    for method in ("put", "patch", "delete"):
        assert getattr(holder, method)("/catalogue/").status_code == 405
    assert SupplierItem.objects.count() == 0 and Product.objects.count() == 3


CHANGES: list[dict[str, Any]] = [
    {"warranty": "full_period"},
    {"plans": [{"title": "۱ ماهه", "sale_price": 1_000}]},
    {"questions": [{"question": "چرا؟", "answer": "چون."}]},
]


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("status", ["active", "unavailable"])
def test_the_operator_publishes_only_what_the_page_showed(
    holder: Client,
    client: Client,
    operator: Any,
    catalogue: Any,
    change: dict[str, Any],
    status: str,
) -> None:
    """The machine goes on while the operator reviews. A price, a promise or a row that came
    after the page was opened goes to the site from neither the page nor the list."""
    draft = catalogue["draft"]
    url, publish = change_url(draft), {"action": "publish", "_selected_action": [draft.pk]}
    changelist = reverse("admin:catalog_product_changelist")

    def now() -> str:
        draft.refresh_from_db()
        return str(draft.status)

    page = form_of(client, url)
    assert send(holder, of(holder, "draft") | change).status_code == 200
    refused = client.post(url, page | {"status": status})
    assert refused.status_code == 200 and now() == "draft"
    # The page that came back is as old as before: it shows no row added since.
    again = FormFields.read(refused.content.decode(), "product_form")
    assert client.post(url, again).status_code == 200 and now() == "draft"
    # As the message says: saved as a draft, which publishes nothing from the list either.
    client.post(url, again | {"status": "draft"})
    told = client.post(changelist, publish, follow=True).content.decode()
    assert now() == "draft" and str(SEE_IT_FIRST) in told
    # Opened again, it is what the operator saw.
    assert client.post(url, form_of(client, url) | {"status": status}).status_code == 302
    assert now() == status


def test_a_reviewed_draft_is_published_from_the_list(
    holder: Client, client: Client, operator: Any, catalogue: Any
) -> None:
    draft = catalogue["draft"]
    assert send(holder, of(holder, "draft") | CHANGES[0]).status_code == 200
    assert client.post(change_url(draft), form_of(client, change_url(draft))).status_code == 302
    asked = {"action": "publish", "_selected_action": [draft.pk]}
    client.post(reverse("admin:catalog_product_changelist"), asked)
    draft.refresh_from_db()
    assert draft.is_public


def test_no_other_page_carries_an_unseen_draft_to_the_site(
    holder: Client, client: Client, operator: Any, catalogue: Any
) -> None:
    """Its plan moved to a product on the site, or its sections copied onto one."""
    draft, live = catalogue["draft"], catalogue["live"]
    plan = draft.plans.get()
    page = form_of(client, reverse("admin:catalog_plan_change", args=[plan.pk]), "plan_form")
    text = {"kind": "free", "title": "a", "body": "متن از بیرون"}
    change = {"plans": [{"title": plan.title, "sale_price": 1_000}], "sections": [text]}
    assert send(holder, of(holder, "draft") | change).status_code == 200

    url = reverse("admin:catalog_plan_change", args=[plan.pk])
    moved = {"product": str(live.pk), "title": "دیگر"}
    for form in (page, form_of(client, url, "plan_form")):
        told = client.post(url, form | moved)
        assert told.status_code == 200 and str(LEAVES_UNSEEN) in told.content.decode()
        plan.refresh_from_db()
        assert plan.product == draft

    asked = {"action": "copy_sections", "_selected_action": [live.pk]}
    changelist = reverse("admin:catalog_product_changelist")
    Product.objects.filter(pk=live.pk).update(status=Product.Status.UNAVAILABLE)
    client.post(changelist, asked | {"source": draft.pk})
    assert not live.sections.filter(body=text["body"]).exists()


@pytest.mark.django_db(transaction=True)
def test_the_list_says_what_it_did_when_a_save_from_outside_came_first(
    holder: Client, client: Client, operator: Any, catalogue: Any
) -> None:
    draft = catalogue["draft"]
    changelist = reverse("admin:catalog_product_changelist")
    told: list[str] = []

    def publish() -> None:
        asked = {"action": "publish", "_selected_action": [draft.pk]}
        try:
            told.append(client.post(changelist, asked, follow=True).content.decode())
        finally:
            connection.close()

    with transaction.atomic():
        Product.objects.filter(pk=draft.pk).update(outside_saved_at=timezone.now())
        thread = threading.Thread(target=publish)
        thread.start()
        thread.join(1)
        assert thread.is_alive()
    thread.join(10)
    draft.refresh_from_db()
    assert draft.status == Product.Status.DRAFT
    assert str(SEE_IT_FIRST) in told[0] and "محصول منتشر شد" not in told[0]
    assert not LogEntry.objects.filter(object_id=str(draft.pk)).exists()


def test_what_the_operator_is_typing_survives_a_save_from_outside(
    holder: Client, client: Client, operator: Any, catalogue: Any
) -> None:
    """Of two sections of one kind and three questions, the others change or go."""
    draft = catalogue["draft"]
    rows = {
        "sections": [{"kind": "free", "title": one, "body": f"متن {one}"} for one in "ab"],
        "questions": [{"question": f"{one}؟", "answer": f"پاسخ {one}"} for one in "abc"],
    }
    assert send(holder, of(holder, "draft") | rows).status_code == 200
    typed = {"sections-1-body": "نوشته‌ی اپراتور", "questions-2-answer": "پاسخ اپراتور"}
    page = form_of(client, change_url(draft)) | typed
    other = {
        "sections": rows["sections"][1:],
        "questions": [rows["questions"][1] | {"answer": "عوض‌شده"}, rows["questions"][2]],
    }
    assert send(holder, of(holder, "draft") | other).status_code == 200
    # The panel says that rows are gone, and the next save keeps the rest.
    told = client.post(change_url(draft), page)
    assert told.status_code == 200
    again = FormFields.read(told.content.decode(), "product_form")
    assert client.post(change_url(draft), again).status_code == 302
    assert list(draft.sections.values_list("title", "body")) == [("b", "نوشته‌ی اپراتور")]
    answers = draft.questions.order_by("sort_order").values_list("question", "answer")
    assert list(answers) == [("b؟", "عوض‌شده"), ("c؟", "پاسخ اپراتور")]


def test_what_was_typed_in_one_section_never_lands_in_another(
    holder: Client, client: Client, operator: Any, catalogue: Any
) -> None:
    """Section «a» goes and «n» comes, of the same kind, while the operator writes into «a»."""
    draft = catalogue["draft"]

    def sections(*titles: str) -> dict[str, Any]:
        return {"sections": [{"kind": "free", "title": t, "body": f"متن {t}"} for t in titles]}

    assert send(holder, of(holder, "draft") | sections("a", "b")).status_code == 200
    page = form_of(client, change_url(draft)) | {"sections-0-image_alt": "نوشته‌ی اپراتور"}
    assert send(holder, of(holder, "draft") | sections("b", "n")).status_code == 200
    told = client.post(change_url(draft), page)
    assert told.status_code == 200
    again = FormFields.read(told.content.decode(), "product_form")
    assert client.post(change_url(draft), again).status_code == 302
    assert set(draft.sections.values_list("title", "image_alt")) == {("b", ""), ("n", "")}
