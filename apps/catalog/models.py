"""The catalog: what is on the shelf, at what price, and what its page says.

Flat tables. A Category is a shelf; a Product is a thing on it; a Plan is one
way to buy that thing («۱ ماهه», «۳ ماهه») with its own price; a ProductSpec is
one row of the product's fact table. The page's prose is ProductSection rows,
each of a fixed kind with a template of its own, and its questions are
ProductQuestion rows. No category tree and no JSON specs — both were considered
and cut (ADR-0014): a few dozen products do not need a hierarchy, and a spec you
cannot query or edit in admin is not worth storing.

Money is toman, whole units, as a DecimalField with no decimal places: there is
no fractional toman, and Decimal keeps every arithmetic exact all the way to the
order snapshot. The same definition is used by every money column in the project.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Callable, Collection, Iterator, Mapping
from copy import copy
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any, ClassVar, cast

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import TrigramWordSimilarity
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.core.files.base import ContentFile
from django.core.validators import (
    MaxLengthValidator,
    RegexValidator,
    URLValidator,
    validate_slug,
)
from django.db import models, transaction
from django.db.models import Count, F, Q
from django.db.models.expressions import CombinedExpression
from django.db.models.fields.files import FieldFile, ImageFieldFile
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import Truncator, slugify
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from PIL import Image, ImageOps

from apps.catalog.search import normalize_for_search
from apps.core.content import PLACEHOLDER
from apps.core.formatting import panel_join, to_panel_digits, to_persian_digits

# How close a misspelling has to be before the shop offers it as the answer.
# Measured against every seeded product: real misspellings of a product name
# score 0.5 and up, and the highest any unrelated word reaches is well under
# this. Raise it if a search starts answering the wrong question.
FUZZY_THRESHOLD = 0.45

# A Persian or Arabic letter. A name with one has no Latin slug to give.
_PERSIAN = re.compile(r"[\u0600-\u06ff]")

# What the product page tells the buyer never to type into this site
# (catalog/_activation_answer.html), so no plan may ask for it. Matched on the
# label as normalize_for_search folds it, so «كد‌تأیید» arrives as «کد تایید».
# Persian words match inside a word, Latin ones only whole: «otp» is in «SpotPlayer».
ASKS_FOR_A_SECRET = re.compile(
    r"رمز|پا?سورد|گذر ?واژه|کد ورود|کد تا[یئ]ید|کد یک ?بار ?مصرف|\b(?:passwords?|otp)\b"
)

# A time-sensitive product's claims must have been checked this recently to publish.
FACTS_FRESH_DAYS = 7

# The stance of a product the Iran question never arises for. It claims nothing
# the provider says, so it needs no source and the page prints nothing about Iran.
NOT_APPLICABLE = normalize_for_search("موضوعیت ندارد")


def is_not_applicable(text: str) -> bool:
    return normalize_for_search(text).rstrip(".") == NOT_APPLICABLE


# Ten years. A longer one is a price typed in the wrong box, and its end date may not even exist.
MAX_PLAN_DAYS = 3660

# The fields whose change re-dates a plan's price confirmation.
PRICE_FIELDS = ("cost_price", "sale_price", "min_profit", "promo_price")

# Uploads are redrawn by Pillow before they are stored, so the file on disk is a
# new encoding with no metadata, and the original never reaches MEDIA_ROOT,
# which the proxy serves as it is. SVG is not on the list: it can carry script.
# "MPO" is Pillow's name for a phone's JPEG with a second picture inside; the first is kept.
IMAGE_SUFFIXES = {"PNG": ".png", "JPEG": ".jpg", "MPO": ".jpg", "WEBP": ".webp"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# Decoding is what costs memory, at four bytes a pixel: 25 megapixels is a
# phone photo with room to spare, and 100 MB of RAM at most.
MAX_UPLOAD_PIXELS = 25_000_000


def MoneyField(**kwargs: Any) -> models.DecimalField:  # noqa: N802 — reads as a type
    """Toman, whole units. One definition so every money column agrees."""
    return models.DecimalField(max_digits=12, decimal_places=0, **kwargs)


def latin_slug(name: str) -> str:
    """The slug a name gives on its own, or "" when it is not a Latin name.

    Slugs are Latin: a Persian slug is percent-encoded into a line of
    %D8%A7 wherever the address is pasted.
    """
    return "" if _PERSIAN.search(name) else slugify(name)


def slug_for_save(name: str) -> str:
    """latin_slug, for a save with no slug given. An empty slug reverses to no
    page, and one category with it broke the header on every page."""
    if slug := latin_slug(name):
        return slug
    raise ValueError(f"{name!r} gives no Latin slug; set the slug explicitly")


def check_slug_is_latin(row: Category | Product) -> None:
    """A new or changed slug must be Latin.

    The field still accepts a Persian slug saved before slugs were Latin, and
    such a slug stays until someone changes it: rewriting it moves an address
    that links already point at, and refusing it made the row unsaveable.
    """
    if not row.slug:
        return  # the field's own "required", or clean() fills it
    try:
        validate_slug(row.slug)
    except ValidationError as error:
        manager = type(row)._default_manager
        if row.pk is None or not manager.filter(pk=row.pk, slug=row.slug).exists():
            raise ValidationError({"slug": error.error_list}) from None


def check_seo_title(row: Category | Product) -> None:
    """base.html adds « | PremShop» to every title, so the field never holds it."""
    if "premshop" in row.seo_title.casefold():
        raise ValidationError(
            {"seo_title": _("نام فروشگاه را ننویسید. سایت خودش آن را به آخر عنوان اضافه می‌کند.")}
        )


def check_no_typed_discount(row: Product | Plan, *fields: str) -> None:
    """A discount is worked out from the plan's own prices and printed beside them.
    Typed into the text it outlives the offer and can contradict that figure."""
    refused = {
        field: _("تخفیف را اینجا ننویسید. سایت خودش درصد آن را از قیمت تخفیفی پلن حساب می‌کند.")
        for field in fields
        if any(mark in normalize_for_search(getattr(row, field)) for mark in ("٪", "%", "تخفیف"))
    }
    if refused:
        raise ValidationError(refused)


def collect(errors: dict[str, list[Any]], check: Callable[..., None], *args: Any) -> None:
    """Run a check that raises field-keyed errors and keep them, so a form's
    clean() can name every wrong field in one pass instead of one per save."""
    try:
        check(*args)
    except ValidationError as error:
        for field, found in error.error_dict.items():
            errors.setdefault(field, []).extend(found)


def validate_image_upload(file: Any, *, max_bytes: int = MAX_UPLOAD_BYTES) -> None:
    """PNG, JPEG or WebP, judged by what Pillow reads rather than by the name.

    A file already stored is left alone. Every seeded logo is an SVG, and this
    runs on each save of the product form: refusing it would lock the form.
    """
    if getattr(file, "_committed", True):
        return
    if file.size > max_bytes:
        if max_bytes == MAX_UPLOAD_BYTES:
            raise ValidationError(_("حداکثر حجم تصویر ۵ مگابایت است."))
        raise ValidationError(
            _("حجم تصویر نباید از %(size)s مگابایت بیشتر باشد."),
            params={"size": to_panel_digits(max_bytes // 1024**2)},
        )
    try:
        with Image.open(file) as image:
            kind, (width, height) = image.format, image.size
            if kind in IMAGE_SUFFIXES and width * height <= MAX_UPLOAD_PIXELS:
                # The header alone passes a file cut off in transit, or one whose
                # orientation note is damaged, which then failed in pre_save as a
                # server error.
                image.load()
                ImageOps.exif_transpose(image)
    except OSError, SyntaxError, ValueError, Image.DecompressionBombError:
        kind, width, height = None, 0, 0
    finally:
        file.seek(0)
    if kind not in IMAGE_SUFFIXES:
        raise ValidationError(_("این فایل PNG،\u200f JPEG یا WebP نیست، یا خراب است."))
    if width * height > MAX_UPLOAD_PIXELS:
        raise ValidationError(
            _("این تصویر خیلی بزرگ است. تصویری کوچک‌تر از ۲۵ مگاپیکسل انتخاب کنید.")
        )


def oriented_image(file: Any) -> tuple[Image.Image, str, bytes | None]:
    file.seek(0)
    with Image.open(file) as source:
        kind = source.format or ""
        profile = source.info.get("icc_profile")
        # Turned by its EXIF orientation first, or a phone photo lies on its side.
        return ImageOps.exif_transpose(source), kind, profile


def reencoded(file: Any, max_side: int, *, webp: bool = False) -> tuple[ContentFile[bytes], str]:
    """The upload redrawn to fit `max_side`, with only its colour profile."""
    image, kind, profile = oriented_image(file)
    see_through = image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info
    # Before it is made smaller: Pillow drops pixels of a picture with a palette, not blends them.
    image = image.convert("RGBA" if see_through and kind != "JPEG" else "RGB")
    image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    image.info = {}
    extra = {"icc_profile": profile} if profile else {}
    out = BytesIO()
    if webp:
        kind = "WEBP"
    if kind == "PNG":
        image.save(out, "PNG", optimize=True, **extra)
    elif kind == "WEBP":
        image.save(out, "WEBP", quality=85, method=6, **extra)
    else:
        image.save(out, "JPEG", quality=85, optimize=True, progressive=True, **extra)
    return ContentFile(out.getvalue()), secrets.token_hex(8) + IMAGE_SUFFIXES[kind]


_AVATAR_MIME_BY_SUFFIX: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
}


def encode_private_avatar(file: Any, *, max_side: int = 256) -> tuple[bytes, str, str]:
    """Validate and re-encode an uploaded avatar into private DB-ready bytes, mime, and sha256."""
    size = getattr(file, "size", None)
    if size is not None and size > MAX_UPLOAD_BYTES:
        raise ValidationError(_("حداکثر حجم تصویر ۵ مگابایت است."))
    try:
        file.seek(0)
        with Image.open(file) as image:
            kind, (width, height) = image.format, image.size
            if kind in IMAGE_SUFFIXES and width * height <= MAX_UPLOAD_PIXELS:
                image.load()
                ImageOps.exif_transpose(image)
    except OSError, SyntaxError, ValueError, Image.DecompressionBombError:
        kind, width, height = None, 0, 0
    finally:
        file.seek(0)
    if kind not in IMAGE_SUFFIXES:
        raise ValidationError(_("این فایل PNG،\u200f JPEG یا WebP نیست، یا خراب است."))
    if width * height > MAX_UPLOAD_PIXELS:
        raise ValidationError(
            _("این تصویر خیلی بزرگ است. تصویری کوچک‌تر از ۲۵ مگاپیکسل انتخاب کنید.")
        )
    content_file, generated_name = reencoded(file, max_side)
    raw_bytes = content_file.read()
    suffix = Path(generated_name).suffix.lower()
    mime = _AVATAR_MIME_BY_SUFFIX.get(suffix, "image/jpeg")
    return raw_bytes, mime, hashlib.sha256(raw_bytes).hexdigest()


class ReencodedImageField(models.ImageField):
    """An ImageField whose upload is stored only as `reencoded` made it."""

    default_validators = [validate_image_upload]

    def __init__(self, *args: Any, max_side: int = 1600, webp: bool = False, **kwargs: Any) -> None:
        self.max_side = max_side
        self.webp = webp
        super().__init__(*args, **kwargs)

    def deconstruct(self) -> Any:
        name, path, args, kwargs = super().deconstruct()
        kwargs["max_side"] = self.max_side
        if self.webp:
            kwargs["webp"] = True
        return name, path, args, kwargs

    def formfield(self, **kwargs: Any) -> Any:
        field: Any = super().formfield(**kwargs)
        field.widget.attrs["accept"] = "image/png,image/jpeg,image/webp"
        return field

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        file = getattr(model_instance, self.attname)
        if file and not file._committed:
            file.file, file.name = reencoded(file, self.max_side, webp=self.webp)
        return super().pre_save(model_instance, add)


TELEGRAM_PREFIX = "https://t.me/"


def card_tag_list(value: str) -> list[str]:
    """The tags an operator wrote, split on a Persian or a Latin comma."""
    return [tag for tag in (part.strip() for part in re.split("[،,]", value)) if tag]


def validate_card_tags(value: str) -> None:
    tags = card_tag_list(value)
    if len(tags) > 3:
        raise ValidationError(_("تا ۳ برچسب می‌توانید بنویسید."))
    if any(len(tag) > 20 for tag in tags):
        raise ValidationError(_("هر برچسب را تا ۲۰ کاراکتر بنویسید."))


def validate_banner_target(value: str) -> None:
    shop_path = value.startswith("/") and not value.startswith("//")
    telegram_link = value.startswith(TELEGRAM_PREFIX)
    if (
        not (shop_path or telegram_link)
        or not url_has_allowed_host_and_scheme(value, allowed_hosts={"t.me"}, require_https=True)
        or "\\" in value
        or any(ord(character) < 33 or ord(character) == 127 for character in value)
    ):
        raise ValidationError(
            _(
                "لینک باید با %(shop)s شروع شود (صفحه‌ای از فروشگاه) یا با %(telegram)s "
                "(لینک تلگرام)."
            ),
            params={"shop": "\u2066/\u2069", "telegram": f"\u2066{TELEGRAM_PREFIX}\u2069"},
        )


class BannerImageField(models.ImageField):
    def __init__(self, *args: Any, width: int, height: int, kib: int, **kwargs: Any) -> None:
        self.width = width
        self.height = height
        self.kib = kib
        super().__init__(*args, **kwargs)

    def deconstruct(self) -> Any:
        name, path, args, kwargs = super().deconstruct()
        kwargs.update(width=self.width, height=self.height, kib=self.kib)
        return name, path, args, kwargs

    def formfield(self, **kwargs: Any) -> Any:
        field: Any = super().formfield(**kwargs)
        field.widget.attrs["accept"] = "image/png,image/jpeg,image/webp"
        return field

    def clean(self, value: Any, model_instance: models.Model | None) -> Any:
        file = super().clean(value, model_instance)
        self.prepare(file)
        return file

    def pre_save(self, model_instance: models.Model, add: bool) -> Any:
        self.prepare(getattr(model_instance, self.attname))
        return super().pre_save(model_instance, add)

    def prepare(self, file: Any) -> None:
        if not file or file._committed or getattr(file, "_banner_prepared", False):
            return
        validate_image_upload(file, max_bytes=3 * 1024**2)
        image = oriented_image(file)[0]
        # Smaller art would be stretched across the slot and look blurred.
        if image.width < self.width or image.width * self.height != image.height * self.width:
            raise ValidationError(
                _("تصویری دست‌کم %(width)s در %(height)s پیکسل و با همین نسبت بارگذاری کنید."),
                params={
                    "width": to_panel_digits(self.width),
                    "height": to_panel_digits(self.height),
                },
            )
        image.thumbnail((self.width, self.height), Image.Resampling.LANCZOS)
        image = image.convert(
            "RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB"
        )
        image.info.clear()
        for quality in (85, 75, 65, 55):
            out = BytesIO()
            image.save(out, "WEBP", quality=quality, method=6)
            if out.tell() <= self.kib * 1024:
                file.file = ContentFile(out.getvalue())
                file.name = secrets.token_hex(16) + ".webp"
                file._banner_prepared = True
                return
        raise ValidationError(
            _(
                "این تصویر بعد از فشرده شدن هم از %(size)s کیلوبایت بیشتر است. تصویر "
                "ساده‌تری انتخاب کنید."
            ),
            params={"size": to_panel_digits(self.kib)},
        )


class Banner(models.Model):
    class Placement(models.TextChoices):
        TOP = "top", _("زیر بخش اول صفحه")
        MID = "mid", _("میان دسته‌بندی‌ها")

    class Tone(models.TextChoices):
        COBALT = "cobalt", _("آبی پرم‌شاپ")
        EMERALD = "emerald", _("سبز زمردی")
        BERRY = "berry", _("زرشکی")
        PLUM = "plum", _("بنفش")
        GRAPHITE = "graphite", _("ذغالی")
        AMBER = "amber", _("نارنجی")

    label = models.CharField(_("متن بنر"), max_length=100)
    label_highlight = models.CharField(
        _("کلمه‌های رنگی"),
        max_length=100,
        blank=True,
        help_text=_("عیناً از متن بنر کپی کنید."),
    )
    subtitle = models.CharField(
        _("زیرتیتر"),
        max_length=140,
        blank=True,
        default="",
        help_text=_("توضیح کوتاه زیر تیتر؛ اگر خالی بماند نمایش داده نمی‌شود."),
    )
    action_label = models.CharField(
        _("متن دکمه"),
        max_length=50,
        blank=True,
        help_text=_("اگر خالی بماند، بنر دکمه ندارد."),
    )
    placement = models.CharField(
        _("جایگاه نمایش"),
        max_length=12,
        choices=Placement.choices,
        default=Placement.TOP,
    )
    tone = models.CharField(
        _("رنگ‌بندی"),
        max_length=16,
        choices=Tone.choices,
        default=Tone.COBALT,
    )
    image_alt = models.CharField(
        _("متن جایگزین تصویر"),
        max_length=180,
        blank=True,
        help_text=_("اگر تصویر چیزی به متن بنر اضافه می‌کند، آن را اینجا بنویسید."),
    )
    target = models.CharField(_("لینک بنر"), max_length=500, validators=[validate_banner_target])
    phone_image = BannerImageField(
        _("تصویر گوشی"),
        width=800,
        height=400,
        kib=120,
        upload_to="banners/",
        help_text=_("پیام بنر را در کادر متن بنویسید، نه روی تصویر."),
    )
    desktop_image = BannerImageField(
        _("تصویر دسکتاپ"), width=1600, height=400, kib=200, upload_to="banners/"
    )
    starts_at = models.DateTimeField(_("شروع نمایش"), help_text=_("به وقت تهران"))
    ends_at = models.DateTimeField(_("پایان نمایش"), help_text=_("به وقت تهران"))

    class Meta:
        ordering = ["-starts_at", "-pk"]
        verbose_name = _("بنر")
        verbose_name_plural = _("بنرها")
        constraints = [
            models.CheckConstraint(
                condition=Q(ends_at__gt=F("starts_at")), name="banner_ends_after_start"
            )
        ]

    def __str__(self) -> str:
        return self.label

    def clean(self) -> None:
        super().clean()
        errors = {}
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            errors["ends_at"] = _("پایان نمایش باید بعد از شروع آن باشد.")
        if self.label_highlight not in self.label:
            errors["label_highlight"] = _("این کلمه‌ها در متن بنر نیست.")
        if errors:
            raise ValidationError(errors)

    def label_parts(self) -> tuple[str, str, str]:
        """The label split around its coloured words, where they first appear."""
        if not self.label_highlight:
            return self.label, "", ""
        return self.label.partition(self.label_highlight)

    @property
    def links_to_telegram(self) -> bool:
        return self.target.startswith(TELEGRAM_PREFIX)

    @classmethod
    def scheduled(cls, at: datetime) -> models.QuerySet[Banner]:
        return cls.objects.filter(starts_at__lte=at, ends_at__gt=at)

    @classmethod
    def active(cls) -> Banner | None:
        return cls.scheduled(timezone.now()).filter(placement=cls.Placement.TOP).first()

    @classmethod
    def active_by_placement(cls) -> dict[str, Banner]:
        """Newest active banner per placement, in one query."""
        active: dict[str, Banner] = {}
        for banner in cls.scheduled(timezone.now()):
            active.setdefault(banner.placement, banner)
        return active


def validate_source_lines(text: str) -> None:
    """One http(s) address per line; blank lines are allowed."""
    check = URLValidator(schemes=["http", "https"])
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip():
            try:
                check(line.strip())
            except ValidationError:
                raise ValidationError(
                    _("سطر %(line)s نشانی کامل نیست، مثل https://openai.com/chatgpt/pricing"),
                    params={"line": to_panel_digits(number)},
                ) from None


class ChecksNameTheirField:
    """File each CHECK's message under the field it is about.

    A CheckConstraint names no field, so Django reports its violation above
    the form. Unfold's stacked inline prints nothing there, and a promotion
    above the price came back as an English banner with nothing below it to
    correct.
    """

    CHECK_FIELDS: ClassVar[dict[str, str]] = {}

    def validate_constraints(self, exclude: Collection[str] | None = None) -> None:
        errors: dict[str, list[ValidationError]] = {}
        for constraint in self._meta.constraints:  # type: ignore[attr-defined]
            try:
                constraint.validate(type(self), self, exclude=exclude)
            except ValidationError as error:
                field = self.CHECK_FIELDS.get(constraint.name, NON_FIELD_ERRORS)
                errors.setdefault(field, []).append(error)
        if errors:
            raise ValidationError(errors)


class Category(models.Model):
    class Icon(models.TextChoices):
        GRID = "grid", _("شبکه")
        PLAY = "play", _("پخش ویدئو")
        MUSIC = "music", _("نت موسیقی")
        FRAME = "frame", _("قاب تصویر")
        AI = "ai", _("جرقه")
        CODE = "code", _("کد")
        GAME = "game", _("دسته‌ی بازی")
        GIFT = "gift", _("هدیه")

    class Tone(models.TextChoices):
        GRAPHITE = "graphite", _("زغالی")
        BERRY = "berry", _("زرشکی")
        PLUM = "plum", _("بنفش")
        TEAL = "teal", _("آبی نفتی")
        COBALT = "cobalt", _("لاجوردی")
        OLIVE = "olive", _("زیتونی")
        FOREST = "forest", _("سبز تیره")

    class Art(models.TextChoices):
        GENERIC = "generic", _("نشان دسته‌بندی")
        CINEMA = "cinema", _("پخش فیلم")
        HEADPHONES = "headphones", _("هدفون")
        STUDIO = "studio", _("میز تدوین")
        ROBOT = "robot", _("ربات")
        TERMINAL = "terminal", _("ترمینال")
        CONTROLLER = "controller", _("دسته‌ی بازی")
        PRESENT = "present", _("جعبه‌ی هدیه")

    icon = models.CharField(_("آیکون"), max_length=12, choices=Icon, default=Icon.GRID)
    tone = models.CharField(_("رنگ"), max_length=12, choices=Tone, default=Tone.GRAPHITE)
    art = models.CharField(_("طرح"), max_length=12, choices=Art, default=Art.GENERIC)
    taxonomy_rollback = models.JSONField(default=dict, editable=False)

    name = models.CharField(_("نام"), max_length=100)
    # allow_unicode for the slugs saved before slugs were Latin; a new or
    # changed slug is held to Latin by clean() (check_slug_is_latin).
    slug = models.SlugField(
        _("نامک"),
        max_length=100,
        unique=True,
        allow_unicode=True,
        help_text=_("بخش آخر نشانی با حروف لاتین، مثل «ai»."),
    )
    description = models.CharField(
        _("توضیح کوتاه"),
        max_length=300,
        blank=True,
        default="",
    )
    # Kept, out of the form, until the restricted-Markdown `intro` that 0020
    # converted it into has been live a while: reversing 0020 needs it intact.
    intro_html = models.TextField(
        _("متن معرفی"),
        blank=True,
        default="",
        help_text=_("برچسب HTML اجرا نمی‌شود و همان‌طور که نوشته شده دیده می‌شود."),
    )
    # Markdown through apps.core.richtext with no heading level free: the
    # introduction sits directly under the page's h1.
    intro = models.TextField(
        _("متن معرفی"),
        blank=True,
        default="",
        help_text=_(
            "Markdown ساده: پاراگراف، **پررنگ**، پیوند و فهرست. تیتر به متن ساده تبدیل می‌شود."
        ),
    )
    seo_title = models.CharField(
        _("عنوان سئو"),
        max_length=70,
        blank=True,
        default="",
    )
    seo_description = models.CharField(
        _("توضیح سئو"),
        max_length=160,
        blank=True,
        default="",
    )
    sort_order = models.SmallIntegerField(
        _("ترتیب نمایش"), default=0, help_text=_("عدد کمتر، اولویت بیشتر")
    )

    class Meta:
        verbose_name = _("دسته‌بندی")
        verbose_name_plural = _("دسته‌بندی‌ها")
        ordering = ["sort_order", "name"]

    def __str__(self) -> str:
        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self.slug:
            self.slug = slug_for_save(self.name)
        fields = kwargs.get("update_fields")
        renamed = (
            self.pk is not None
            and (fields is None or "name" in fields)
            and not Category.objects.filter(pk=self.pk, name=self.name).exists()
        )
        with transaction.atomic():
            super().save(*args, **kwargs)
            if renamed:
                for product in self.products.all():
                    product.save(update_fields=["search_text"])

    def clean(self) -> None:
        errors: dict[str, list[Any]] = {}
        collect(errors, check_slug_is_latin, self)
        collect(errors, check_seo_title, self)
        if errors:
            raise ValidationError(errors)

    @property
    def art_template(self) -> str:
        art = self.art if self.art in self.Art.values else self.Art.GENERIC
        return f"storefront/category-art/{art}.html"


def category_product_count(*, public_only: bool = False) -> CombinedExpression:
    main = Q(products__status=Product.Status.ACTIVE) if public_only else None
    additional = Q(additional_products__isnull=False) & ~Q(additional_products__category_id=F("pk"))
    if public_only:
        additional &= Q(additional_products__status=Product.Status.ACTIVE)
    return Count("products", filter=main, distinct=True) + Count(
        "additional_products", filter=additional, distinct=True
    )


def validate_warranty(value: str) -> None:
    if value not in Product.Warranty.values and not Product.Warranty.fixed_days(value):
        raise ValidationError(_("تعداد روز گارانتی را بنویسید، از ۱ تا ۳۶۶۰."), code="warranty")


class ProductQuerySet(models.QuerySet["Product"]):
    def in_category(self, category: Category) -> ProductQuerySet:
        return self.filter(Q(category=category) | Q(additional_categories=category)).distinct()

    def public(self) -> ProductQuerySet:
        """Products for sale, used by listings and purchase validation."""
        return self.filter(status=Product.Status.ACTIVE)

    def public_pages(self) -> Iterator[Product]:
        """Yield public pages; an unavailable product's content must be complete."""
        for product in (
            self.filter(status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE])
            .select_related("category")
            .prefetch_related("plans", "specs", "sections", "questions")
        ):
            if product.is_public or not product.page_problems():
                yield product

    def search(self, query: str) -> ProductQuerySet:
        """Exact first, then close enough.

        The first pass matches on the normalised column, so an Arabic-keyboard
        «كلاود» finds «کلاود», and matches each word separately, so word order
        and an extra word do not decide the answer — «جیپت چت» and «چت جیپت
        پلاس» are the same question. What a word can mean is widened by
        `aliases`, the operator's list of spellings a customer might type.

        That list can never be finished, which is the whole reason for the
        second pass. «چت جیپت» was on it and «چت جپت» was not, so one real
        spelling of ChatGPT found the product and the other found nothing —
        and no amount of character folding turns one transliteration into
        another. A trigram compares the shapes of the letters instead of the
        words, so a missing ی, a doubled letter or a swapped pair still
        matches. It runs only when the exact pass finds nothing: fuzzy results
        for a query that had a real answer would be noise, and a miss is the
        only moment where a near-match is better than an empty page.

        0.45 is measured, not guessed — see
        `test_the_fuzzy_threshold_separates_real_spellings_from_noise`."""
        needle = normalize_for_search(query)
        if not needle:
            return self.none()
        # search_text holds only the main category's name, so a word may also be a
        # whole word of a category that lists the product as an additional one.
        # Whole words only: «وی» never matches inside «برنامه‌نویسی».
        names = {c.pk: normalize_for_search(c.name).split() for c in Category.objects.only("name")}
        members = Product.additional_categories.through.objects
        matches = self
        # Bounded: a 100-character query is already capped by the view, and no
        # real search needs more than a handful of words to be precise.
        for word in needle.split()[:8]:
            condition = Q(search_text__contains=word)
            listed = [pk for pk, words in names.items() if word in words]
            if listed:
                condition |= Q(pk__in=members.filter(category__in=listed).values("product_id"))
            matches = matches.filter(condition)
        if matches.exists():
            return matches
        return (
            self.filter(search_text__trigram_word_similar=needle)
            .annotate(closeness=TrigramWordSimilarity(needle, "search_text"))
            .filter(closeness__gte=FUZZY_THRESHOLD)
            .order_by("-closeness", "name")
        )


class Product(ChecksNameTheirField, models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", _("پیش‌نویس")
        ACTIVE = "active", _("منتشرشده")
        UNAVAILABLE = "unavailable", _("ناموجود")

    class DeliveryType(models.TextChoices):
        READY_ACCOUNT = "ready_account", _("اکانت آماده")
        ON_CUSTOMER_ACCOUNT = "on_customer_account", _("فعال‌سازی روی اکانت شخصی")
        CODE_LICENSE = "code_license", _("کد لایسنس")
        GIFT_CARD = "gift_card", _("کد گیفت کارت")

    class Warranty(models.TextChoices):
        """One of these, or `days_<n>` for the n days after delivery."""

        NONE = "none", _("بدون گارانتی")
        FULL_PERIOD = "full_period", _("تا پایان دوره")

        @classmethod
        def fixed_days(cls, value: str | None) -> int:
            found = re.fullmatch(r"days_([1-9][0-9]{0,3})", value or "")
            days = int(found[1]) if found else 0
            return days if days <= MAX_PLAN_DAYS else 0

        @classmethod
        def text(cls, value: str | None, *, renewal: bool = False) -> str:
            """As a customer and the panel read it. A renewal counts from its own first day."""
            if days := cls.fixed_days(value):
                said = (
                    gettext("تا %(days)s روز پس از شروع دوره‌ی جدید")
                    if renewal
                    else gettext("تا %(days)s روز پس از تحویل")
                )
                return said % {"days": to_panel_digits(days)}
            return str(dict(cls.choices).get(value or "", ""))

    CHECK_FIELDS: ClassVar[dict[str, str]] = {
        "product_delivery_hours_1_to_48": "delivery_hours",
        "product_status_valid": "status",
    }
    # What a visitor reads of this row, and so where a placeholder must not be.
    PAGE_TEXT: ClassVar[tuple[str, ...]] = (
        "name",
        "short_description",
        "card_tags",
        "usage_notes",
        "refund_note",
        "important_note",
        "delivery_note",
        "seo_title",
        "seo_description",
    )

    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="products",
        verbose_name=_("دسته‌بندی اصلی"),
    )
    additional_categories = models.ManyToManyField(
        Category,
        related_name="additional_products",
        blank=True,
        verbose_name=_("دسته‌بندی‌های دیگر"),
    )
    name = models.CharField(_("نام"), max_length=150)
    # Optional on the form: a Latin name gives its own (see clean()). Unicode
    # is allowed only for the slugs saved before slugs were Latin, as on
    # Category.slug.
    slug = models.SlugField(
        _("نامک"),
        max_length=150,
        unique=True,
        blank=True,
        allow_unicode=True,
        help_text=_(
            "در نشانی صفحه می‌آید و لاتین است، مثل «chatgpt-plus». "
            "خالی بماند تا از نام لاتین ساخته شود."
        ),
    )
    # Plain text, never Markdown: with no seo_description it is the meta description.
    # It sits under the name beside the logo, so it is held to one short sentence.
    short_description = models.CharField(
        _("جمع‌بندی یک‌خطی"),
        max_length=300,
        blank=True,
        default="",
        validators=[MaxLengthValidator(90, _("تا ۹۰ کاراکتر می‌توانید بنویسید."))],
        help_text=_("یک جمله: محصول برای خریدار چه می‌کند و به کار چه کسی می‌آید."),
    )
    # The card's own words, never the description cut short: a card is scanned, not read.
    card_tags = models.CharField(
        _("برچسب‌های کارت"),
        max_length=100,
        blank=True,
        default="",
        validators=[validate_card_tags],
        help_text=_("تا ۳ برچسب کوتاه برای کارت محصول. برچسب‌ها را با «،» از هم جدا کنید."),
    )
    # Off the form and off the page: 0020 moved it into a «متن آزاد» section.
    # The column stays until that migration no longer needs reversing.
    full_description = models.TextField(
        _("توضیح کامل"),
        blank=True,
        default="",
    )
    image = ReencodedImageField(
        _("تصویر"),
        upload_to="products/",
        null=True,
        blank=True,
        # Shown at 96 px or less, and the home page shows one for every product.
        max_side=256,
        webp=True,
        help_text=_(
            "لوگوی محصول، PNG،\u200f JPEG یا WebP. مربع، با حاشیه‌ی شفاف. سایت آن را در اندازه‌ی ثابت نشان می‌دهد."
        ),
    )
    # The maker's own price page. Shown from a plan's official price, never without one.
    official_price_image = ReencodedImageField(
        _("عکس قیمت رسمی"), upload_to="official-prices/", null=True, blank=True, webp=True
    )
    brand_colour = models.CharField(
        _("رنگ برند"),
        max_length=7,
        blank=True,
        default="",
        validators=[RegexValidator(r"\A#[0-9a-fA-F]{6}\Z", _("رنگ را مانند #10a37f وارد کنید."))],
        help_text=_("مثل ‎#10a37f‎. خالی یعنی رنگ خنثی."),
    )
    delivery_type = models.CharField(
        _("نوع تحویل"),
        max_length=24,
        choices=DeliveryType.choices,
    )
    # Search-only, never rendered: the spellings a customer actually types. A
    # Persian shopper writes «چت جیپت» for ChatGPT, and no amount of character
    # folding turns one transliteration into another — only this list does.
    aliases = models.TextField(
        _("نام‌های دیگر"),
        blank=True,
        default="",
        help_text=_("شکل‌هایی که مشتری ممکن است بنویسد، با ویرگول: چت جی‌پی‌تی، چت جیپت، gpt"),
    )
    warranty = models.CharField(
        _("گارانتی"),
        max_length=24,
        validators=[validate_warranty],
        default=Warranty.NONE,
    )
    delivery_hours = models.SmallIntegerField(
        _("مهلت تحویل (ساعت)"),
        default=24,
        help_text=_(
            "از ۱ تا ۴۸ ساعت. قول ما به مشتری است و تغییرش فقط سفارش‌های بعدی را عوض می‌کند."
        ),
    )
    delivery_note = models.CharField(
        _("متن دلخواه مهلت"),
        max_length=120,
        blank=True,
        default="",
        help_text=_("جایگزین «تحویل تا … ساعت» در سایت. مهلت تحویل عوض نمی‌شود."),
    )
    # Claimed, never assumed. Renewal depends on the upstream provider and on
    # the operator being able to get the same account back, so an untouched
    # product says nothing rather than promising something it cannot keep —
    # and the page prints this only when it is true. The FAQ answers «تمدید
    # چطوریه؟» with "when the product says so", which is only honest while the
    # default is off.
    renewable = models.BooleanField(
        _("قابل تمدید"),
        default=False,
        help_text=_(
            "صفحه‌ی محصول تمدید همین اکانت با قیمت روز را وعده می‌دهد. فقط اگر شدنی است، تیک بزنید."
        ),
    )
    delivery_template = models.TextField(
        _("قالب تحویل"),
        blank=True,
        default="",
        help_text=_("یادداشت داخلی کنار فرم تحویل."),
    )
    # Restricted Markdown with no heading level free: it is printed inside
    # «پیش از خرید», under that section's own h2. Required to publish, so no
    # product goes live without the operator having said what applies to it.
    usage_notes = models.TextField(
        _("نکات استفاده"),
        blank=True,
        default="",
        help_text=_(
            "هر نکته در یک سطر که با - شروع می‌شود. اگر نکته‌ای نیست، بنویسید «موضوعیت ندارد»."
        ),
    )
    # A fact the page prints from its own field. The sections never repeat it,
    # so two parts of one page cannot disagree.
    refund_note = models.CharField(
        _("استثنای بازگشت وجه"),
        max_length=300,
        blank=True,
        default="",
        help_text=_("فقط تفاوت با شرایط بازگشت وجه فروشگاه، در یک جمله."),
    )
    # What a buyer must know before paying.
    important_note = models.CharField(
        _("نکته‌ی مهم پیش از خرید"),
        max_length=300,
        blank=True,
        default="",
        db_default="",
    )
    sources = models.TextField(
        _("منبع‌ها"),
        blank=True,
        default="",
        validators=[validate_source_lines],
        help_text=_("لینک منابع رسمی، هر کدام در یک سطر. فقط در پنل."),
    )
    facts_checked_on = models.DateField(
        _("آخرین بررسی"),
        null=True,
        blank=True,
        help_text=_("تاریخ آخرین بررسی صحت اطلاعات محصول"),
    )
    time_sensitive = models.BooleanField(
        _("حساس به زمان"),
        default=False,
        help_text=_(
            "برای محصول با امکانات یا قیمت متغیر. پیش از انتشار، بررسی در ۷ روز اخیر لازم است."
        ),
    )
    status = models.CharField(
        _("وضعیت"),
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        help_text=_("محصول منتشرشده در فهرست فروشگاه دیده می‌شود."),
    )
    # Maintained on save, never edited by hand. See search.py for what it folds.
    search_text = models.TextField(editable=False, blank=True, default="")
    seo_title = models.CharField(
        _("عنوان سئو"),
        max_length=70,
        blank=True,
        default="",
    )
    seo_description = models.CharField(
        _("توضیح سئو"),
        max_length=160,
        blank=True,
        default="",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # When the catalogue's key saved it (ADR-0041), until its page is saved in the panel.
    outside_saved_at = models.DateTimeField(null=True, blank=True, editable=False)

    objects: ClassVar[ProductQuerySet] = ProductQuerySet.as_manager()  # type: ignore[assignment]

    class Meta:
        verbose_name = _("محصول")
        verbose_name_plural = _("محصولات")
        ordering = ["name"]
        # Serves the trigram fallback in `search()`. It does nothing at a
        # dozen rows and everything at a thousand; declared here so the model
        # and the migration state agree about it existing.
        indexes = [
            GinIndex(
                fields=["search_text"],
                opclasses=["gin_trgm_ops"],
                name="product_search_text_trgm",
            )
        ]
        constraints = [
            # Keep the database limit and the shared delivery promise together.
            models.CheckConstraint(
                condition=Q(delivery_hours__gte=1) & Q(delivery_hours__lte=48),
                name="product_delivery_hours_1_to_48",
                violation_error_message=_("مهلت تحویل باید بین ۱ تا ۴۸ ساعت باشد."),
            ),
            # `choices=` binds only the admin form; the database binds everything.
            models.CheckConstraint(
                condition=Q(status__in=["draft", "active", "unavailable"]),
                name="product_status_valid",
                violation_error_message=_("وضعیت محصول معتبر نیست."),
            ),
        ]

    def __str__(self) -> str:
        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self.slug:
            self.slug = slug_for_save(self.name)
        fields = kwargs.get("update_fields")
        if fields is None or set(fields) & {
            "name",
            "short_description",
            "aliases",
            "category",
            "category_id",
            "search_text",
        }:
            source = self
            if fields is not None:
                source = Product.objects.get(pk=self.pk)
                for field in ("name", "short_description", "aliases", "category_id"):
                    if field in fields or (field == "category_id" and "category" in fields):
                        setattr(source, field, getattr(self, field))
            category_name = Category.objects.values_list("name", flat=True).get(
                pk=source.category_id
            )
            self.search_text = normalize_for_search(
                f"{source.name} {source.short_description} {source.aliases} {category_name}"
            )
            if fields is not None:
                kwargs["update_fields"] = {*fields, "search_text"}
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        return reverse("product", args=[self.slug])

    def clean(self) -> None:
        errors: dict[str, list[Any]] = {}
        # Without a name there is nothing to say about its spelling.
        if not self.slug and self.name:
            self.slug = latin_slug(self.name)
            if not self.slug:
                errors["slug"] = [
                    _("نام محصول لاتین نیست، پس نامک را خودتان بنویسید، مثل «chatgpt-plus».")
                ]
        # The panel asks for this phrase in the notes on use. In these two it would be shown.
        for name in ("important_note", "refund_note"):
            if is_not_applicable(getattr(self, name)):
                setattr(self, name, "")
        collect(errors, check_slug_is_latin, self)
        collect(errors, check_seo_title, self)
        collect(errors, check_no_typed_discount, self, "name", "seo_title", "seo_description")
        if self.facts_checked_on and self.facts_checked_on > timezone.localdate():
            errors.setdefault("facts_checked_on", []).append(
                _("تاریخ بررسی نمی‌تواند بعد از امروز باشد.")
            )
        if self.outside_saved_at and self.status != self.Status.DRAFT:
            errors[NON_FIELD_ERRORS] = [
                _(
                    "از وقتی این صفحه را باز کرده‌اید، این محصول از بیرون پنل عوض شده است. "
                    "با وضعیت «پیش‌نویس» ذخیره کنید، صفحه را دوباره باز کنید و بعد منتشر کنید."
                )
            ]
        # The product form's half of the publishing rule: this row's own fields.
        # The rows under it are checked by the admin's inline formsets, because
        # Django validates this form before those. A product already live is
        # held to the placeholders only, so a fact that went stale on it does
        # not lock every other edit.
        if self.status == self.Status.ACTIVE:
            refused: dict[str, list[str]] = {}
            live = self.is_live_in_db()
            if not live:
                for field, message in self.fact_problems().items():
                    refused.setdefault(field, []).append(message)
            for field, message in placeholders_in(self):
                refused.setdefault(field, []).append(message)
            if refused:
                why = (
                    gettext(
                        "این محصول روی سایت است و متنش هنوز جای خالی دارد. جاهای "
                        "خالی را پر کنید و دوباره ذخیره کنید."
                    )
                    if live
                    else gettext(
                        "محصول منتشر نشد، چون هنوز کامل نیست. قسمت‌های مشخص‌شده را "
                        "کامل کنید، یا فعلاً آن را «پیش‌نویس» ذخیره کنید."
                    )
                )
                refused.setdefault("status", []).append(why)
                for field, messages in refused.items():
                    errors.setdefault(field, []).extend(messages)
        if errors:
            raise ValidationError(errors)

    @property
    def plans_shown(self) -> list[Plan]:
        """The plans its page lists, sold out or not. One the operator has switched off is left
        out: a plan that was sold is never deleted, and would say «فعلاً ناموجود» for good."""
        plans = list(self.plans.all())
        return [plan for plan in plans if plan.is_available] or plans

    def is_live_in_db(self) -> bool:
        """Whether the stored row is published, whatever this instance now says."""
        return (
            self.pk is not None
            and Product.objects.filter(pk=self.pk, status=self.Status.ACTIVE).exists()
        )

    @property
    def usage_notes_shown(self) -> str:
        """The notes as the page prints them: nothing where none apply."""
        if is_not_applicable(self.usage_notes):
            return ""
        return self.usage_notes.strip()

    @property
    def facts_are_fresh(self) -> bool:
        cutoff = timezone.localdate() - timedelta(days=FACTS_FRESH_DAYS)
        return self.facts_checked_on is not None and self.facts_checked_on >= cutoff

    def fact_problems(self) -> dict[str, str]:
        """What publishing needs from this row's own fields, by the field to fix."""
        problems: dict[str, str] = {}
        if self.delivery_type not in self.DeliveryType.values:
            problems["delivery_type"] = gettext("نوع تحویل را انتخاب کنید.")
        if not self.short_description.strip():
            problems["short_description"] = gettext("جمع‌بندی یک‌خطی خالی است.")
        if not re.search(
            "[اءؤئبپتثجچحخدذرزژسشصضطظعغفقکگلمنوهی]", normalize_for_search(self.aliases)
        ):
            problems["aliases"] = gettext("حداقل یک نام فارسی برای جستجو بنویسید.")
        if not self.usage_notes.strip():
            problems["usage_notes"] = gettext(
                "نکات استفاده را بنویسید. اگر نکته‌ای ندارد، بنویسید «موضوعیت ندارد»."
            )
        if self.time_sensitive and not self.facts_are_fresh:
            problems["facts_checked_on"] = gettext(
                "اطلاعات این محصول زود عوض می‌شود و در ۷ روز اخیر بررسی نشده است. "
                "دوباره بررسی کنید و تاریخش را بنویسید."
            )
        return problems

    def publish_problems(self) -> list[str]:
        """Every reason this product may not go live, in Persian; empty when it may."""
        return [message for _row, _field, message in self.publish_findings()]

    def page_problems(self) -> list[str]:
        """Why nobody may see this product's page once it is «ناموجود»; empty when they may.

        The publishing rule but for a plan on sale: links to the page outlive its last plan."""
        return [message for _row, field, message in self.publish_findings() if field != "plans"]

    def publish_findings(self) -> list[tuple[models.Model, str, str]]:
        """Each reason with the row and the field that fixes it, so the form can link there.

        The rows under it are read as stored, which is what the bulk action and
        the steps on the product form need. The form itself asks the same
        questions of what the operator submitted: `clean()` above for this row,
        the admin's inline formsets for the rows under it. A missing plan belongs
        to no field, so it names the relation, «plans».
        """
        found: list[tuple[models.Model, str, str]] = [
            (self, field, message) for field, message in self.fact_problems().items()
        ]
        if not any(plan.is_available for plan in self.plans.all()):
            found.append((self, "plans", str(NO_AVAILABLE_PLAN)))
        # Checkout refuses a plan whose activation details nobody decided.
        found += [
            (plan, "input_type", unreviewed_input(plan))
            for plan in self.plans.all()
            if plan.lacks_input_decision
        ]
        rows: list[models.Model] = [
            self,
            *self.specs.all(),
            *self.plans.all(),
            *self.sections.all(),
            *self.questions.all(),
        ]
        found += [(row, field, message) for row in rows for field, message in placeholders_in(row)]
        return found

    @property
    def delivery_display(self) -> str:
        """The one phrase the shop uses to say when a product arrives.

        `delivery_hours` stays a number because it is the operator's real
        deadline — the panel counts down from it, and a CHECK keeps it inside
        the hours every page promises. But a number cannot say "slower this
        week because the gateway is flaky", so an optional note replaces the
        *display* and nothing else.
        """
        if self.delivery_note:
            return self.delivery_note
        return f"تا {to_persian_digits(self.delivery_hours)} ساعت"

    @property
    def card_tag_list(self) -> list[str]:
        return card_tag_list(self.card_tags)

    @property
    def delivery_type_label(self) -> str:
        kinds = self.DeliveryType
        accounts = {kinds.READY_ACCOUNT, kinds.ON_CUSTOMER_ACCOUNT}
        return "اکانت" if self.delivery_type in accounts else "نوع تحویل"

    def get_warranty_display(self) -> str:
        return self.Warranty.text(self.warranty)

    @property
    def warranty_answer(self) -> str:
        """The warranty beside its own label."""
        return "ندارد" if self.warranty == self.Warranty.NONE else self.get_warranty_display()

    @property
    def warranty_badge(self) -> str:
        """The warranty where it stands alone."""
        if self.warranty == self.Warranty.NONE:
            return "بدون گارانتی"
        if days := self.Warranty.fixed_days(self.warranty):
            return f"گارانتی {to_persian_digits(days)} روزه"
        return f"گارانتی {self.get_warranty_display()}"

    @property
    def shared_delivery_sentence(self) -> str:
        """The delivery time of every plan on the page. Empty where they differ."""
        said = {plan.terms.delivery_sentence for plan in self.plans_shown}
        return said.pop() if len(said) == 1 else "" if said else self.delivery_sentence

    @property
    def card_terms(self) -> Product:
        """The terms beside the price a card shows, which is its cheapest plan's."""
        plan = self.cheapest_plan
        return plan.terms if plan else self

    @property
    def delivery_sentence(self) -> str:
        """The same fact where it stands alone, on a badge or under the buy box.

        A note is the operator's own sentence, so nothing can be prefixed to it:
        «تحویل» in front of «به‌علت مشکلات پرداخت…» reads as a typo. The default
        carries its own word instead, and the note is printed exactly as written.
        """
        return self.delivery_note or f"تحویل تا {to_persian_digits(self.delivery_hours)} ساعت"

    @property
    def is_public(self) -> bool:
        return self.status == self.Status.ACTIVE

    def available_plans(self) -> list[Plan]:
        """Iterates plans.all() so a prefetch is honoured — a card grid of thirty
        products must not become thirty queries."""
        return [plan for plan in self.plans.all() if plan.is_in_stock]

    @property
    def cheapest_plan(self) -> Plan | None:
        plans = self.available_plans()
        return min(plans, key=lambda plan: plan.effective_price) if plans else None

    @property
    def card_colour(self) -> str:
        return (
            self.brand_colour if re.fullmatch(r"#[0-9a-fA-F]{6}", self.brand_colour) else "#737373"
        )

    @property
    def discounted_plans(self) -> list[Plan]:
        return sorted(
            (plan for plan in self.available_plans() if plan.promotion_is_active),
            key=lambda plan: plan.discount_percent,
            reverse=True,
        )


NO_AVAILABLE_PLAN = _("برای انتشار، حداقل یک پلن باید «در حال فروش» باشد.")


def unreviewed_input(plan: Plan) -> str:
    """What stops a plan from being sold: checkout refuses one nobody decided the details of."""
    return gettext("نوع اطلاعات فعال‌سازی پلن «%(plan)s» را مشخص کنید.") % {
        "plan": f"\u2068{plan.title}\u2069"
    }


def placeholders_in(row: models.Model) -> list[tuple[str, str]]:
    """(field, message) for each field in `row.PAGE_TEXT` that still holds a placeholder.

    The message names the row and the field, and quotes the placeholder, so it
    reads the same under the field on the form and in a list for the bulk action.
    """
    where = ""
    if not isinstance(row, Product):
        # Isolated, like Plan.__str__: a Latin title would otherwise pull the
        # Persian around it out of order.
        names = {"kind": row._meta.verbose_name, "row": f"\u2068{row}\u2069"}
        where = gettext("در %(kind)s «%(row)s»، ") % names
    found = []
    for name in row.PAGE_TEXT:  # type: ignore[attr-defined]
        if match := PLACEHOLDER.search(getattr(row, name)):
            message = gettext("%(where)s%(field)s هنوز جای خالی «%(marker)s» دارد.") % {
                "where": where,
                "field": cast(models.Field, row._meta.get_field(name)).verbose_name,
                "marker": Truncator(match.group(0)).chars(60),
            }
            found.append((name, message))
    return found


class PageRow(models.Model):
    """A row its product's page prints: on a live product it holds no placeholder.

    Asked in clean(), so every form that saves a row asks it, the plan's own
    form in the panel included. On the product form a row's product is the
    form's instance, carrying the status as submitted.
    """

    class Meta:
        abstract = True

    def clean(self) -> None:
        super().clean()
        product = getattr(self, "product", None)
        if product is None or product.status != Product.Status.ACTIVE:
            return
        refused: dict[str, list[str]] = {}
        for field, message in placeholders_in(self):
            refused.setdefault(field, []).append(message)
        if refused:
            raise ValidationError(refused)


class ProductSpec(PageRow):
    """One fact about one product, written by the operator.

    This is deliberately free text rather than a column per fact. Whether an
    account is shared and with how many people, how many devices it allows,
    which region it is locked to, any condition particular to one product —
    none of these is true of every product, and a column that is blank on
    most rows is a column the form asks about anyway. The same reasoning
    removed `Product.region` in 0003.

    `is_key` is what makes that workable: a row marked key is printed beside
    the title where a buyer scans, instead of only in the table further down.
    So the operator decides both the fact and its weight.
    """

    PAGE_TEXT: ClassVar[tuple[str, ...]] = ("title", "value")

    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="specs", verbose_name=_("محصول")
    )
    title = models.CharField(_("عنوان"), max_length=100)
    value = models.CharField(_("مقدار"), max_length=255)
    is_key = models.BooleanField(
        _("مهم"),
        default=False,
        help_text=_("این مشخصه بالای صفحه‌ی محصول و کنار نام آن دیده می‌شود."),
    )
    sort_order = models.SmallIntegerField(
        _("ترتیب نمایش"), default=0, help_text=_("عدد کمتر، اولویت بیشتر")
    )

    class Meta:
        verbose_name = _("مشخصه")
        verbose_name_plural = _("مشخصات")
        ordering = ["sort_order", "id"]

    def __str__(self) -> str:
        return f"{self.title}: {self.value}"


class Plan(ChecksNameTheirField, PageRow):
    class InputType(models.TextChoices):
        UNREVIEWED = "unreviewed", _("مشخص‌نشده")
        NONE = "none", _("بدون نیاز به اطلاعات")
        EMAIL = "email", _("ایمیل")
        USERNAME = "username", _("نام کاربری")

    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="plans", verbose_name=_("محصول")
    )
    title = models.CharField(_("عنوان"), max_length=100)
    duration_days = models.IntegerField(
        _("مدت (روز)"),
        null=True,
        blank=True,
        help_text=_("خالی = بدون تاریخ پایان، مثل گیفت کارت یا لایسنس دائمی."),
    )  # null: never expires
    cost_price = MoneyField(
        verbose_name=_("قیمت تأمین"),
        help_text=_("فقط در پنل، برای محاسبه‌ی سود فروش."),
    )  # operator-only; snapshotted at order time
    sale_price = MoneyField(verbose_name=_("قیمت فروش"))
    # Operator-only. A cost that leaves less raises the sale price (ADR-0040).
    min_profit = MoneyField(verbose_name=_("حداقل سود"), null=True, blank=True)
    # Bought from whoever asks the least and has it, instead of in the operator's order.
    buys_cheapest = models.BooleanField(
        _("خرید از ارزان‌ترین"), default=False, db_default=False, editable=False
    )
    # The plan's own cost, while `cost_price` is that of a supplier that only stands in for another
    # or has run out. The plan goes back to it when neither is so.
    cost_before_stopgap = MoneyField(
        verbose_name=_("قیمت تأمین پیش از جایگزین"), null=True, blank=True, editable=False
    )
    promo_price = MoneyField(
        verbose_name=_("قیمت تخفیفی (تومان)"),
        null=True,
        blank=True,
        help_text=_("باید از قیمت فروش کمتر باشد."),
    )
    # What the maker asks for this same length. No price of ours: it is only shown beside it, so
    # it is not in PRICE_FIELDS (`pricing.official_toman`).
    official_price_usd = models.DecimalField(
        _("قیمت رسمی (دلار)"),
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
    )
    promo_starts_at = models.DateTimeField(
        _("شروع تخفیف"),
        null=True,
        blank=True,
        help_text=_("خالی = شروع فوری"),
    )
    promo_ends_at = models.DateTimeField(
        _("پایان تخفیف"),
        null=True,
        blank=True,
        help_text=_("خالی = بدون پایان. با تاریخ پایان، سایت شمارش معکوس نشان می‌دهد."),
    )
    stock_quantity = models.PositiveIntegerField(
        _("موجودی"),
        null=True,
        blank=True,
        help_text=_(
            "خالی = نامحدود. با هر سفارش کم و با لغو پیش از پرداخت یا لغو خودکار زیاد می‌شود."
        ),
    )
    # What the supplier in use has left for new orders: null where no supplier sets a limit, 0
    # where none can deliver this plan, or only at a loss. catalog.supplier_watch writes it and
    # checkout takes from it; the count above and the switch below stay the operator's.
    supplier_stock = models.PositiveSmallIntegerField(
        _("موجودی تأمین‌کننده"), null=True, blank=True, editable=False
    )
    is_available = models.BooleanField(
        _("موجود"),
        default=True,
        help_text=_("با برداشتن تیک، فروش این پلن متوقف می‌شود."),
    )  # soft delete: sold plans are never removed
    # Default 1, so a quantity control appears only where the operator has
    # said it makes sense. Most of this shop is subscriptions activated on one
    # person's account, where "how many" is not a question the buyer has — and
    # a stepper on every product invites an order nobody can deliver. Gift
    # cards are the case that wants it.
    max_quantity = models.PositiveSmallIntegerField(
        _("حداکثر تعداد در هر سفارش"),
        default=1,
        help_text=_("از ۱ تا ۱۰. با ۱، صفحه‌ی محصول انتخاب تعداد ندارد."),
    )
    input_type = models.CharField(
        _("نوع اطلاعات فعال‌سازی"),
        max_length=12,
        choices=InputType.choices,
        default=InputType.UNREVIEWED,
        help_text=_("تا نوع اطلاعات و نیاز به تلگرام را مشخص نکنید، این پلن سفارش نمی‌گیرد."),
    )
    telegram_required = models.BooleanField(
        _("نیاز به تلگرام برای فعال‌سازی"),
        null=True,
        blank=True,
        choices=[(None, _("مشخص‌نشده")), (True, _("لازم است")), (False, _("لازم نیست"))],
        help_text=_(
            "با «لازم است»، پس از پرداخت از مشتری اطلاعات خواسته می‌شود و مهلت تحویل تا دریافتش"
            " شروع نمی‌شود."
        ),
    )
    requires_customer_input = models.BooleanField(
        _("نیاز به اطلاعات فعال‌سازی"),
        default=False,
        help_text=_("برای فعال‌سازی چیزی از مشتری لازم است؟"),
    )
    customer_input_label = models.CharField(
        _("چه چیزی از مشتری بپرسیم؟"),
        max_length=200,
        blank=True,
        default="",
        help_text=_(
            "در جمله‌ی «برای فعال‌سازی، … را از شما می‌خواهیم» می‌نشیند، مثل «ایمیل اکانت Spotify»."
        ),
    )
    supplier_url = models.URLField(
        _("لینک تأمین‌کننده"),
        blank=True,
        default="",
        help_text=_("فقط در پنل، برای تهیه‌ی محصول."),
    )
    sort_order = models.SmallIntegerField(
        _("ترتیب نمایش"), default=0, help_text=_("عدد کمتر، اولویت بیشتر")
    )
    # When someone last stood behind this price: set by any change to a price
    # and by the panel's «قیمت‌ها را امروز بررسی کردم» for its review filters.
    price_confirmed_at = models.DateTimeField(
        _("بررسی قیمت"), null=True, blank=True, editable=False
    )
    # What this plan promises otherwise than its product does. Empty follows the product, so an
    # answer that is changed there reaches every plan that has none of its own (`terms`).
    delivery_type = models.CharField(
        _("نوع تحویل"),
        max_length=24,
        choices=Product.DeliveryType.choices,
        blank=True,
        default="",
    )
    delivery_hours = models.SmallIntegerField(_("مهلت تحویل (ساعت)"), null=True, blank=True)
    warranty = models.CharField(
        _("گارانتی"), max_length=24, validators=[validate_warranty], blank=True, default=""
    )
    renewable = models.BooleanField(_("قابل تمدید"), null=True, blank=True)
    delivery_note = models.CharField(_("متن دلخواه مهلت"), max_length=120, blank=True, default="")
    refund_note = models.CharField(_("استثنای بازگشت وجه"), max_length=300, blank=True, default="")
    important_note = models.CharField(
        _("نکته‌ی مهم پیش از خرید"), max_length=300, blank=True, default="", db_default=""
    )
    usage_notes = models.TextField(_("نکات استفاده"), blank=True, default="")
    delivery_template = models.TextField(_("قالب تحویل"), blank=True, default="")
    # The terms of the supplier the plan is sold from now (`PlanSupplierLink.terms`), written with
    # that supplier's cost and stock.
    supplier_terms = models.JSONField(default=dict, db_default={}, blank=True, editable=False)

    TERMS: ClassVar[tuple[str, ...]] = (
        "delivery_type",
        "delivery_hours",
        "warranty",
        "renewable",
        "delivery_note",
        "refund_note",
        "important_note",
        "usage_notes",
        "delivery_template",
    )
    # What a supplier may change of them. Another kind of delivery is another thing to buy, with
    # other details to ask for, and a renewal outlives the supplier in use: those stay the plan's.
    SUPPLIER_TERMS: ClassVar[tuple[str, ...]] = (
        "warranty",
        "delivery_hours",
        "delivery_note",
        "refund_note",
        "important_note",
        "usage_notes",
        "delivery_template",
    )
    PAGE_TEXT: ClassVar[tuple[str, ...]] = (
        "title",
        "customer_input_label",
        "delivery_note",
        "refund_note",
        "important_note",
        "usage_notes",
    )
    # The field the operator would change to satisfy each CHECK.
    CHECK_FIELDS: ClassVar[dict[str, str]] = {
        "plan_promo_price_below_sale_price": "promo_price",
        "plan_promo_window_starts_before_it_ends": "promo_starts_at",
        "plan_prices_not_negative": "sale_price",
        "plan_min_profit_not_negative": "min_profit",
        "plan_duration_positive_or_unlimited": "duration_days",
        "plan_max_quantity_1_to_10": "max_quantity",
        "plan_customer_input_is_one_per_order": "max_quantity",
        "plan_stock_not_negative": "stock_quantity",
        "plan_input_type_known": "input_type",
        "plan_reviewed_input_consistent": "input_type",
        "plan_delivery_hours_1_to_48": "delivery_hours",
        "plan_official_price_positive": "official_price_usd",
    }

    class Meta:
        verbose_name = _("پلن")
        verbose_name_plural = _("پلن‌ها و قیمت‌ها")
        ordering = ["sort_order", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(input_type__in=["unreviewed", "none", "email", "username"]),
                name="plan_input_type_known",
                violation_error_message=_("نوع اطلاعات فعال‌سازی معتبر نیست."),
            ),
            models.CheckConstraint(
                condition=Q(input_type="unreviewed")
                | (
                    Q(telegram_required__isnull=False)
                    & (
                        Q(input_type="none", requires_customer_input=False)
                        | Q(input_type__in=["email", "username"], requires_customer_input=True)
                    )
                ),
                name="plan_reviewed_input_consistent",
                violation_error_message=_("نوع اطلاعات فعال‌سازی و نیاز به تلگرام را بررسی کنید."),
            ),
            # A promotion is a lower price or it is nothing. Zero, negative, or
            # at-or-above the list price is refused by the database itself, so
            # no admin form, shell or import can put the shop in a state where
            # the struck-through "old" price is lower than the "new" one.
            models.CheckConstraint(
                condition=Q(promo_price__isnull=True)
                | (Q(promo_price__gt=0) & Q(promo_price__lt=F("sale_price"))),
                name="plan_promo_price_below_sale_price",
                violation_error_message=_(
                    "قیمت تخفیفی باید بیشتر از صفر و کمتر از قیمت فروش باشد."
                ),
            ),
            models.CheckConstraint(
                condition=Q(promo_starts_at__isnull=True)
                | Q(promo_ends_at__isnull=True)
                | Q(promo_starts_at__lt=F("promo_ends_at")),
                name="plan_promo_window_starts_before_it_ends",
                violation_error_message=_("شروع تخفیف باید قبل از پایان آن باشد."),
            ),
            # Zero stays allowed by `plan_prices_not_negative` (`>= 0`); checkout
            # separately refuses a zero-total order.
            models.CheckConstraint(
                condition=Q(cost_price__gte=0) & Q(sale_price__gte=0),
                name="plan_prices_not_negative",
                violation_error_message=_("قیمت خرید و قیمت فروش نمی‌توانند منفی باشند."),
            ),
            models.CheckConstraint(
                condition=Q(min_profit__isnull=True) | Q(min_profit__gte=0),
                name="plan_min_profit_not_negative",
                violation_error_message=_("حداقل سود نمی‌تواند منفی باشد."),
            ),
            # NULL means the plan never expires; zero or less would date the expiry
            # on or before delivery, and the renewal reminder would fire at once.
            models.CheckConstraint(
                condition=Q(duration_days__isnull=True) | Q(duration_days__gt=0),
                name="plan_duration_positive_or_unlimited",
                violation_error_message=_(
                    "مدت پلن را دست‌کم یک روز وارد کنید یا برای اشتراک بدون پایان خالی بگذارید."
                ),
            ),
            models.CheckConstraint(
                condition=Q(max_quantity__gte=1) & Q(max_quantity__lte=10),
                name="plan_max_quantity_1_to_10",
                violation_error_message=_("حداکثر تعداد باید بین ۱ تا ۱۰ باشد."),
            ),
            models.CheckConstraint(
                condition=Q(stock_quantity__isnull=True) | Q(stock_quantity__gte=0),
                name="plan_stock_not_negative",
                violation_error_message=_("موجودی نمی‌تواند منفی باشد."),
            ),
            # One input per credential. A plan that needs the customer's own
            # account details cannot be ordered twice on one line: there is
            # one box to type the email into, so a quantity of two would mean
            # two deliveries to one address with no way to say so. The buy box
            # has always enforced this in JavaScript; here it cannot be got
            # around by the admin, a shell or an import.
            models.CheckConstraint(
                condition=Q(requires_customer_input=False) | Q(max_quantity=1),
                name="plan_customer_input_is_one_per_order",
                violation_error_message=_(
                    "از پلنی که اطلاعات مشتری می‌خواهد، در هر سفارش فقط یکی می‌شود خرید."
                ),
            ),
            models.CheckConstraint(
                condition=Q(delivery_hours__isnull=True)
                | (Q(delivery_hours__gte=1) & Q(delivery_hours__lte=48)),
                name="plan_delivery_hours_1_to_48",
                violation_error_message=_("مهلت تحویل باید بین ۱ تا ۴۸ ساعت باشد."),
            ),
            models.CheckConstraint(
                condition=Q(official_price_usd__isnull=True) | Q(official_price_usd__gt=0),
                name="plan_official_price_positive",
                violation_error_message=_("قیمت رسمی باید بیشتر از صفر باشد."),
            ),
        ]

    def __str__(self) -> str:
        # «Claude Pro، ۱ ماهه», the order every page of the panel names a plan in. The
        # product's name is isolated: beside Persian the bidi algorithm moves a Latin name,
        # and the two halves of the line change places.
        return panel_join((f"\u2068{self.product}\u2069", self.title))

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        from apps.catalog.pricing import with_least_profit
        from apps.catalog.supplier_watch import lasting_cost

        if self.pk and self.stock_quantity is not None:
            Plan.objects.select_for_update().get(pk=self.pk)
        fields = kwargs.get("update_fields")
        if self.input_type != self.InputType.UNREVIEWED and (
            fields is None or set(fields) & {"input_type", "requires_customer_input"}
        ):
            self.requires_customer_input = self.input_type in (
                self.InputType.EMAIL,
                self.InputType.USERNAME,
            )
            if fields is not None:
                fields = {*fields, "requires_customer_input"}
                kwargs["update_fields"] = fields
        # A price someone has just typed is a price someone has just checked.
        if (fields is None or set(fields) & set(PRICE_FIELDS)) and (new := self._new_prices()):
            self.price_confirmed_at = timezone.now()
            typed = new if fields is None else new & set(fields)
            written = {"price_confirmed_at"}
            if "cost_price" in typed:
                self.cost_before_stopgap = None
                written.add("cost_before_stopgap")
            if self.min_profit is not None:
                written.add("sale_price")
                if (cost := lasting_cost(self)) is not None:
                    self.sale_price = with_least_profit(self, self.sale_price, cost)
            if fields is not None:
                kwargs["update_fields"] = {*fields, *written}
        super().save(*args, **kwargs)

    def clean(self) -> None:
        super().clean()
        check_no_typed_discount(self, "title")
        errors = {}
        if (
            self.pk
            and self.product_id
            and Plan.objects.filter(pk=self.pk, orderitem__isnull=False)
            .exclude(product_id=self.product_id)
            .exists()
        ):
            errors["product"] = _("از این پلن سفارش ثبت شده، برای همین محصولش عوض نمی‌شود.")
        if self.input_type != self.InputType.UNREVIEWED:
            self.requires_customer_input = self.input_type in (
                self.InputType.EMAIL,
                self.InputType.USERNAME,
            )
            if self.telegram_required is None:
                errors["telegram_required"] = _("نیاز به تلگرام را مشخص کنید.")
            if self.requires_customer_input and self.max_quantity != 1:
                errors["max_quantity"] = _(
                    "این پلن اطلاعات فعال‌سازی می‌خواهد، برای همین در هر سفارش فقط "
                    "یک عدد می‌شود خرید. حداکثر تعداد را ۱ بگذارید."
                )
        # Whatever the product's status: a draft's label is what goes live.
        if ASKS_FOR_A_SECRET.search(normalize_for_search(self.customer_input_label)):
            errors["customer_input_label"] = _(
                "رمز اکانت یا کدی را که سرویس می‌فرستد از مشتری نخواهید. خود سایت به "
                "مشتری می‌گوید این‌ها را ننویسد."
            )
        if errors:
            raise ValidationError(errors)

    @property
    def own_terms(self) -> dict[str, Any]:
        """The terms given to this plan alone, by their fields."""
        values = {name: getattr(self, name) for name in self.TERMS}
        return {name: value for name, value in values.items() if value not in ("", None)}

    @property
    def terms(self) -> Product:
        """Its product with this plan's own terms in place, and over them those of the supplier it
        is sold from: what is promised to whoever buys it.

        Every reader of a term asks here. The answer is for reading and is never saved."""
        return self.terms_from(self.supplier_terms)

    def terms_from(self, supplier_terms: Mapping[str, Any]) -> Product:
        """`terms` while the plan is sold from a supplier with these."""
        own: dict[str, Any] = {}
        for layer in (self.own_terms, supplier_terms):
            if "delivery_hours" in layer:
                # The sentence under it stands in for other hours.
                own["delivery_note"] = ""
            own |= layer
        days = Product.Warranty.fixed_days(own.get("warranty", self.product.warranty))
        if self.duration_days and days > self.duration_days:
            # It ends with the subscription (orders/status.py), so that is what is promised.
            own["warranty"] = Product.Warranty.FULL_PERIOD
        if not own:
            return self.product
        terms = copy(self.product)
        for name, value in own.items():
            is_none = isinstance(value, str) and is_not_applicable(value)
            setattr(terms, name, "" if is_none and name != "usage_notes" else value)
        return terms

    def get_warranty_display(self) -> str:
        return Product.Warranty.text(self.warranty)

    @property
    def is_renewable(self) -> bool:
        """`terms.renewable` without the other terms, for lists that load only a few columns."""
        return self.product.renewable if self.renewable is None else self.renewable

    @property
    def lacks_input_decision(self) -> bool:
        """On sale, but nobody has said what the customer hands over for it."""
        return self.is_available and self.input_type == self.InputType.UNREVIEWED

    def validate_input_configuration(self) -> None:
        if (
            self.input_type
            not in (self.InputType.NONE, self.InputType.EMAIL, self.InputType.USERNAME)
            or type(self.telegram_required) is not bool
            or self.requires_customer_input != (self.input_type != self.InputType.NONE)
            or ASKS_FOR_A_SECRET.search(normalize_for_search(self.customer_input_label))
        ):
            raise ValidationError(
                "«%(plan)s» را فعلاً فقط از پشتیبانی تلگرام می‌توانید بخرید. برای ادامه‌ی"
                " خرید، آن را از سبد خرید حذف کنید.",
                params={"plan": self.name_in_shop},
            )

    @property
    def name_in_shop(self) -> str:
        """«۱ ماهه، Claude Pro», as the shop's own messages name it to a customer."""
        return f"{self.title}، \u2068{self.product}\u2069"

    @property
    def activation_input_label(self) -> str:
        if self.input_type == self.InputType.NONE:
            return ""
        labels: dict[str, str] = {
            self.InputType.EMAIL: gettext("ایمیل اکانت"),
            self.InputType.USERNAME: gettext("نام کاربری اکانت"),
        }
        return self.customer_input_label or labels.get(self.input_type, "")

    def _new_prices(self) -> set[str]:
        stored = None
        if not self._state.adding:
            stored = Plan.objects.filter(pk=self.pk).values(*PRICE_FIELDS).first()
        return {name for name in PRICE_FIELDS if not stored or stored[name] != getattr(self, name)}

    def end_stopgap_cost(self) -> None:
        """Go back to the cost from before a supplier stood in, if one did."""
        if self.cost_before_stopgap is not None:
            self.cost_price, self.cost_before_stopgap = self.cost_before_stopgap, None

    @property
    def stock_left(self) -> int | None:
        """How many can still be sold: the lower of the operator's own count and what the
        suppliers have. None where neither sets a limit."""
        counts = [n for n in (self.stock_quantity, self.supplier_stock) if n is not None]
        return min(counts, default=None)

    @property
    def is_in_stock(self) -> bool:
        return self.is_available and self.stock_left != 0

    @property
    def effective_price(self) -> Decimal:
        from apps.catalog.pricing import effective_price

        return effective_price(self)

    @property
    def promotion_is_active(self) -> bool:
        # A price raised for the least profit can stand above the list price, and is no discount.
        return self.effective_price < self.sale_price

    @property
    def discount_percent(self) -> int:
        return (
            int((self.sale_price - self.effective_price) * 100 / self.sale_price)
            if self.promotion_is_active
            else 0
        )

    @property
    def promo_seconds_left(self) -> int | None:
        """Seconds until this plan's discount ends, or None when nothing ends.

        The page sends this rather than the deadline itself: a countdown run
        against an absolute server time is wrong by however much the visitor's
        own clock is wrong, and plenty of them are. Same reason the login
        code's clock takes seconds-remaining.
        """
        if not self.promotion_is_active or self.promo_ends_at is None:
            return None
        return max(0, int((self.promo_ends_at - timezone.now()).total_seconds()))

    @property
    def expires_never(self) -> bool:
        return self.duration_days is None

    def promo_window_open_at(self, at: datetime | None = None) -> bool:
        """Whether a promotion applies at `at`. An absent bound is open-ended."""
        if self.promo_price is None:
            return False
        moment = at or timezone.now()
        if self.promo_starts_at and moment < self.promo_starts_at:
            return False
        if self.promo_ends_at and moment >= self.promo_ends_at:
            return False
        return True


def section_demo_path(section: ProductSection, filename: str) -> str:
    return f"videos/{section.product.slug}/{filename}"


def validate_section_video(file: FieldFile) -> None:
    if getattr(file, "_committed", True):
        return
    if file.size > 12 * 1024**2:
        raise ValidationError(_("ویدیو باید حداکثر ۱۲ مگابایت باشد."))
    header = file.read(16)
    file.seek(0)
    if not (
        file.name
        and file.name.lower().endswith(".mp4")
        and len(header) == 16
        and header[4:8] == b"ftyp"
    ):
        raise ValidationError(_("یک فایل MP4 انتخاب کنید."))


def versioned_demo_url(file: FieldFile) -> str:
    # A new upload is visible after save, once it has a URL on the media host.
    if not file or not getattr(file, "_committed", False) or not file.name:
        return ""
    try:
        stamp = int(file.storage.get_modified_time(file.name).timestamp())
    except OSError:
        return ""
    except NotImplementedError:
        return file.url if file.storage.exists(file.name) else ""
    url = file.url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}v={stamp}"


def picture_size(file: ImageFieldFile) -> dict[str, int]:
    """For the page to keep the picture's place until it arrives. Nothing for a lost file."""
    if not file or not getattr(file, "_committed", False):
        return {}
    try:
        return {"width": file.width, "height": file.height}
    except OSError:
        return {}


class ProductSection(ChecksNameTheirField, PageRow):
    """One part of a product page's prose, of a fixed kind.

    The kind decides the template and the default title, so the operator
    chooses which parts a product needs and in what order, never how one
    looks. Facts with fields of their own (price, delivery, warranty, refunds,
    the provider's stance on Iran) are not written here: «پیش از خرید» prints
    them from those fields, even when its own text is empty.
    """

    class Kind(models.TextChoices):
        BENEFITS = "benefits", _("مزیت‌ها و کاربردها")
        INCLUDES = "includes", _("امکانات")
        COMPARISON = "comparison", _("مقایسه")
        AFTER_PAYMENT = "after_payment", _("بعد از پرداخت")
        BEFORE_BUYING = "before_buying", _("پیش از خرید")
        FREE = "free", _("متن آزاد")

    # In the order of the headings they stand beside. Columns, since the form of a section is
    # itself a row of the product's form and can hold no rows of its own.
    PICTURES: ClassVar[tuple[str, ...]] = ("image", "image_2", "image_3")
    PAGE_TEXT: ClassVar[tuple[str, ...]] = (
        *("title", "body"),
        *("image_alt", "image_2_alt", "image_3_alt"),
    )
    CHECK_FIELDS: ClassVar[dict[str, str]] = {
        "section_kind_valid": "kind",
        "section_one_before_buying": "kind",
        "section_image_has_alt": "image_alt",
        "section_image_2_has_alt": "image_2_alt",
        "section_image_3_has_alt": "image_3_alt",
    }

    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="sections", verbose_name=_("محصول")
    )
    kind = models.CharField(
        _("نوع"),
        max_length=16,
        choices=Kind.choices,
        help_text=_("قالب بخش را تعیین می‌کند. هر محصول حداکثر یک «پیش از خرید» دارد."),
    )
    title = models.CharField(
        _("تیتر"),
        max_length=120,
        blank=True,
        default="",
        help_text=_("خالی بماند تا نام همین نوع تیتر شود. «متن آزاد» بی‌تیتر می‌ماند."),
    )
    # Restricted Markdown, through apps.core.richtext with h3 free: the
    # section's own title is the h2.
    body = models.TextField(
        _("متن"),
        blank=True,
        default="",
        help_text=_(
            "Markdown: تیتر ###، فهرست، **پررنگ**، پیوند و جدول. "
            "در مزیت‌ها و امکانات، برای هر ویژگی یک تیتر بگذارید."
        ),
    )
    image = ReencodedImageField(
        _("تصویر اول"),
        upload_to="sections/",
        blank=True,
        max_side=1600,
        help_text=_(
            "PNG،\u200f JPEG یا WebP. هیچ‌وقت اطلاعات ورود اکانت یا داده‌ی مشتری را نشان ندهد."
        ),
    )
    # Read by search engines and screen readers, and printed under the picture.
    image_alt = models.CharField(
        _("متن جایگزین تصویر اول"),
        max_length=200,
        blank=True,
        default="",
        help_text=_("کوتاه بنویسید تصویر چه چیزی را نشان می‌دهد. زیر تصویر هم دیده می‌شود."),
    )
    image_2 = ReencodedImageField(
        _("تصویر دوم"),
        upload_to="sections/",
        blank=True,
        default="",
        db_default="",
        max_side=1600,
        help_text=_("کنار تیتر دوم می‌آید."),
    )
    image_2_alt = models.CharField(
        _("متن جایگزین تصویر دوم"), max_length=200, blank=True, default="", db_default=""
    )
    image_3 = ReencodedImageField(
        _("تصویر سوم"),
        upload_to="sections/",
        blank=True,
        default="",
        db_default="",
        max_side=1600,
        help_text=_("کنار تیتر سوم می‌آید."),
    )
    image_3_alt = models.CharField(
        _("متن جایگزین تصویر سوم"), max_length=200, blank=True, default="", db_default=""
    )
    video = models.FileField(
        _("ویدیو"),
        upload_to=section_demo_path,
        max_length=255,
        blank=True,
        validators=[validate_section_video],
        help_text=_("MP4 تا ۱۲ مگابایت. ویدیو بعد از ذخیره در صفحه‌ی محصول دیده می‌شود."),
    )
    poster = ReencodedImageField(
        _("تصویر روی ویدیو"),
        upload_to=section_demo_path,
        max_length=255,
        blank=True,
        max_side=1920,
    )
    sort_order = models.SmallIntegerField(
        _("ترتیب نمایش"), default=0, help_text=_("عدد کمتر، اولویت بیشتر")
    )

    class Meta:
        verbose_name = _("بخش محتوا")
        verbose_name_plural = _("بخش‌های محتوا")
        ordering = ["sort_order", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    kind__in=[
                        "benefits",
                        "includes",
                        "comparison",
                        "after_payment",
                        "before_buying",
                        "free",
                    ]
                ),
                name="section_kind_valid",
                violation_error_message=_("نوع بخش معتبر نیست."),
            ),
            # The conditions of a sale are said once, in one place on the page.
            models.UniqueConstraint(
                fields=["product"],
                condition=Q(kind="before_buying"),
                name="section_one_before_buying",
                violation_error_message=_(
                    "برای تغییر متن «پیش از خرید»، بخش فعلی محصول را ویرایش کنید."
                ),
            ),
            *(
                models.CheckConstraint(
                    condition=Q(**{name: ""}) | ~Q(**{f"{name}_alt": ""}),
                    name=f"section_{name}_has_alt",
                    violation_error_message=_(
                        "برای ذخیره‌ی تصویر، توضیح کوتاهی از محتوای آن در «متن جایگزین» بنویسید."
                    ),
                )
                for name in ("image", "image_2", "image_3")
            ),
        ]

    def __str__(self) -> str:
        return self.title or self.get_kind_display()

    @property
    def pictures(self) -> list[dict[str, Any]]:
        """Each picture's place, also one that is empty."""
        return [
            {
                "file": getattr(self, name),
                "alt": getattr(self, f"{name}_alt"),
                "fields": f"{name} {name}_alt",
            }
            | picture_size(getattr(self, name))
            for name in self.PICTURES
        ]

    @property
    def video_url(self) -> str:
        return versioned_demo_url(self.video)

    @property
    def poster_url(self) -> str:
        return versioned_demo_url(self.poster)


class ProductQuestion(PageRow):
    """A question a buyer asks about this product, in the buyer's own words.

    What «پیش از خرید» already answers (warranty, refunds, a restricted
    account, the stance on Iran) is not asked again here.
    """

    PAGE_TEXT: ClassVar[tuple[str, ...]] = ("question", "answer")

    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="questions", verbose_name=_("محصول")
    )
    question = models.CharField(
        _("پرسش"),
        max_length=200,
        help_text=_("به زبان خود خریدار، همان‌طور که در تلگرام می‌پرسد."),
    )
    # Restricted Markdown, like a section's text.
    answer = models.TextField(
        _("پاسخ"),
        help_text=_("اصل جواب در جمله‌ی اول، معمولاً یکی دو جمله."),
    )
    sort_order = models.SmallIntegerField(
        _("ترتیب نمایش"), default=0, help_text=_("عدد کمتر، اولویت بیشتر")
    )

    class Meta:
        verbose_name = _("پرسش")
        verbose_name_plural = _("پرسش‌های محصول")
        ordering = ["sort_order", "id"]

    def __str__(self) -> str:
        return self.question


class SupplierSettings(models.Model):
    """Singleton shared operator settings for supplier cost estimation (pk=1)."""

    MAX_USDT_RATE_TOMAN = 100_000_000

    usdt_rate_toman = MoneyField(
        verbose_name=_("نرخ مشترک تتر (تومان)"),
        null=True,
        blank=True,
        help_text=_("نرخ مشترک هر دلار به تومان برای تخمین هزینه‌ی همه‌ی تأمین‌کننده‌ها"),
    )
    mirrored_usdt_rate_toman = MoneyField(
        verbose_name=_("آخرین نرخ همگام‌سازی‌شده"),
        null=True,
        blank=True,
    )
    mirrored_rate_synced = models.BooleanField(default=False, db_default=False)
    # When somebody last stood behind the rate, also by saving the same one again.
    usdt_rate_at = models.DateTimeField(_("زمان ثبت نرخ تتر"), null=True, blank=True)
    # Units of another currency for one Tether, by its code: {"RUB": "81.5"}.
    currency_rates = models.JSONField(_("نرخ ارزهای دیگر"), null=True, blank=True)
    # Deleted in the panel while the server's settings still hold their connection, by key with
    # the name each had: {"kali": "Kali Store"}. No list of theirs is asked for.
    removed_suppliers = models.JSONField(null=True, blank=True, editable=False)
    # Unread since the check is always on. An older release still asks for it.
    watch_enabled = models.BooleanField(
        _("پایش زمان‌بندی‌شده"),
        default=True,
        db_default=True,
    )
    watch_interval_minutes = models.PositiveSmallIntegerField(
        _("بازه‌ی پایش (دقیقه)"),
        default=15,
        db_default=15,
    )
    price_alert_threshold_percent = models.PositiveSmallIntegerField(
        _("آستانه‌ی هشدار افزایش قیمت (درصد)"),
        default=3,
        db_default=3,
    )
    price_drop_alert_threshold_percent = models.PositiveSmallIntegerField(
        _("آستانه‌ی هشدار کاهش قیمت (درصد)"),
        default=5,
        db_default=5,
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("تنظیمات تأمین‌کننده‌ها")
        verbose_name_plural = _("تنظیمات تأمین‌کننده‌ها")
        constraints = [
            models.CheckConstraint(
                condition=Q(id=1),
                name="supplier_settings_singleton",
            ),
            models.CheckConstraint(
                condition=Q(usdt_rate_toman__isnull=True)
                | (
                    Q(usdt_rate_toman__gte=Decimal("1"))
                    & Q(usdt_rate_toman__lte=Decimal("100000000"))
                ),
                name="supplier_settings_usdt_rate_bounds",
                violation_error_message=_("نرخ تتر باید عددی مثبت و معتبر به تومان باشد."),
            ),
            models.CheckConstraint(
                condition=Q(mirrored_usdt_rate_toman__isnull=True)
                | (
                    Q(mirrored_usdt_rate_toman__gte=Decimal("1"))
                    & Q(mirrored_usdt_rate_toman__lte=Decimal("100000000"))
                ),
                name="supplier_settings_mirrored_rate_bounds",
            ),
            models.CheckConstraint(
                condition=Q(watch_interval_minutes__gte=5) & Q(watch_interval_minutes__lte=120),
                name="supplier_settings_watch_interval_bounds",
            ),
            models.CheckConstraint(
                condition=Q(price_alert_threshold_percent__gte=1)
                & Q(price_alert_threshold_percent__lte=50),
                name="supplier_settings_hike_threshold_bounds",
            ),
            models.CheckConstraint(
                condition=Q(price_drop_alert_threshold_percent__gte=1)
                & Q(price_drop_alert_threshold_percent__lte=50),
                name="supplier_settings_drop_threshold_bounds",
            ),
        ]

    def __str__(self) -> str:
        return str(_("تنظیمات تأمین‌کننده‌ها"))


class SupplierSnapshot(models.Model):
    """Owner-managed supplier profile and last-known-good catalog snapshot.

    Holds one supplier's profile metadata, refresh claim metadata, optional
    read-only wallet balance, and legacy dual-written USD snapshot fields. Never
    exposed on the storefront; API endpoints and keys remain strictly in `.env`.
    """

    class Kind(models.TextChoices):
        TELEGRAM_BOT = "telegram_bot", _("ربات تلگرام")
        WEBSITE = "website", _("وب‌سایت")
        MANUAL = "manual", _("دستی / سایر")

    class CatalogMode(models.TextChoices):
        FULL = "full", _("فهرست کامل")
        IN_STOCK_ONLY = "in_stock_only", _("فقط موجودی فعلی")
        MANUAL = "manual", _("ثبت دستی")

    MAX_USDT_RATE_TOMAN = 100_000_000

    key = models.CharField(_("کلید"), max_length=32, unique=True, default="primary")
    display_name = models.CharField(_("نام تأمین‌کننده"), max_length=120, blank=True, default="")
    kind = models.CharField(
        _("نوع تأمین‌کننده"),
        max_length=24,
        choices=Kind.choices,
        default=Kind.TELEGRAM_BOT,
    )
    handle = models.CharField(_("شناسه یا آدرس"), max_length=160, blank=True, default="")
    external_id = models.CharField(_("شناسه‌ی عددی"), max_length=64, blank=True, default="")
    language = models.CharField(_("زبان"), max_length=24, blank=True, default="")
    notes = models.TextField(_("توضیحات"), blank=True, default="")
    avatar_data = models.BinaryField(_("داده‌ی تصویر"), blank=True, default=b"")
    avatar_mime = models.CharField(_("نوع تصویر"), max_length=32, blank=True, default="")
    avatar_sha256 = models.CharField(_("اثر انگشت تصویر"), max_length=64, blank=True, default="")
    sort_order = models.PositiveSmallIntegerField(_("ترتیب نمایش"), default=10)
    catalog_mode = models.CharField(
        _("حالت فهرست"),
        max_length=20,
        choices=CatalogMode.choices,
        default=CatalogMode.FULL,
        db_default="full",
    )
    usdt_rate_toman = MoneyField(
        verbose_name=_("نرخ تتر (تومان)"),
        null=True,
        blank=True,
        help_text=_("نرخ هر دلار به تومان برای تخمین هزینه‌ی تأمین‌کننده"),
    )
    rate_mirrored = models.BooleanField(default=False, db_default=False)
    wallet_balance_amount = models.DecimalField(
        _("موجودی کیف پول"), max_digits=18, decimal_places=6, null=True, blank=True
    )
    wallet_balance_currency = models.CharField(
        _("واحد کیف پول"), max_length=12, blank=True, default="", db_default=""
    )
    wallet_secondary_amount = models.DecimalField(
        _("موجودی کیف پول دوم"), max_digits=18, decimal_places=6, null=True, blank=True
    )
    wallet_secondary_currency = models.CharField(
        _("واحد کیف پول دوم"), max_length=12, blank=True, default="", db_default=""
    )
    wallet_balance_updated_at = models.DateTimeField(
        _("زمان آخرین موجودی موفق کیف پول"), null=True, blank=True
    )
    wallet_checked_at = models.DateTimeField(_("زمان آخرین بررسی کیف پول"), null=True, blank=True)
    wallet_error_code = models.CharField(
        _("کد خطای کیف پول"), max_length=32, blank=True, default="", db_default=""
    )
    items = models.JSONField(_("محصول‌های فهرست"), default=list, blank=True)
    items_synced_at = models.DateTimeField(_("زمان همگام‌سازی ردیف‌ها"), null=True, blank=True)
    last_diff_summary = models.JSONField(
        _("خلاصه‌ی آخرین تغییرات"), default=dict, db_default={}, blank=True
    )
    item_count = models.PositiveIntegerField(_("تعداد محصول"), default=0)
    currency = models.CharField(_("واحد پول تأمین‌کننده"), max_length=8, blank=True)
    source_lang = models.CharField(_("زبان فهرست"), max_length=16, blank=True)
    fetched_at = models.DateTimeField(_("زمان آخرین دریافت موفق"), null=True, blank=True)
    last_attempted_at = models.DateTimeField(_("زمان آخرین تلاش"), null=True, blank=True)
    last_error_code = models.CharField(_("کد آخرین خطا"), max_length=32, blank=True)
    # What exactly went wrong, as short codes: "http:503", "dns", "field:price". Never an
    # address, a key or a piece of the answer.
    last_error_detail = models.CharField(
        _("جزئیات آخرین خطا"), max_length=80, blank=True, default="", db_default=""
    )
    last_error_at = models.DateTimeField(_("زمان آخرین خطا"), null=True, blank=True)
    consecutive_failures = models.PositiveSmallIntegerField(
        _("خطاهای پیاپی فهرست"), default=0, db_default=0
    )
    first_failed_at = models.DateTimeField(_("شروع خطای پیاپی فهرست"), null=True, blank=True)
    unverified_alerted_at = models.DateTimeField(_("زمان هشدار خطای فهرست"), null=True, blank=True)
    stale_alerted_for_fetched_at = models.DateTimeField(
        _("آخرین دریافت هشدارداده‌شده برای قدیمی‌شدن"), null=True, blank=True
    )
    retry_after_until = models.DateTimeField(_("مهلت انتظار محدودیت"), null=True, blank=True)
    refresh_token = models.CharField(_("نشانه‌ی بروزرسانی"), max_length=36, blank=True)
    refresh_expires_at = models.DateTimeField(_("انقضای نشانه‌ی بروزرسانی"), null=True, blank=True)

    class Meta:
        verbose_name = _("فهرست تأمین‌کننده")
        verbose_name_plural = _("فهرست‌های تأمین‌کننده")
        ordering = ["sort_order", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(usdt_rate_toman__isnull=True)
                | (
                    Q(usdt_rate_toman__gte=Decimal("1"))
                    & Q(usdt_rate_toman__lte=Decimal("100000000"))
                ),
                name="supplier_snapshot_usdt_rate_bounds",
                violation_error_message=_("نرخ تتر باید عددی مثبت و معتبر به تومان باشد."),
            ),
            models.CheckConstraint(
                condition=Q(kind__in=["telegram_bot", "website", "manual"]),
                name="supplier_snapshot_kind_valid",
                violation_error_message=_("نوع تأمین‌کننده معتبر نیست."),
            ),
            models.CheckConstraint(
                condition=Q(catalog_mode__in=["full", "in_stock_only", "manual"]),
                name="supplier_snapshot_catalog_mode_valid",
                violation_error_message=_("حالت فهرست تأمین‌کننده معتبر نیست."),
            ),
            models.CheckConstraint(
                condition=Q(wallet_balance_amount__isnull=True)
                | Q(wallet_balance_amount__gte=Decimal("0")),
                name="supplier_snapshot_wallet_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(wallet_secondary_amount__isnull=True)
                | Q(wallet_secondary_amount__gte=Decimal("0")),
                name="supplier_snapshot_wallet_secondary_nonneg",
            ),
        ]

    def __str__(self) -> str:
        return self.label

    @property
    def label(self) -> str:
        return self.display_name or self.handle or self.key

    @property
    def monogram(self) -> str:
        source = self.display_name or self.handle or self.key
        letters = "".join(ch for ch in source if ch.isascii() and ch.isalnum())[:2].upper()
        return letters or "SP"


class SupplierItem(models.Model):
    """Normalized, indexed supplier offer row powering single and cross-supplier views."""

    supplier = models.ForeignKey(
        SupplierSnapshot,
        on_delete=models.CASCADE,
        related_name="catalog_items",
        verbose_name=_("تأمین‌کننده"),
    )
    product_id = models.CharField(_("شناسه‌ی محصول"), max_length=128)
    source_index = models.PositiveIntegerField(_("ترتیب در فهرست تأمین‌کننده"), default=0)
    is_active = models.BooleanField(_("فعال در فهرست"), default=True, db_index=True)
    removed_at = models.DateTimeField(_("زمان حذف از فهرست"), null=True, blank=True)
    # The page of an offer the operator keeps by hand. No supplier's list holds it, so it is not
    # `is_active`: it has the price and the stock that were typed until they are typed again.
    purchase_url = models.URLField(
        _("لینک خرید"), max_length=500, blank=True, default="", db_default=""
    )
    name = models.CharField(_("نام محصول"), max_length=500)
    name_sort_key = models.CharField(
        _("کلید مرتب‌سازی نام"),
        max_length=1000,
        blank=True,
        default="",
        db_default="",
        db_collation="C",
    )
    description = models.TextField(_("توضیحات"), blank=True, default="")
    search_text = models.TextField(_("متن جستجو"), blank=True, default="")
    price_amount = models.DecimalField(_("قیمت"), max_digits=16, decimal_places=4)
    price_currency = models.CharField(_("واحد پول"), max_length=12, default="USD")
    usd_equivalent_price = models.DecimalField(
        _("قیمت دلاری"), max_digits=16, decimal_places=4, null=True, blank=True
    )
    secondary_price_amount = models.DecimalField(
        _("قیمت دوم"), max_digits=16, decimal_places=4, null=True, blank=True
    )
    secondary_price_currency = models.CharField(
        _("واحد پول دوم"), max_length=12, blank=True, default=""
    )
    stock_status = models.CharField(_("وضعیت موجودی"), max_length=16, default="unknown")
    available = models.PositiveIntegerField(_("تعداد موجود"), null=True, blank=True)
    sold = models.PositiveIntegerField(_("تعداد فروش"), default=0)
    stock_inferred_oos = models.BooleanField(_("ناموجودی استنباط‌شده"), default=False)
    section_key = models.CharField(_("بخش"), max_length=32, default="other", db_index=True)
    # Preserves a row's prior section across section-reclassification migrations so rollback
    # restores only rows rewritten forward and leaves already-matching rows untouched.
    previous_section_key = models.CharField(
        _("بخش قبلی"), max_length=32, blank=True, default="", db_default=""
    )
    product_type = models.CharField(_("نوع تحویل"), max_length=64, blank=True, default="")
    access_type = models.CharField(_("نوع دسترسی"), max_length=64, blank=True, default="")
    duration_days = models.PositiveIntegerField(_("مدت (روز)"), null=True, blank=True)
    duration_label = models.CharField(_("برچسب مدت"), max_length=64, blank=True, default="")
    min_quantity = models.PositiveIntegerField(_("حداقل تعداد"), default=1)
    max_quantity = models.PositiveIntegerField(_("حداکثر تعداد"), null=True, blank=True)
    region = models.CharField(_("منطقه"), max_length=64, blank=True, default="")
    upstream_category = models.CharField(
        _("دسته‌ی تأمین‌کننده"), max_length=120, blank=True, default=""
    )
    warranty_bucket = models.CharField(
        _("دسته‌ی گارانتی"), max_length=24, default="unknown", db_index=True
    )
    warranty_min_days = models.PositiveIntegerField(_("حداقل روز گارانتی"), null=True, blank=True)
    warranty_summary = models.CharField(
        _("خلاصه‌ی گارانتی"), max_length=300, blank=True, default=""
    )
    structured_warranty_days = models.PositiveIntegerField(
        _("روز گارانتی ساختاریافته"), null=True, blank=True
    )
    promotions = models.JSONField(_("شرایط عمده"), default=list, blank=True)
    purchase_requirements = models.JSONField(_("اطلاعات سفارش"), default=dict, blank=True)
    previous_price_amount = models.DecimalField(
        _("قیمت قبلی"), max_digits=16, decimal_places=4, null=True, blank=True
    )
    previous_price_currency = models.CharField(
        _("واحد پول قبلی"), max_length=12, blank=True, default=""
    )
    price_changed_at = models.DateTimeField(_("زمان آخرین تغییر قیمت"), null=True, blank=True)
    restocked_at = models.DateTimeField(_("زمان آخرین بازگشت به موجودی"), null=True, blank=True)
    first_seen_at = models.DateTimeField(_("اولین مشاهده"), default=timezone.now)
    last_seen_at = models.DateTimeField(_("آخرین مشاهده"), default=timezone.now)

    class Meta:
        verbose_name = _("پیشنهاد تأمین‌کننده")
        verbose_name_plural = _("پیشنهادهای تأمین‌کننده‌ها")
        ordering = ["source_index", "product_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["supplier", "product_id"],
                name="supplier_item_unique_per_supplier",
            ),
            models.CheckConstraint(
                condition=Q(price_amount__gte=Decimal("0")),
                name="supplier_item_price_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(usd_equivalent_price__isnull=True)
                | Q(usd_equivalent_price__gte=Decimal("0")),
                name="supplier_item_usd_price_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(secondary_price_amount__isnull=True)
                | Q(secondary_price_amount__gte=Decimal("0")),
                name="supplier_item_secondary_price_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(min_quantity__gte=1),
                name="supplier_item_min_qty_positive",
            ),
            models.CheckConstraint(
                condition=Q(stock_status__in=["in_stock", "manual", "out_of_stock", "unknown"]),
                name="supplier_item_stock_valid",
            ),
            models.CheckConstraint(
                condition=Q(
                    warranty_bucket__in=[
                        "days_28_plus",
                        "full_term",
                        "days_8_27",
                        "short",
                        "conditional",
                        "none",
                        "unknown",
                    ]
                ),
                name="supplier_item_warranty_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["is_active", "section_key", "stock_status", "usd_equivalent_price"],
                name="sup_item_offer_filter_idx",
            ),
            models.Index(
                fields=["supplier", "is_active", "source_index"],
                name="sup_item_supplier_order_idx",
            ),
            models.Index(
                fields=["supplier", "is_active", "name_sort_key"],
                name="sup_item_sup_act_name_idx",
            ),
            models.Index(
                fields=["is_active", "name_sort_key"],
                name="sup_item_act_name_idx",
            ),
            GinIndex(
                fields=["search_text"],
                opclasses=["gin_trgm_ops"],
                name="supplier_item_search_trgm",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.supplier.key}:{self.product_id}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        from apps.catalog.supplier_feed import fold_for_match

        self.name_sort_key = fold_for_match(self.name)[:1000]
        update_fields = kwargs.get("update_fields")
        if (
            update_fields is not None
            and "name" in update_fields
            and "name_sort_key" not in update_fields
        ):
            kwargs["update_fields"] = [*update_fields, "name_sort_key"]
        super().save(*args, **kwargs)

    @property
    def is_by_hand(self) -> bool:
        return bool(self.purchase_url)

    @property
    def left_its_list(self) -> bool:
        return not self.is_active and not self.is_by_hand


class SupplierRefreshJob(models.Model):
    """Recoverable background refresh job bound to one supplier claim and drop token."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("در صف")
        RUNNING = "running", _("در حال دریافت")
        SUCCEEDED = "succeeded", _("انجام شد")
        FAILED = "failed", _("ناموفق")

    class Trigger(models.TextChoices):
        MANUAL = "manual", _("دستی")
        SCHEDULED = "scheduled", _("زمان‌بندی‌شده")

    supplier = models.ForeignKey(
        SupplierSnapshot,
        on_delete=models.CASCADE,
        related_name="refresh_jobs",
        verbose_name=_("تأمین‌کننده"),
    )
    token = models.CharField(_("نشانه‌ی اجرا"), max_length=36, unique=True)
    batch_id = models.CharField(
        _("شناسه‌ی دسته"), max_length=36, blank=True, default="", db_index=True
    )
    trigger = models.CharField(
        _("منشأ بروزرسانی"),
        max_length=16,
        choices=Trigger.choices,
        default=Trigger.MANUAL,
        db_default="manual",
    )
    status = models.CharField(
        _("وضعیت"),
        max_length=16,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
    )
    confirm_drop_token = models.CharField(
        _("نشانه‌ی تأیید کاهش زیاد"), max_length=128, blank=True, default=""
    )
    queued_at = models.DateTimeField(_("زمان ثبت در صف"), default=timezone.now)
    enqueued_at = models.DateTimeField(_("زمان تحویل به صف"), null=True, blank=True)
    started_at = models.DateTimeField(_("زمان شروع"), null=True, blank=True)
    finished_at = models.DateTimeField(_("زمان پایان"), null=True, blank=True)
    error_code = models.CharField(_("کد خطا"), max_length=32, blank=True, default="")
    item_count = models.PositiveIntegerField(_("تعداد محصول"), null=True, blank=True)
    diff_summary = models.JSONField(_("خلاصه‌ی تغییرات"), default=dict, blank=True)

    class Meta:
        verbose_name = _("درخواست بروزرسانی تأمین‌کننده")
        verbose_name_plural = _("درخواست‌های بروزرسانی تأمین‌کننده")
        ordering = ["-queued_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=["queued", "running", "succeeded", "failed"]),
                name="supplier_refresh_job_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(trigger__in=["manual", "scheduled"]),
                name="supplier_refresh_job_trigger_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["supplier", "-queued_at", "-id"],
                name="sup_job_supplier_recent_idx",
            ),
            models.Index(
                fields=["status", "queued_at"],
                name="sup_job_status_queued_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.supplier.key}:{self.status}:{self.pk}"


class SupplierItemChange(models.Model):
    """Per-item price, currency, stock, addition, and full-catalog removal history."""

    class Kind(models.TextChoices):
        PRICE_DROP = "price_drop", _("کاهش قیمت")
        PRICE_HIKE = "price_hike", _("افزایش قیمت")
        CURRENCY_CHANGED = "currency_changed", _("تغییر واحد پول")
        RESTOCKED = "restocked", _("بازگشت به موجودی")
        OUT_OF_STOCK = "out_of_stock", _("ناموجود شد")
        ADDED = "added", _("محصول جدید")
        REMOVED = "removed", _("حذف‌شده از فهرست")

    supplier = models.ForeignKey(
        SupplierSnapshot,
        on_delete=models.CASCADE,
        related_name="item_changes",
        verbose_name=_("تأمین‌کننده"),
    )
    refresh_job = models.ForeignKey(
        SupplierRefreshJob,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="changes",
        verbose_name=_("بروزرسانی"),
    )
    item = models.ForeignKey(
        SupplierItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="changes",
        verbose_name=_("پیشنهاد"),
    )
    product_id = models.CharField(_("شناسه‌ی محصول"), max_length=128)
    item_name = models.CharField(_("نام محصول"), max_length=500)
    section_key = models.CharField(_("بخش"), max_length=32, default="other", db_index=True)
    previous_section_key = models.CharField(
        _("بخش قبلی"), max_length=32, blank=True, default="", db_default=""
    )
    kind = models.CharField(_("نوع تغییر"), max_length=24, choices=Kind.choices, db_index=True)
    old_price_amount = models.DecimalField(
        _("قیمت قبلی"), max_digits=16, decimal_places=4, null=True, blank=True
    )
    new_price_amount = models.DecimalField(
        _("قیمت جدید"), max_digits=16, decimal_places=4, null=True, blank=True
    )
    old_currency = models.CharField(_("واحد پول قبلی"), max_length=12, blank=True, default="")
    new_currency = models.CharField(_("واحد پول جدید"), max_length=12, blank=True, default="")
    old_stock_status = models.CharField(_("موجودی قبلی"), max_length=16, blank=True, default="")
    new_stock_status = models.CharField(_("موجودی جدید"), max_length=16, blank=True, default="")
    inferred = models.BooleanField(_("استنباط‌شده"), default=False)
    detected_at = models.DateTimeField(_("زمان تغییر"), default=timezone.now, db_index=True)

    class Meta:
        verbose_name = _("تغییر پیشنهاد تأمین‌کننده")
        verbose_name_plural = _("تغییرات پیشنهادهای تأمین‌کننده‌ها")
        ordering = ["-detected_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    kind__in=[
                        "price_drop",
                        "price_hike",
                        "currency_changed",
                        "restocked",
                        "out_of_stock",
                        "added",
                        "removed",
                    ]
                ),
                name="supplier_item_change_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(old_price_amount__isnull=True) | Q(old_price_amount__gte=Decimal("0")),
                name="supplier_item_change_old_price_nonneg",
            ),
            models.CheckConstraint(
                condition=Q(new_price_amount__isnull=True) | Q(new_price_amount__gte=Decimal("0")),
                name="supplier_item_change_new_price_nonneg",
            ),
        ]
        indexes = [
            models.Index(fields=["-detected_at", "-id"], name="sup_chg_recent_idx"),
            models.Index(
                fields=["supplier", "-detected_at", "-id"], name="sup_chg_supplier_recent_idx"
            ),
            models.Index(fields=["kind", "-detected_at", "-id"], name="sup_chg_kind_recent_idx"),
            models.Index(
                fields=["supplier", "product_id", "-detected_at"], name="sup_chg_item_recent_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.supplier.key}:{self.product_id}:{self.kind}"


class PlanSupplierLink(models.Model):
    """Links a shop Plan to a primary (priority=1) or ordered backup SupplierItem."""

    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name="supplier_links",
        verbose_name=_("پلن"),
    )
    supplier_item = models.ForeignKey(
        SupplierItem,
        on_delete=models.PROTECT,
        related_name="plan_links",
        verbose_name=_("پیشنهاد تأمین‌کننده"),
    )
    priority = models.PositiveSmallIntegerField(_("اولویت"), default=1)
    allow_manual_as_ready = models.BooleanField(
        _("پذیرش وضعیت دستی به‌عنوان آماده"),
        default=False,
        db_default=False,
    )
    verified_at = models.DateTimeField(_("زمان تأیید هم‌خوانی"), null=True, blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="verified_supplier_links",
        verbose_name=_("تأییدکننده"),
    )
    verified_offer_fingerprint = models.CharField(
        _("اثر انگشت مشخصات تأمین‌کننده"), max_length=64, blank=True, default=""
    )
    verified_promise_fingerprint = models.CharField(
        _("اثر انگشت شرایط فروشگاه"), max_length=64, blank=True, default=""
    )
    verification_note = models.CharField(_("یادداشت تأیید"), max_length=240, blank=True, default="")
    # What the shop promises while it buys from this one, in place of the plan's own: the fields
    # of `Plan.SUPPLIER_TERMS` that were filled in, by name.
    terms = models.JSONField(_("شرایط"), default=dict, db_default={}, blank=True)
    price_baseline_amount = models.DecimalField(
        _("قیمت مبنای هشدار"), max_digits=16, decimal_places=4, null=True, blank=True
    )
    price_baseline_currency = models.CharField(
        _("واحد پول مبنا"), max_length=12, blank=True, default=""
    )
    price_baseline_at = models.DateTimeField(_("زمان ثبت مبنا"), null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("اتصال تأمین‌کننده به پلن")
        verbose_name_plural = _("اتصال‌های تأمین‌کننده به پلن")
        ordering = ["plan_id", "priority", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "supplier_item"],
                name="plan_supplier_link_unique_item",
            ),
            models.UniqueConstraint(
                fields=["plan", "priority"],
                name="plan_supplier_link_unique_priority",
            ),
            models.CheckConstraint(
                condition=Q(priority__gte=1),
                name="plan_supplier_link_priority_positive",
            ),
            models.CheckConstraint(
                condition=Q(price_baseline_amount__isnull=True)
                | Q(price_baseline_amount__gte=Decimal("0")),
                name="plan_supplier_link_baseline_nonneg",
            ),
        ]
        indexes = [
            models.Index(fields=["plan", "priority"], name="plan_sup_link_plan_prio_idx"),
            models.Index(fields=["supplier_item"], name="plan_sup_link_item_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.plan_id}:{self.priority}:{self.supplier_item_id}"

    @property
    def was_taken(self) -> bool:
        """Whether this offer was ever the plan's: confirmed, or sold from after it came to fit
        by itself. The base of its price is written with the link, and again when it is used."""
        since = self.price_baseline_at
        return self.verified_at is not None or (since is not None and since > self.created_at)


class PlanWatchState(models.Model):
    """Per-Plan alert episode tracker deduplicating multi-supplier transitions."""

    class SupplyState(models.TextChoices):
        PRIMARY_USABLE = "primary_usable", _("تأمین اصلی آماده")
        STOPPED_FOR_LOSS = "stopped_for_loss", _("توقف فروش، قیمت تأمین بیشتر از قیمت فروش")
        PRIMARY_UNUSABLE_BACKUP_READY = (
            "primary_unusable_backup_ready",
            _("اصلی غیرقابل‌استفاده · جایگزین آماده"),
        )
        ALL_SUPPLY_OOS = "all_supply_oos", _("همه‌ی تأمین‌کننده‌ها ناموجود")
        PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP = (
            "primary_unusable_no_confirmed_backup",
            _("بدون تأمین‌کننده‌ی تأییدشده"),
        )

    class MarginState(models.TextChoices):
        HEALTHY = "healthy", _("سودده")
        BELOW_COST_PRE_CODE = "below_cost_pre_code", _("زیان در قیمت فعلی")
        UNKNOWN = "unknown", _("نامشخص")

    plan = models.OneToOneField(
        Plan,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="watch_state",
        verbose_name=_("پلن"),
    )
    supply_state = models.CharField(
        _("وضعیت تأمین"),
        max_length=40,
        choices=SupplyState.choices,
        default=SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP,
    )
    supply_episode_seq = models.PositiveIntegerField(default=0)
    margin_state = models.CharField(
        _("وضعیت سود"),
        max_length=24,
        choices=MarginState.choices,
        default=MarginState.UNKNOWN,
    )
    margin_episode_seq = models.PositiveIntegerField(default=0)
    # The supplier whose cost and stock the plan has now.
    current_link = models.ForeignKey(
        PlanSupplierLink,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("تأمین‌کننده‌ی فعلی"),
    )
    # The highest cost the operator agreed to sell this plan under. A new price takes it back.
    accepted_cost = MoneyField(verbose_name=_("ضرر پذیرفته‌شده تا"), null=True, blank=True)
    # The suppliers' last known number and every unit ordered from the shop until then. Less what
    # is ordered by now, it is what is left while nobody knows. Empty when they gave no number.
    supplier_total = models.IntegerField(
        _("موجودی تأمین‌کننده با سفارش‌های ثبت‌شده"), null=True, blank=True, editable=False
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("وضعیت پایش پلن")
        verbose_name_plural = _("وضعیت‌های پایش پلن")
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    supply_state__in=[
                        "primary_usable",
                        "primary_unusable_backup_ready",
                        "all_supply_oos",
                        "primary_unusable_no_confirmed_backup",
                        "stopped_for_loss",
                    ]
                ),
                name="plan_watch_supply_state_valid",
            ),
            models.CheckConstraint(
                condition=Q(margin_state__in=["healthy", "below_cost_pre_code", "unknown"]),
                name="plan_watch_margin_state_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"watch:{self.plan_id}:{self.supply_state}"


class SupplierAlert(models.Model):
    """Durable operator alert outbox and panel history for monitored supply and pricing."""

    class Kind(models.TextChoices):
        PRIMARY_UNUSABLE_BACKUP_READY = (
            "primary_unusable_backup_ready",
            _("اصلی غیرقابل‌استفاده · جایگزین آماده"),
        )
        ALL_SUPPLY_OOS = "all_supply_oos", _("همه‌ی تأمین‌کننده‌ها ناموجود")
        NO_CONFIRMED_BACKUP = "no_confirmed_backup", _("بدون تأمین‌کننده‌ی تأییدشده")
        PRIMARY_RECOVERED = "primary_recovered", _("بازگشت تأمین اصلی")
        PRICE_HIKE = "price_hike", _("افزایش قیمت تأمین‌کننده")
        PRICE_DROP = "price_drop", _("کاهش قیمت تأمین‌کننده")
        BELOW_COST = "below_cost", _("قیمت فروش زیر هزینه‌ی تخمینی")
        VERIFICATION_INVALIDATED = (
            "verification_invalidated",
            _("نیاز به تأیید دوباره‌ی پیشنهاد"),
        )
        SUPPLIER_UNVERIFIED = "supplier_unverified", _("خطای پیاپی بروزرسانی تأمین‌کننده")
        SUPPLIER_STALE = "supplier_stale", _("قدیمی‌شدن فهرست تأمین‌کننده")
        SUPPLIER_RECOVERED = "supplier_recovered", _("رفع خطای بروزرسانی تأمین‌کننده")

    class Severity(models.TextChoices):
        URGENT = "urgent", _("فوری")
        INFO = "info", _("اطلاع")

    class Status(models.TextChoices):
        PENDING = "pending", _("در انتظار ارسال")
        SENDING = "sending", _("در حال ارسال")
        SENT = "sent", _("ارسال‌شده")
        FAILED = "failed", _("ناموفق")
        SKIPPED = "skipped", _("ارسال تلگرام غیرفعال")

    dedupe_key = models.CharField(max_length=180, unique=True)
    kind = models.CharField(_("نوع هشدار"), max_length=32, choices=Kind.choices, db_index=True)
    severity = models.CharField(
        _("اهمیت"), max_length=16, choices=Severity.choices, default=Severity.URGENT
    )
    silent = models.BooleanField(_("بی‌صدا"), default=False)
    plan = models.ForeignKey(
        Plan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="supplier_alerts",
        verbose_name=_("پلن"),
    )
    link = models.ForeignKey(
        PlanSupplierLink,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="alerts",
        verbose_name=_("اتصال"),
    )
    supplier = models.ForeignKey(
        SupplierSnapshot,
        on_delete=models.CASCADE,
        related_name="watch_alerts",
        verbose_name=_("تأمین‌کننده"),
    )
    refresh_job = models.ForeignKey(
        SupplierRefreshJob,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="watch_alerts",
        verbose_name=_("بروزرسانی"),
    )
    title = models.CharField(_("عنوان"), max_length=220)
    body_html = models.TextField(_("متن پیام"))
    status = models.CharField(
        _("وضعیت ارسال"),
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    retry_attempts = models.PositiveSmallIntegerField(_("تلاش‌های این دوره"), default=0)
    total_attempts = models.PositiveIntegerField(_("کل تلاش‌ها"), default=0)
    attempt_token = models.CharField(max_length=36, blank=True, default="")
    lease_until = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(
        _("تلاش بعدی"), default=timezone.now, null=True, blank=True
    )
    last_attempt_at = models.DateTimeField(_("آخرین تلاش"), null=True, blank=True)
    sent_at = models.DateTimeField(_("زمان ارسال"), null=True, blank=True)
    telegram_message_id = models.BigIntegerField(_("شناسه‌ی پیام تلگرام"), null=True, blank=True)
    delivery_uncertain = models.BooleanField(_("ارسال قبلی نامطمئن"), default=False)
    last_error = models.CharField(_("آخرین خطا"), max_length=120, blank=True, default="")
    acknowledged_at = models.DateTimeField(_("زمان بررسی اپراتور"), null=True, blank=True)
    created_at = models.DateTimeField(_("زمان ثبت"), default=timezone.now, db_index=True)

    class Meta:
        verbose_name = _("هشدار تأمین و قیمت")
        verbose_name_plural = _("هشدارهای تأمین و قیمت")
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    kind__in=[
                        "primary_unusable_backup_ready",
                        "all_supply_oos",
                        "no_confirmed_backup",
                        "primary_recovered",
                        "price_hike",
                        "price_drop",
                        "below_cost",
                        "verification_invalidated",
                        "supplier_unverified",
                        "supplier_stale",
                        "supplier_recovered",
                    ]
                ),
                name="supplier_alert_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(severity__in=["urgent", "info"]),
                name="supplier_alert_severity_valid",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["pending", "sending", "sent", "failed", "skipped"]),
                name="supplier_alert_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(retry_attempts__lte=6),
                name="supplier_alert_retry_attempts_bounded",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="sup_alert_due_idx"),
            models.Index(fields=["status", "lease_until"], name="sup_alert_lease_idx"),
            models.Index(fields=["-created_at", "-id"], name="sup_alert_recent_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.kind}:{self.status}:{self.pk}"


class CatalogueKey(models.Model):
    """The key another machine fills the catalogue with (ADR-0041): one at a time, with an end."""

    # Not the key itself, which is shown once and kept nowhere.
    fingerprint = models.CharField(max_length=64)
    ends_at = models.DateTimeField()

    def __str__(self) -> str:
        return f"until {self.ends_at:%Y-%m-%d %H:%M}"
