"""The catalogue in and out of the shop from another machine, for whoever holds its key (ADR-0041).

`manage.py catalogue_key` makes the key and ends it. Until then, and after, the address is a 404.
It reads every product, category and supplier offer. It saves drafts nobody has ordered, with their
plans, pictures and films, and categories no customer sees yet. It publishes and deletes nothing,
and what it saved is published only from the product's own page in the panel, opened afterwards.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import secrets
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import DataError, IntegrityError, models, transaction
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt

from apps.catalog import supplier_watch
from apps.catalog.models import (
    MAX_PLAN_DAYS,
    CatalogueKey,
    Category,
    Plan,
    Product,
    ProductQuestion,
    ProductSection,
    ProductSpec,
    SupplierItem,
    is_not_applicable,
    reencoded,
    validate_image_upload,
)

log = logging.getLogger(__name__)

PRODUCT = (
    *("name", "short_description", "card_tags", "brand_colour", "delivery_type", "aliases"),
    *("warranty", "delivery_hours", "delivery_note", "renewable", "usage_notes", "refund_note"),
    *("important_note", "sources", "facts_checked_on", "time_sensitive"),
    *("seo_title", "seo_description"),
)
PLAN = (
    *("title", "duration_days", "cost_price", "sale_price", "min_profit", "promo_price"),
    *("promo_starts_at", "promo_ends_at", "max_quantity", "input_type", "telegram_required"),
    *("customer_input_label", "supplier_url", "official_price_usd"),
)
# The product's own pictures, and what kind of file each is.
PICTURES = {"image": "product", "official_price_image": "official_price"}
ROWS: dict[str, tuple[type[models.Model], tuple[str, ...], tuple[str, ...]]] = {
    "sections": (
        ProductSection,
        ("kind", "title", "body", "image_alt", "image_2_alt", "image_3_alt"),
        ("image", "image_2", "image_3", "video", "poster"),
    ),
    "specs": (ProductSpec, ("title", "value", "is_key"), ()),
    "questions": (ProductQuestion, ("question", "answer"), ()),
}
CATEGORY = (
    *("slug", "name", "description", "intro", "icon", "tone", "art"),
    *("seo_title", "seo_description", "sort_order"),
)
OFFER = (
    *("product_id", "name", "price_amount", "price_currency", "usd_equivalent_price"),
    *("stock_status", "available", "sold", "duration_days", "duration_label", "region"),
    *("product_type", "access_type", "min_quantity", "warranty_summary"),
    *("price_changed_at", "first_seen_at"),
)
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
STORED = re.compile(r"(?:[A-Za-z0-9_-]+/)+[A-Za-z0-9_-]+\.[a-z0-9]+")
MAX_FILM_BYTES = 12 * 1024**2
MAX_ROWS = 100
# What a file is for: the field that says how large it may be, and where it is kept.
FILES: dict[str, tuple[type[models.Model], str, str]] = {
    "product": (Product, "image", "products/"),
    "official_price": (Product, "official_price_image", "official-prices/"),
    "section": (ProductSection, "image", "sections/"),
    "poster": (ProductSection, "poster", "videos/{slug}/"),
    "video": (ProductSection, "video", "videos/{slug}/"),
}
PRICES = {"sale_price", "min_profit", "promo_price", "promo_starts_at", "promo_ends_at"}


def _fingerprint(key: str) -> str:
    return salted_hmac("catalogue-key", key).hexdigest()


def make_key(days: int) -> str:
    """A new key; the one before ends with it. Only its fingerprint is kept."""
    key = secrets.token_urlsafe(32)
    ends_at = timezone.now() + timedelta(days=days)
    # One row, so two made at one moment do not both live.
    CatalogueKey.objects.update_or_create(
        pk=1, defaults={"fingerprint": _fingerprint(key), "ends_at": ends_at}
    )
    return key


def end_key() -> bool:
    return bool(CatalogueKey.objects.all().delete()[0])


def _has_key(request: HttpRequest) -> bool:
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    return (
        scheme == "Bearer"
        and CatalogueKey.objects.filter(
            fingerprint=_fingerprint(given), ends_at__gt=timezone.now()
        ).exists()
    )


class Refused(Exception):
    """What was sent cannot be saved. The shop is as it was."""


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else str(value)
    return value.isoformat() if isinstance(value, date) else value


def _mark(content: dict[str, Any]) -> str:
    """The version a change starts from. The shop itself follows the cost of a supplied plan."""
    kept = {name: value for name, value in content.items() if name not in ("base", "status")}
    # What is newer than a file made earlier is left out while it is empty: that file has none.
    for name in ("official_price_image", "important_note"):
        if not kept.get(name):
            kept.pop(name, None)
    if "sections" in kept:
        kept["sections"] = [
            {n: v for n, v in section.items() if v or not n.startswith(("image_2", "image_3"))}
            for section in kept["sections"]
        ]
    if "plans" in kept:
        kept["plans"] = [
            {
                n: v
                for n, v in plan.items()
                if not (n == "cost_price" and plan["supplier_linked"])
                and not (n in (*Plan.TERMS, "official_price_usd") and v in ("", None))
            }
            for plan in kept["plans"]
        ]
    return hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest()[:16]


def _holds(now: Any, sent: Any) -> bool:
    """Whether the shop already has all that was sent, as when its first answer was lost."""
    if isinstance(sent, dict):
        return isinstance(now, dict) and all(
            _holds(now.get(name), value)
            for name, value in sent.items()
            if name not in ("base", "status")
        )
    if isinstance(sent, list):
        return (
            isinstance(now, list)
            and len(now) == len(sent)
            and all(_holds(*pair) for pair in zip(now, sent, strict=True))
        )
    return bool(now == sent)


def product_content(product: Product) -> dict[str, Any]:
    def files(row: models.Model, names: tuple[str, ...]) -> dict[str, str]:
        return {n: f"media:{f.name}" if (f := getattr(row, n)) else "" for n in names}

    def told(row: models.Model, names: tuple[str, ...]) -> dict[str, Any]:
        return {name: _plain(getattr(row, name)) for name in names}

    content = {
        "slug": product.slug,
        "status": product.status,
        "category": product.category.slug,
        "additional_categories": sorted(c.slug for c in product.additional_categories.all()),
        **files(product, tuple(PICTURES)),
        **told(product, PRODUCT),
        "plans": [
            told(plan, PLAN + Plan.TERMS) | {"supplier_linked": bool(plan.supplier_links.all())}
            for plan in product.plans.all()
        ],
        **{
            key: [told(row, names) | files(row, media) for row in getattr(product, key).all()]
            for key, (_model, names, media) in ROWS.items()
        },
    }
    return content | {"base": _mark(content)}


def category_content(category: Category) -> dict[str, Any]:
    content = {name: getattr(category, name) for name in CATEGORY}
    return content | {"base": _mark(content)}


def catalogue_content() -> dict[str, Any]:
    products = Product.objects.select_related("category").prefetch_related(
        "additional_categories", "plans__supplier_links", *ROWS
    )
    # Each row would carry its supplier's whole list and picture along: over 1 GB in all.
    offers = (
        SupplierItem.objects.filter(is_active=True)
        .select_related("supplier")
        .only(*OFFER, "supplier__key", "supplier__display_name")
    )
    return {
        "categories": [category_content(category) for category in Category.objects.all()],
        "products": [product_content(product) for product in products],
        "offers": [
            {"supplier": offer.supplier.display_name or offer.supplier.key}
            | {name: _plain(getattr(offer, name)) for name in OFFER}
            for offer in offers.order_by("supplier_id", "pk")
        ],
    }


def _list(sent: Any, what: str) -> list[Any]:
    if not isinstance(sent, list) or len(sent) > MAX_ROWS:
        raise Refused(f"{what}: a list of {MAX_ROWS} at most")
    return sent


def _fill(
    row: models.Model, values: dict[str, Any], names: tuple[str, ...], also: set[str]
) -> None:
    kind = row._meta.model_name
    if unknown := set(values) - set(names) - also:
        raise Refused(f"unknown in {kind}: {', '.join(sorted(unknown))}")
    for name in names:
        if name in values:
            field: Any = row._meta.get_field(name)
            value = values[name].strip() if isinstance(values[name], str) else values[name]
            try:
                # Its limits too, before anything writes a huge number out.
                value = field.clean(value, row)
            except ValidationError as error:
                raise Refused(f"{kind} {name}: {' '.join(error.messages)}") from error
            # The panel cannot show a day at the ends of the calendar, nor open the page to fix it.
            if isinstance(value, date) and not 2000 <= value.year <= 2100:
                raise Refused(f"{kind} {name}: a year from 2000 to 2100")
            setattr(row, name, value)


def save_file(slug: str, kind: str, data: bytes) -> str:
    """Put one picture or film of a product in the shop's media. Says how its page names it."""
    if kind not in FILES:
        raise Refused(f"a file is one of: {', '.join(FILES)}")
    model, name, folder = FILES[kind]
    field: Any = model._meta.get_field(name)
    # Named by its content, so sending it again stores nothing new.
    stem = f"{folder.format(slug=slug)}{slug}-{hashlib.sha256(data).hexdigest()[:16]}"
    content: ContentFile[bytes]
    if kind == "video":
        if data[4:8] != b"ftyp" or len(data) > MAX_FILM_BYTES:
            raise Refused("a film is an MP4 of 12 MB at most")
        path, content = f"{stem}.mp4", ContentFile(data)
    else:
        upload = ContentFile(data, name="picture")
        upload._committed = False  # type: ignore[attr-defined]
        validate_image_upload(upload)
        content, made = reencoded(io.BytesIO(data), field.max_side, webp=field.webp)
        path = f"{stem}{Path(made).suffix}"
    if len(path) > field.max_length:
        raise Refused("the product's slug is too long for the name of a file")
    if default_storage.exists(path) and default_storage.size(path) != content.size:
        default_storage.delete(path)  # A full disk cut it short.
    return f"media:{path if default_storage.exists(path) else default_storage.save(path, content)}"


def _known(ref: str, kind: str, own: set[str]) -> str:
    """The name in the shop's media of a file that a page names. `own` are the product's now."""
    path = ref.removeprefix("media:")
    right_kind = path.lower().endswith(".mp4") == (kind == "video")
    if not path or (path in own and right_kind):
        return path
    if (
        not right_kind
        or not ref.startswith("media:")
        or not STORED.fullmatch(path)
        or not path.startswith(FILES[kind][2].split("{")[0])
        or not default_storage.exists(path)
    ):
        raise Refused(f"the shop has no file {ref} for this")
    return path


def _as_panel(values: dict[str, Any]) -> dict[str, Any]:
    """Its note as the panel stores it: one paragraph."""
    note = values.get("important_note")
    if not isinstance(note, str):
        return values  # `_fill` says what is wrong with it.
    return values | {"important_note": " ".join(note.split())}


def _in_dollars(plan: dict[str, Any]) -> dict[str, Any]:
    """Its official price as the shop stores it, however the file writes it: 19.9 or "19.90"."""
    price = plan.get("official_price_usd")
    if price in (None, ""):
        return plan
    try:
        price = Plan._meta.get_field("official_price_usd").clean(str(price), None)
    except ValidationError:
        return plan  # `_fill` says what is wrong with it.
    return plan | {"official_price_usd": _plain(price.quantize(Decimal("0.01")))}


def _save_plans(product: Product, sent: list[dict[str, Any]]) -> list[int]:
    """Says which plans have another price now."""
    titles = [str(values["title"]).strip() for values in sent]
    if len(set(titles)) != len(titles):
        raise Refused("two plans have one title")
    stored = {plan.title: plan for plan in product.plans.prefetch_related("supplier_links")}
    if lost := stored.keys() - set(titles):
        raise Refused(f"rename or delete it in the panel first: the plan {', '.join(lost)}")
    repriced = []
    for order, (title, values) in enumerate(zip(titles, sent, strict=True)):
        plan = stored.get(title) or Plan(product=product)
        before = {name: _plain(getattr(plan, name)) for name in PLAN}
        linked = plan.pk is not None and bool(plan.supplier_links.all())
        kept = {name: v for name, v in values.items() if not (linked and name == "cost_price")}
        _fill(plan, kept, PLAN + Plan.TERMS, {"supplier_linked"})
        changed = {name for name in PLAN if _plain(getattr(plan, name)) != before[name]}
        # What the panel's form asks as well.
        if plan.sale_price is not None and plan.sale_price <= 0:
            raise Refused(f"the sale price has to be above zero: {plan.title}")
        if (plan.duration_days or 0) > MAX_PLAN_DAYS:
            raise Refused(f"a plan has {MAX_PLAN_DAYS} days at most: {plan.title}")
        if plan.promo_ends_at and plan.promo_ends_at <= timezone.now() and changed & PRICES:
            raise Refused(f"the end of the discount has passed: {plan.title}")
        plan.sort_order = order
        plan.requires_customer_input = plan.input_type in ("email", "username")
        plan.full_clean()
        if plan.pk is not None and changed & PRICES:
            repriced.append(plan.pk)
        plan.save()
    return repriced


def _whole_rows(key: str, sent: Any) -> list[dict[str, Any]]:
    """What a row leaves out is empty."""
    model, names, media = ROWS[key]
    empty = {name: cast(Any, model._meta.get_field(name)).get_default() for name in names}
    return [empty | dict.fromkeys(media, "") | row for row in _list(sent, key)]


def _save_rows(product: Product, key: str, sent: list[dict[str, Any]], own: set[str]) -> None:
    """The whole list. One that keeps its title or question stays the same row, which a form open
    in the panel knows by its id. Any other is a new one, or what somebody types into a section
    would land in another."""
    model, names, media = ROWS[key]

    def told(row: Any) -> list[Any]:
        return [str(getattr(row, name)) for name in (*names, *media)] + [row.sort_order]

    left: list[Any] = list(getattr(product, key).all())
    rows: list[Any] = []
    # Two sections of one kind are told apart by their titles.
    by = names[:2] if key == "sections" else names[:1]
    for values in sent:
        asked = [str(values[name]).strip() for name in by]
        same = [row for row in left if [getattr(row, name) for name in by] == asked]
        rows.append(same[0] if same else None)
        left = [row for row in left if row is not rows[-1]]
    for gone in left:
        gone.delete()
    for order, (found, values) in enumerate(zip(rows, sent, strict=True)):
        row: Any = found or model(product=product)
        was = told(row)
        _fill(row, values, names, set(media))
        for name in media:
            kind = "section" if name.startswith("image") else name
            setattr(row, name, _known(values[name], kind, own))
        row.sort_order = order
        if row.pk is None or told(row) != was:
            row.full_clean()
            row.save()


def _category(slug: str) -> Category:
    found = Category.objects.filter(slug=slug).first()
    if found is None:
        raise Refused(f"no category {slug}")
    return found


def save_product(content: dict[str, Any]) -> Product:
    """Save one draft as sent. The panel publishes it only after its page was opened again."""
    slug = content["slug"]
    allowed = {"slug", "base", "status", "category", "additional_categories", "plans", *PICTURES}
    if unknown := set(content) - allowed - set(PRODUCT) - set(ROWS):
        raise Refused(f"unknown in product: {', '.join(sorted(unknown))}")
    content = content | {key: _whole_rows(key, content[key]) for key in ROWS if key in content}
    content = _as_panel(content)
    for name in ("important_note", "refund_note"):
        # As Product.clean() leaves it, so that the same file fits a second time.
        if isinstance(content.get(name), str) and is_not_applicable(content[name]):
            content[name] = ""
    if "plans" in content:
        plans = _list(content["plans"], "plans")
        content["plans"] = [_as_panel(_in_dollars(plan)) for plan in plans]
    with transaction.atomic():
        product = Product.objects.select_for_update().filter(slug=slug).first()
        if product is None and not SLUG.fullmatch(slug):
            raise Refused("a slug has small Latin letters, digits and single dashes")
        ordered = Plan.objects.filter(product=product, orderitem__isnull=False).exists()
        if product and (product.status != Product.Status.DRAFT or ordered):
            raise Refused("customers know it: change it in the panel")
        now = product_content(product) if product else {"base": "new"}
        if product and _holds(now, content):
            return product
        if content.get("base") != now["base"]:
            raise Refused(f"its base is now {now['base']}: read it again")
        product = product or Product(slug=slug)
        rows = list(product.sections.all()) if product.pk else []
        files = [getattr(product, name) for name in PICTURES]
        files += [getattr(row, name) for row in rows for name in ROWS["sections"][2]]
        own = {str(file.name) for file in files if file}
        product.category = _category(content["category"])
        _fill(product, {n: v for n, v in content.items() if n in PRODUCT}, PRODUCT, set())
        for name, kind in PICTURES.items():
            if name in content:
                setattr(product, name, _known(content[name], kind, own))
        product.outside_saved_at = timezone.now()
        product.full_clean()
        product.save()
        if "additional_categories" in content:
            others = _list(content["additional_categories"], "additional_categories")
            product.additional_categories.set([_category(other) for other in others])
        if product.additional_categories.filter(pk=product.category_id).exists():
            raise Refused("the main category is among the additional ones")
        repriced = []
        if "plans" in content:
            repriced = _save_plans(product, content["plans"])
        for key in ROWS:
            if key in content:
                _save_rows(product, key, content[key], own)
        supplier_watch.settle_after_edit(product.pk, repriced=repriced)
    return Product.objects.get(pk=product.pk)


def save_categories(sent: list[dict[str, Any]]) -> None:
    with transaction.atomic():
        for values in _list(sent, "categories"):
            slug = values["slug"]
            category = Category.objects.select_for_update().filter(slug=slug).first()
            now = category_content(category) if category else {"base": "new"}
            if category and _holds(now, values):
                continue
            if values.get("base") != now["base"]:
                raise Refused(f"{slug}: its base is now {now['base']}: read it again")
            shown = Product.objects.exclude(status=Product.Status.DRAFT)
            if category and shown.in_category(category).exists():
                raise Refused(f"customers see the category {slug}: change it in the panel")
            category = category or Category()
            _fill(category, values, CATEGORY, {"base"})
            category.full_clean()
            category.save()


def _read(sent: str) -> Any:
    def refuse(number: str) -> None:
        raise ValueError(number)

    if "\0" in sent or "\\u0000" in sent:
        raise Refused("a text holds the character zero")
    return json.loads(sent, parse_constant=refuse)


@csrf_exempt  # No cookie counts here, only the key.
@never_cache
def catalogue_view(request: HttpRequest, slug: str | None = None) -> HttpResponse:
    if not _has_key(request):
        raise Http404
    if slug is None and request.method == "GET":
        return JsonResponse(catalogue_content())
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"] if slug is None else ["POST"])
    try:
        if slug is not None and (file := request.FILES.get("file")):
            return JsonResponse({"file": save_file(slug, request.POST["kind"], file.read())})
        sent = _read(request.POST["content"])
        if slug is None:
            save_categories(sent)
            log.info("The catalogue's key saved categories.")
            return JsonResponse({"categories": [*map(category_content, Category.objects.all())]})
        if sent["slug"] != slug:
            raise Refused("the address and the content name two products")
        product = save_product(sent)
    except Refused as refused:
        return JsonResponse({"refused": refused.args[0]}, status=409)
    except ValidationError as error:
        fields = error.message_dict if hasattr(error, "error_dict") else {"file": error.messages}
        told = [f"{name}: {' '.join(messages)}" for name, messages in fields.items()]
        return JsonResponse({"refused": " | ".join(told)}, status=409)
    except IntegrityError:
        return JsonResponse({"refused": "saved twice at one moment: read it again"}, status=409)
    except KeyError as missing:
        return JsonResponse({"refused": f"missing: {missing.args[0]}"}, status=400)
    except (
        TypeError,
        ValueError,
        AttributeError,
        OverflowError,
        RecursionError,
        DataError,
    ):
        log.warning("The catalogue's key sent what is not in the format.", exc_info=True)
        return JsonResponse({"refused": "not in the format"}, status=400)
    log.info("The catalogue's key saved the product %s.", product.slug)
    return JsonResponse(
        {"product": product_content(product), "before_publishing": product.publish_problems()}
    )
