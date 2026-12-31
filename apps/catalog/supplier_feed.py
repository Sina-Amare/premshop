"""Read-only multi-supplier catalog service, validation, diff history, and query layer.

Keeps normalized `SupplierItem` rows, per-item `SupplierItemChange` history,
shared `SupplierSettings`, and dual-written USD-only `SupplierSnapshot` fields in
PostgreSQL. Network calls run inside a short-lived stdlib subprocess
(`_supplier_fetch.py`) with zero database access and bounded wall-clock deadlines.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import subprocess  # nosec B404
import sys
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    Min,
    OuterRef,
    Q,
    Value,
    When,
    Window,
)
from django.db.models.functions import Collate, RowNumber
from django.utils import timezone
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from apps.catalog.models import (
    PlanSupplierLink,
    SupplierItem,
    SupplierItemChange,
    SupplierRefreshJob,
    SupplierSettings,
    SupplierSnapshot,
    encode_private_avatar,
)
from apps.catalog.supplier_adapters import (
    BALANCE_FETCH_TIMEOUT_SECONDS,
    MAX_PRICE_USD,
    MAX_RESPONSE_BYTES,
    SILENCE_TIMEOUT_SECONDS,
    TOTAL_FETCH_DEADLINE_SECONDS,
    USD_EQUIVALENT_CURRENCIES,
    AdapterCatalogResult,
    NormalizedSupplierItem,
    SupplierAdapterError,
    SupplierConnection,
    UpstreamResponse,
    WalletBalanceResult,
    get_adapter,
    unescape_html,
    verify_items_json_safe,
)
from apps.core import formatting, https, workers

logger = logging.getLogger(__name__)

SNAPSHOT_KEY = "primary"
# The price of an offer the operator typed in toman. It costs the same at any rate.
TOMAN = "IRT"
COOLDOWN_SECONDS = 20
CLAIM_TTL_SECONDS = 120
QUEUE_IDLE_TIMEOUT_SECONDS = 300
STALE_AFTER = timedelta(hours=6)
CHANGE_HINT_TTL = timedelta(days=7)
HISTORY_RETENTION_DAYS = 90
MAX_QUERY_CODEPOINTS = 120
MAX_QUERY_WORDS = 8
FALLBACK_RETRY_AFTER_SECONDS = 60
# A longer wait is not believed: its plans would be sold at an old price for as long.
MAX_RETRY_AFTER_SECONDS = 3600
MAX_ITEM_COUNT_DROP_FLOOR = 20
DIFF_HIGHLIGHT_LIMIT = 10
# How an update is read: what ran out, then what costs more, the largest moves first.
DIFF_HIGHLIGHT_ORDER = ("out_of_stock", "removed", "price_hike", "price_drop", "restocked", "added")

_EMPTY_CLAIM = ""
_FETCH_SCRIPT = Path(__file__).with_name("_supplier_fetch.py")
_SAFE_SUBPROCESS_ENV_KEYS = (
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "TEMP",
    "TMP",
    "HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "PYTHONUTF8",
)

_ALL_DIGITS_TO_LATIN = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_PLAIN_RATE_RE = re.compile(r"^[0-9]+$")
_GROUPED_RATE_RE = re.compile(r"^[0-9]{1,3}(?:[,٬][0-9]{3})+$")
_USD_BOUND_RE = re.compile(
    r"^(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,3}(?:٬[0-9]{3})+)(?:[.٫][0-9]{1,4})?$"
)
_SUPPLIER_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

ERROR_MESSAGES: dict[str, Any] = {
    "not_configured": _("آدرس یا کلید API تأمین‌کننده در تنظیمات سرور ثبت نشده است."),
    "auth_failed": _("تأمین‌کننده کلید API ما را نپذیرفت. کلید را در تنظیمات سرور بررسی کنید."),
    "rate_limited": _("درخواست‌هایمان زیاد بوده و تأمین‌کننده فعلاً جواب نمی‌دهد."),
    "timeout": _("جواب تأمین‌کننده به‌موقع نرسید. کمی بعد دوباره امتحان کنید."),
    "redirect_refused": _(
        "تأمین‌کننده ما را به آدرس دیگری فرستاد. برای محافظت از کلید API، به آن آدرس وصل نشدیم."
    ),
    "upstream_error": _("ارتباط با سرویس تأمین‌کننده برقرار نشد."),
    "incomplete_feed": _("فهرست تأمین‌کننده کامل نرسید، برای همین فهرست قبلی را نگه داشتیم."),
    "empty_feed": _("تأمین‌کننده فهرست خالی فرستاد، برای همین فهرست قبلی را نگه داشتیم."),
    "suspicious_drop": _(
        "تعداد محصولات فهرست جدید کمتر از نصف فهرست قبلی است، برای همین هنوز "
        "جایگزینش نکرده‌ایم. اگر درست است، تأییدش کنید."
    ),
    "stale_drop_confirmation": _(
        "تأیید شما برای به‌روزرسانی قبلی بود. دوباره به‌روزرسانی کنید و اگر لازم "
        "بود، تأیید کنید."
    ),
    "secret_echoed": _("کلید API ما در جواب تأمین‌کننده آمده بود، برای همین آن را ذخیره نکردیم."),
    "invalid_payload": _("فهرست تأمین‌کننده خوانا نبود، برای همین فهرست قبلی را نگه داشتیم."),
    "claim_expired": _(
        "به‌روزرسانی بیش از حد طول کشید و فهرست جدید ذخیره نشد. دوباره امتحان کنید."
    ),
    "refresh_in_progress": _(
        "این فهرست الان در حال به‌روزرسانی است. چند ثانیه‌ی دیگر صفحه را دوباره باز کنید."
    ),
    "cooldown": _("از درخواست قبلی زمان کمی گذشته است. چند ثانیه صبر کنید."),
    "queue_unavailable": _("الان نمی‌توانید به‌روزرسانی کنید. چند لحظه‌ی دیگر دوباره امتحان کنید."),
    "worker_interrupted": _("به‌روزرسانی نیمه‌کاره ماند. دوباره امتحان کنید."),
    # Only refreshes from before the switch for automatic checks was taken away still carry it.
    "watch_paused": _("این به‌روزرسانی لغو شد، چون بررسی خودکار خاموش بود."),
    "invalid_config": _("تنظیمات اتصال این تأمین‌کننده در سرور درست نیست."),
}

# The exact reason behind a code above: what happened, whose side it is on and what to do next.
# A number stands for every status that begins with it.
ERROR_DETAILS: dict[str, Any] = {
    "http:3": _(
        "آدرس سرویس تأمین‌کننده عوض شده است (کد %(status)s). آدرس جدید را از او "
        "بگیرید و در تنظیمات سرور ثبت کنید."
    ),
    "http:401": _(
        "سرویس تأمین‌کننده کلید API ما را نپذیرفت (کد %(status)s). کلید را در تنظیمات سرور بررسی "
        "کنید."
    ),
    "http:403": _(
        "سرویس تأمین‌کننده به ما اجازه‌ی دسترسی نداد (کد %(status)s). کلید API را در تنظیمات سرور "
        "بررسی کنید و اگر درست است، از تأمین‌کننده بپرسید آی‌پی سرور ما را بسته است یا نه."
    ),
    "http:404": _(
        "سرویس تأمین‌کننده آدرسی را که در تنظیمات سرور ثبت شده است نمی‌شناسد (کد "
        "%(status)s). آدرس درست را از او بگیرید."
    ),
    "http:4": _(
        "سرویس تأمین‌کننده درخواست ما را رد کرد (کد %(status)s). آدرس و کلید API را در تنظیمات سرور "
        "بررسی کنید."
    ),
    "http:5": _(
        "سرویس تأمین‌کننده خراب است یا جواب نمی‌دهد (کد %(status)s) و مشکل از سمت ما نیست. اگر ادامه "
        "داشت، به تأمین‌کننده خبر بدهید."
    ),
    "dns": _(
        "با آدرسی که در تنظیمات سرور ثبت شده، سرور تأمین‌کننده را پیدا نکردیم. آدرس "
        "را بررسی کنید و اگر درست است، به تأمین‌کننده خبر بدهید."
    ),
    "refused": _(
        "سرور تأمین‌کننده اتصال ما را نپذیرفت و احتمالاً سرویسش خاموش است. اگر ادامه داشت، به "
        "تأمین‌کننده خبر بدهید."
    ),
    "reset": _(
        "اتصال وسط کار قطع شد. اگر باز هم پیش آمد، از تأمین‌کننده بپرسید سرویسش کار "
        "می‌کند یا نه. اگر کار می‌کند، مشکل از اینترنت سمت ماست."
    ),
    "tls_expired": _("گواهی امنیتی سرور تأمین‌کننده منقضی شده است. به او خبر بدهید تمدیدش کند."),
    "tls_name": _(
        "گواهی امنیتی این سرور برای آدرس دیگری است. آدرس را در تنظیمات سرور بررسی "
        "کنید و اگر درست است، به تأمین‌کننده خبر بدهید."
    ),
    "tls_issuer": _(
        "گواهی امنیتی سرور تأمین‌کننده ناقص یا ناشناس است و برای محافظت از کلید به آن وصل نشدیم. به "
        "تأمین‌کننده خبر بدهید."
    ),
    "tls": _(
        "اتصال امن با سرور تأمین‌کننده برقرار نشد. از او بپرسید سرویسش کار می‌کند و آدرسش همان آدرس "
        "قبلی است یا نه."
    ),
    "network": _(
        "سرور ما نتوانست به سرور تأمین‌کننده برسد. اتصال اینترنت سرور خودمان را بررسی کنید."
    ),
    "timeout": _(
        "سرویس تأمین‌کننده به‌موقع جواب نداد. کمی بعد دوباره امتحان کنید و اگر ادامه "
        "داشت، به تأمین‌کننده خبر بدهید."
    ),
    "cut": _(
        "جواب سرویس تأمین‌کننده نصفه رسید. کمی بعد دوباره امتحان کنید و اگر ادامه داشت، به "
        "تأمین‌کننده خبر بدهید."
    ),
    "not_http": _("جواب سرور تأمین‌کننده خوانا نبود. مشکل از سمت اوست، به او خبر بدهید."),
    "encoding": _(
        "جواب سرویس تأمین‌کننده فشرده بود و نتوانستیم بازش کنیم. به تأمین‌کننده خبر بدهید."
    ),
    "html": _(
        "سرویس تأمین‌کننده به جای فهرست محصولات یک صفحه‌ی وب فرستاد. آدرس را در تنظیمات سرور بررسی "
        "کنید و اگر درست است، به تأمین‌کننده خبر بدهید."
    ),
    "not_json": _(
        "جواب سرویس تأمین‌کننده به شکل درست (JSON) نبود. آدرس را در تنظیمات سرور بررسی کنید و اگر "
        "درست است، به تأمین‌کننده خبر بدهید."
    ),
    "no_list": _(
        "در جواب سرویس تأمین‌کننده فهرست محصولات نبود. آدرس و نوع اتصال را در تنظیمات سرور بررسی "
        "کنید."
    ),
    "not_success": _(
        "سرویس تأمین‌کننده در جواب درخواست ما خطا داد. کلید API و آدرس را در تنظیمات "
        "سرور بررسی کنید."
    ),
    "paging": _(
        "فهرست تأمین‌کننده نامرتب رسید و شاید بعضی محصولات جا مانده باشد. کمی بعد "
        "دوباره امتحان کنید و اگر ادامه داشت، به تأمین‌کننده خبر بدهید."
    ),
    "count": _(
        "تعداد محصولات فهرست با تعدادی که خود تأمین‌کننده اعلام کرده است یکی نیست. "
        "کمی بعد دوباره امتحان کنید و اگر ادامه داشت، به تأمین‌کننده خبر بدهید."
    ),
    "too_large": _(
        "فهرست تأمین‌کننده از حد مجاز برنامه بزرگ‌تر است. برنامه‌نویس باید این حد را بیشتر کند."
    ),
    "field": _(
        "در فهرست تأمین‌کننده «%(field)s» درست نیست و نمی‌شود به قیمت‌ها اعتماد کرد. "
        "به او خبر بدهید."
    ),
    "skipped": _(
        "از %(total)s محصول این فهرست، %(count)s محصول را نتوانستیم بخوانیم، چون "
        "«%(field)s» درست نبود. به تأمین‌کننده خبر بدهید."
    ),
    "repeated": _(
        "از %(total)s محصول فهرست، %(count)s محصول تکراری بود و شاید چیزی جا مانده "
        "باشد. کمی بعد دوباره امتحان کنید."
    ),
}
_FIELD_LABELS: dict[str, Any] = {
    "id": _("شناسه"),
    "name": _("نام"),
    "price": _("قیمت"),
    "currency": _("واحد پول"),
    "exchange_rate": _("نرخ ارز"),
    "agent": _("نوع همکاری"),
    "variants": _("پلن‌ها"),
    "plans": _("پلن‌ها"),
}
_ERROR_FIELDS = ("last_error_code", "last_error_detail", "last_error_at")

# Approximate topic sections derived from product names and upstream categories (in display order).
# A name fits one line beside a picture and a count, where every section stands in one board.
SECTIONS: tuple[tuple[str, Any, re.Pattern[str]], ...] = (
    (
        "chatgpt",
        "ChatGPT",
        re.compile(
            r"\b(chatgpt|openai|sora|codex|gpt\s*(?:plus|pro|team|go|business|4o?|5))\b",
            re.I,
        ),
    ),
    (
        "claude",
        "Claude",
        re.compile(r"\b(claude|anthropic)\b", re.I),
    ),
    (
        "google_ai",
        _("Gemini و Veo"),
        re.compile(
            r"\b(gemini|(?:google|goolge)\s*(?:ai|one|ul+tra|workspace|flow)|antigravity|veo\s*[234]?"
            r"|ul+tra\s*(?:random|slot|family|\d+x)|flow\s*veo|notebooklm|google\s*drive)\b",
            re.I,
        ),
    ),
    (
        "grok",
        "Grok",
        re.compile(r"\b(grok|supergrok|xai)\b", re.I),
    ),
    (
        "ai_api_credits",
        _("اعتبار و API"),
        re.compile(
            r"\b(openrouter|api\s*(?:key|keys|credit|credits|balance|tier|token|tokens"
            r"|quota|proxy|relay|console)|(?:openai|chatgpt|codex|claude|anthropic"
            r"|gemini|vertex|grok|deepseek|kimi|qwen|mistral|perplexity|xai)\s+api\b"
            r"|vertex\s*ai\s*(?:credit|credits|billing|account)|azure\s*openai"
            r"|aws\s*credit|gcp\s*credit|cloud\s*credit|ai\s*api\s*credit)\b",
            re.I,
        ),
    ),
    (
        "ai_video_image",
        _("ویدیو، تصویر و صدا"),
        re.compile(
            r"\b(kling(?:ai)?|pixverse|runway|heygen|suno|midjourney|eleven\s*labs?"
            r"|elevanlabs|elevenslabs|hailuo|minimax|higg?s?(?:field|flied)|higgs\s*(?:starter|pro|max|plus|ultimate)"
            r"|luma|pika|udio|ideogram|leonardo|magnific|muse|morphic|tryclico|pollo|vidu|seaart|krea"
            r"|recraft|flux|hedra|d-id|invideo|vidiq|opus\s*clip|descript|synthesia|meshy|supercut"
            r"|lovart|open\s*art|dreamina|jimeng|seedance|akool|viggle|topaz|gamma"
            r"|napkin|lartai|elser|domo|flora\.ai|pippit|drama\s*plus|kling\s*ai)\b",
            re.I,
        ),
    ),
    (
        "ai_coding_writing",
        _("برنامه‌نویسی و آموزش"),
        re.compile(
            r"\b(cursor|copilot|github|windsurf|codeium|trae|augment|perplexity|poe"
            r"|character\.?ai|quillbot|grammarly|turnitin|scispace|consensus|elicit|jenni"
            r"|chatpdf|notion|linear|raycast|miro|beautiful\.?ai|tome|zapier|v0\.?dev"
            r"|n8n|replit|bolt|lovable|vercel|manus|genspark|kimi|deepseek|qwen|abacus"
            r"|monica|sider|merlin|harpa|blackbox|tabnine|jetbrain(?:s)?|kiro|wispr|ilovepdf"
            r"|railway|sentry|supabase|netlify|digitalocean|cloudflare|postman|obsidian|todoist"
            r"|airtable|asana|clickup|slack|granola|wordwall|textexpander|devin|warp\s*(?:pro|team|build|turbo)"
            r"|kahoot|quizlet|brainfm|duolingo|elsa|cambly|busuu|babbel|coursera|udemy"
            r"|datacamp|codecademy|skillshare|masterclass|scribd|everand|blinkist|headway"
            r"|coding|developer|programming|education|productivity)\b",
            re.I,
        ),
    ),
    (
        "design_editing",
        _("طراحی و تدوین"),
        re.compile(
            r"\b(capcut|adobe|photoshop|premiere|after\s*effects|illustrator|creative\s*cloud"
            r"|canva|figma|meitu|xingtu|wink|lightroom|picsart|remini|photoroom|remove\.?bg"
            r"|alight\s*motion|locket|fil\s*mora|davinci|coreldraw|sketch|framer|spline|mobbin"
            r"|envato|freepik|shutterstock|vecteezy|artlist|motion\s*array|epidemic\s*sound"
            r"|procreate|affinity|clip\s*studio|autodesk|autocad|3ds\s*max|cinema\s*4d"
            r"|solidworks|sketchup|design|video\s*edit(?:ing|or)?|photo\s*edit(?:ing|or)?)\b",
            re.I,
        ),
    ),
    (
        "streaming_media",
        _("فیلم و موسیقی"),
        re.compile(
            r"\b(youtube|ytb|netflix|spotify|apple\s*(?:music|tv|one|arcade)|tidal|qobuz|disney"
            r"|crunchyroll|hbo|prime\s*video|amazon\s*prime|paramount|hulu|peacock|espn"
            r"|dazn|iqiyi|wetv|youku|bilibili|viki|viu|kocowa|hotstar|sonyliv|zee5"
            r"|fpt\s*play|vieon|galaxy\s*play|twitch|soundcloud|deezer|plex|audible"
            r"|kindle|storytel|chess\.com|calm|headspace|strava|mubi|nebula|iptv"
            r"|streaming|entertainment|music|movies?)\b",
            re.I,
        ),
    ),
    (
        "gaming_giftcards",
        _("بازی و گیفت کارت"),
        re.compile(
            r"\b(steam|psn|playstation|ps\s*plus|xbox|game\s*pass|nintendo|eshop|roblox|robux"
            r"|valorant|riot\s*(?:points|games|pin)|league\s*of\s*legends|genshin|honkai"
            r"|pubg|free\s*fire|mobile\s*legends|call\s*of\s*duty|codm|fortnite|v-?bucks"
            r"|minecraft|ea\s*play|ubisoft|epic\s*games|battle\.net|blizzard|gift\s*cards?"
            r"|itunes|apple\s*gift|google\s*play|razer\s*gold|garena|exitlag|geforce\s*now"
            r"|boosteroid|faceit|cd\s*key|game\s*key|steam\s*wallet|amazon\s*gift"
            r"|gaming|games?)\b",
            re.I,
        ),
    ),
    (
        "verification_student",
        _("تأیید هویت و دانشجویی"),
        re.compile(
            r"\b(sheerid|unidays|id\.me|k12\s*(?:teacher|verify|verification)?|student\s*verif\w*"
            r"|teacher\s*verif\w*|veteran\s*verif\w*|military\s*verif\w*|verify\s*(?:link|service|bot|token|code)"
            r"|verification\s*(?:service|link|code|tool)|edu\s*mail|student\s*id\s*card)\b"
            r"|\.edu\b",
            re.I,
        ),
    ),
    (
        "social_messaging",
        _("اجتماعی و اداری"),
        re.compile(
            r"\b(telegram|tiktok|linkedin|x\s*premium|account\s*x\b|twitter|instagram"
            r"|facebook|discord|nitro|whatsapp|zoom|google\s*meet|microsoft|ms\s*365|office|365"
            r"|windows|onedrive|icloud|dropbox|mega\.nz|terabox|pcloud|tradingview|investing"
            r"|bloomberg|wsj|economist|nytimes|medium|substack|similarweb|semrush|ahrefs"
            r"|helium\s*10|shopify|social\s*media)\b",
            re.I,
        ),
    ),
    (
        "email_otp",
        _("ایمیل و شماره‌ی OTP"),
        re.compile(
            r"\b(gmail|googlemail|hotmail|outlook|apple\s*id|rent\s+(?:[\w/]+\s+)*otp"
            r"|receive\s+[\w/]+\s+otp)\b",
            re.I,
        ),
    ),
    (
        "vpn_security",
        _("VPN و امنیت"),
        re.compile(
            r"\b(vpn|nord(?:vpn)?|express(?:vpn)?|surfshark|purevpn|hma|pia|cyberghost"
            r"|proton|mullvad|windscribe|adguard|1password|bitwarden|dashlane|lastpass"
            r"|kaspersky|malwarebytes|eset|norton|mcafee|proxy|warp\+)\b",
            re.I,
        ),
    ),
)
# Sections checked before brand-level AI sections so API/credit SKUs are not swallowed
# into consumer subscription buckets.
_PRECEDENCE_SECTION_KEYS: tuple[str, ...] = ("ai_api_credits",)
SECTION_LABELS: dict[str, Any] = {
    **{key: label for key, label, _ in SECTIONS},
    "other": _("سایر"),
}
# A brand's own logo where the section is one brand, else a drawing of what it sells.
SECTION_LOGOS: dict[str, str] = {
    "chatgpt": "openai",
    "claude": "claude",
    "google_ai": "gemini",
    "grok": "grok",
}
SECTION_ICONS: dict[str, str] = {
    "ai_api_credits": "key",
    "ai_video_image": "movie",
    "ai_coding_writing": "terminal",
    "design_editing": "palette",
    "streaming_media": "play_circle",
    "gaming_giftcards": "sports_esports",
    "verification_student": "school",
    "social_messaging": "forum",
    "email_otp": "mail",
    "vpn_security": "vpn_lock",
    "other": "category",
}
LEGACY_SECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "editing_media": ("design_editing", "streaming_media"),
}
LEGACY_SECTION_LABELS: dict[str, Any] = {
    "editing_media": _("تدوین، طراحی و سرگرمی"),
}
SECTION_ORDER: dict[str, int] = {key: idx for idx, key in enumerate(SECTION_LABELS)}

WARRANTY_BUCKETS: tuple[tuple[str, Any], ...] = (
    ("days_28_plus", _("۲۸ روز و بیشتر")),
    ("full_term", _("تمام دوره")),
    ("days_8_27", _("۸ تا ۲۷ روز")),
    ("short", _("تا ۷ روز")),
    ("conditional", _("مشروط (توضیحات را ببینید)")),
    ("none", _("بدون گارانتی")),
    ("unknown", _("نامشخص (توضیحات را ببینید)")),
)
WARRANTY_LABELS: dict[str, Any] = dict(WARRANTY_BUCKETS)

PRODUCT_TYPE_LABELS: dict[str, Any] = {
    "account": _("اکانت آماده"),
    "slot": _("اسلات / دعوت به تیم"),
    "upgrade_account": _("ارتقای اکانت"),
    "upgrade": _("ارتقای اکانت"),
    "manual": _("سفارش دستی / تحویل با اطلاعات"),
    "code": _("کد لایسنس"),
    "invite": _("دعوت‌نامه"),
    "admin_ultra_invite": _("دعوت به اکانت Ultra"),
    "link": _("لینک فعال‌سازی"),
    "telegram_manual_order": _("سفارش دستی در تلگرام"),
}
# A type a supplier invented since. Its raw code tells the operator nothing, so the row says
# only that it is another one, and the filter keeps all of them under one choice.
OTHER_PRODUCT_TYPE = "other_types"
OTHER_PRODUCT_TYPE_LABEL = _("سایر")


def product_type_label(product_type: str) -> str:
    if not product_type:
        return ""
    return str(PRODUCT_TYPE_LABELS.get(product_type, OTHER_PRODUCT_TYPE_LABEL))


# The marks Telegram takes in a message. Suppliers send them inside an offer's description.
_MESSAGE_MARKS = re.compile(
    r"</?(?:a|b|blockquote|br|code|del|em|i|ins|pre|s|span|strike|strong|tg-emoji|tg-spoiler|u)"
    r"(?:\s[^<>]*)?/?>",
    re.IGNORECASE,
)
_MESSAGE_LINK = re.compile(
    r"<a\s[^<>]*href=[\"']([^\"'<>]*)[\"'][^<>]*>(.*?)</a>", re.IGNORECASE | re.DOTALL
)


def readable_description(text: str) -> str:
    """A supplier's description as text a person reads, with the address of every link kept.

    The result is plain text, not safe markup: a template still escapes it."""

    def link(match: re.Match[str]) -> str:
        address, words = match[1], match[2]
        return words if address in words else f"{words} ({address})"

    return unescape_html(_MESSAGE_MARKS.sub("", _MESSAGE_LINK.sub(link, text)))


def product_types_named_like(product_type: str) -> list[str]:
    """The codes one choice of the type filter stands for: suppliers write one type two ways."""
    label = PRODUCT_TYPE_LABELS.get(product_type)
    if label is None:
        return [product_type]
    return [key for key, other in PRODUCT_TYPE_LABELS.items() if str(other) == str(label)]


ACCESS_TYPE_LABELS: dict[str, Any] = {
    "private": _("اختصاصی"),
    "shared": _("اشتراکی"),
    "family_invite": _("دعوت خانواده"),
    "upgrade": _("ارتقا روی اکانت مشتری"),
    "ready_account": _("اکانت آماده"),
    "buyer_account": _("فعال‌سازی روی اکانت مشتری"),
    "shared_access": _("دسترسی اشتراکی"),
    "activation_link": _("لینک فعال‌سازی"),
    "license_key": _("کد لایسنس"),
    "api_key": _("کلید API"),
}

# On these pages a supplier's item is an offer; «محصول» is what the shop itself sells.
CHANGE_KIND_LABELS: dict[str, Any] = {
    **dict(SupplierItemChange.Kind.choices),
    SupplierItemChange.Kind.ADDED: _("پیشنهاد جدید"),
}

STOCK_LABELS: dict[str, Any] = {
    "in_stock": _("موجود"),
    "manual": _("تحویل دستی"),
    "out_of_stock": _("ناموجود"),
    "unknown": _("نامشخص"),
}

_BRAND_BADGES: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(r"\b(openrouter|deepseek|vertex\s*ai|api\s*(?:key|credit|relay))\b", re.I),
        "api",
        "AP",
        "amber",
    ),
    (
        re.compile(
            r"\b(chatgpt|openai|sora|codex|gpt\s*(?:plus|pro|team|go|business|4o?|5))\b", re.I
        ),
        "openai",
        "GP",
        "emerald",
    ),
    (re.compile(r"\b(claude|anthropic)\b", re.I), "claude", "CL", "amber"),
    (
        re.compile(r"\b(gemini|google|veo|antigravity|ultra|gmail)\b", re.I),
        "google",
        "GG",
        "cobalt",
    ),
    (re.compile(r"\b(grok|supergrok|xai)\b", re.I), "grok", "GK", "slate"),
    (
        re.compile(
            r"\b(kling|pixverse|runway|heygen|higgsfield|minimax|open\s*art|krea|suno|lovart|midjourney)\b",
            re.I,
        ),
        "media-ai",
        "AI",
        "plum",
    ),
    (re.compile(r"\b(eleven\s*labs?|elevanlabs|elevenslabs)\b", re.I), "eleven", "EL", "plum"),
    (
        re.compile(r"\b(cursor|github|copilot|jetbrain|kiro|windsurf|replit|lovable|v0)\b", re.I),
        "dev",
        "DV",
        "indigo",
    ),
    (
        re.compile(
            r"\b(canva|figma|adobe|photoshop|premiere|capcut|meitu|xingtu|envato|freepik)\b", re.I
        ),
        "design",
        "DS",
        "teal",
    ),
    (
        re.compile(r"\b(youtube|netflix|spotify|disney|crunchyroll|apple\s*music|tidal)\b", re.I),
        "stream",
        "MD",
        "rose",
    ),
    (
        re.compile(
            r"\b(steam|playstation|psn|xbox|nintendo|roblox|valorant|genshin|pubg|razer|itunes|gift\s*card)\b",
            re.I,
        ),
        "gaming",
        "GM",
        "indigo",
    ),
    (
        re.compile(r"\b(sheerid|unidays|id\.me|k12|student\s*verif\w*)\b", re.I),
        "verify",
        "ID",
        "teal",
    ),
    (
        re.compile(r"\b(telegram|tiktok|linkedin|microsoft|office|windows)\b", re.I),
        "social",
        "TG",
        "sky",
    ),
    (
        re.compile(r"\b(vpn|nord|express|surfshark|purevpn|hma|kaspersky)\b", re.I),
        "vpn",
        "VP",
        "indigo",
    ),
)

_NO_WARRANTY_RE = re.compile(
    r"\b(?:no\s*warranty|without\s*warranty|no\s*bh|not\s*warrant(?:ied|ed))\b", re.I
)
_EXCLUSION_RE = re.compile(
    r"\b(?:no\s+warranty\s+(?:for|if|on)|not\s+covered|not\s+responsible\s+if"
    r"|void\s+(?:the\s+)?warranty|will\s+not\s+warranty"
    r"|immediate\s+kick\s*\+\s*no\s+warranty"
    r"|loss\s+of\s+benefits\s+and\s+no\s+warranty)\b",
    re.I,
)
_MISUSE_NOUN_FOLLOW = (
    r"(?!\s+(?:violat\w*|abuse\w*|misuse\w*|delet\w*|shar\w*|chang\w*"
    r"|login|access|info\w*|detail\w*|breach\w*|tamper\w*|password|email|2fa|region|ban\w*|leak\w*))"
)
_WHOLE_OFFER_DENIAL_RE = re.compile(
    r"\b(?:no\s+warranty|without\s+warranty|not\s+warrant(?:ied|ed)|not\s+covered)\s+"
    r"(?:for|on|of)\s+(?:"
    r"(?:(?:this|the|these|all|any|purchased|entire|whole)\s+)*"
    r"(?:products?|items?|plans?|packages?|orders?|purchases?|subscriptions?|"
    r"services?|accounts?|slots?|offers?)\b"
    + _MISUSE_NOUN_FOLLOW
    + r"|(?:all|any|everything|anything|it|this|that)\b"
    r"(?=\s*(?:$|[.,;!?)]|\b(?:at\s+all|whatsoever|period|even)\b)))",
    re.I,
)
_TARGET_QUALIFIER_SPLIT_RE = re.compile(
    r"\s*(?:[:(]|\s+[–—-]\s+)"
    r"|\b(?:even\s+if|even\s+when|even\s+without|regardless\s+of|despite|although"
    r"|due\s+to|because\s+of|caused\s+by|including|incl\.?|such\s+as|especially"
    r"|in\s+particular|for\s+example|for\s+instance|e\.g\.?|i\.e\.?|notably|whether)\b",
    re.I,
)
_MISUSE_ACTION_RE = re.compile(
    r"\b(?:violat\w*|abuse\w*|misuse\w*|delet\w*|tamper\w*|breach\w*"
    r"|shar(?:e|ed|ing)\b|prohibit\w*|forbidden|forgot\w*|forget\w*|voluntar\w*"
    r"|(?:password|email|2fa|region|info(?:rmation)?|detail|login)\s+chang\w*"
    r"|chang\w*\s+(?:the\s+)?(?:password|email|2fa|region|account\s+info\w*|login|details?)"
    r"|account\s+(?:delet\w*|shar\w*|chang\w*|violat\w*|abuse\w*|misuse\w*|tamper\w*|breach\w*)"
    r"|leav\w*\s+(?:the\s+)?(?:family|group)"
    r"|multiple\s+devices?|too\s+many\s+devices?|frequent\s+(?:access|login)"
    r"|wrong\s+pass\w*|third[- ]party|customer\s+cards?|payment\s+methods?"
    r"|region\s+errors?|unused\s+(?:videos?|balance|credits?)|eligibilit\w*)\b",
    re.I,
)
_MISUSE_CAVEAT_RE = re.compile(
    r"\b(?:violat\w*|abuse\w*|misuse\w*|immediate\s+kick|kick\w*\s+from|delet\w*"
    r"|prohibit\w*|forbidden|forgot\w*|forget\w*|voluntar\w*"
    r"|frequent\s+(?:access|login)|multiple\s+devices?|too\s+many\s+devices?"
    r"|changing\s+(?:the\s+)?(?:password|email|2fa|region)|changes\s+account\s+information"
    r"|change[sd]?\s+(?:the\s+)?(?:password|email|2fa|region|account\s+information)"
    r"|(?:password|email|2fa|region)\s+(?:is\s+|was\s+|got\s+)?changed"
    r"|leaving\s+(?:the\s+)?(?:family|group)|leave\s+(?:the\s+)?(?:family|group)"
    r"|unused\s+(?:videos?|balance|credits?)|region\s+errors?|eligibilit\w*"
    r"|customer\s+cards?|payment\s+methods?|third[- ]party|wrong\s+pass"
    r"|beyond\s+(?:the\s+)?committed\s+scope|outside\s+the\s+above|besides\s+the\s+two"
    r"|other\s+errors\s+(?:outside|beyond|besides)"
    r"|void\s+(?:the\s+)?warranty|not\s+responsible\s+if|loss\s+of\s+benefits"
    r"|cases\s+not\s+covered)\b",
    re.I,
)
_DENIAL_FOR_TARGET_RE = re.compile(
    r"\b(?:no\s+warranty|without\s+warranty|not\s+warrant(?:ied|ed)|not\s+covered)\s+"
    r"(?:for|on)\s+([^.!?,;)\]]+)",
    re.I,
)
_SUBJECT_NOT_COVERED_RE = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9 &.+/-]{0,60}?)\s+(?:is|are)\s+not\s+covered\b",
    re.I,
)
# The patterns here try every place inside a gap and a row of dots, so neither may be long.
_WIDE_GAP_RE = re.compile(r"\s{9,}")
_SENTENCE_SPLIT_RE = re.compile(r"[;|]+|(?<!\.)\.+\s+")
_CLAUSE_SPLIT_RE = re.compile(r"[,/]+|\s+[–—-]\s+|\)\s*\(|\s*\(")
_GENERIC_DENIAL_TOKENS = frozenset(
    {
        "for",
        "on",
        "of",
        "the",
        "and",
        "or",
        "in",
        "to",
        "with",
        "by",
        "from",
        "under",
        "at",
        "as",
        "is",
        "are",
        "be",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "them",
        "all",
        "any",
        "everything",
        "anything",
        "nothing",
        "else",
        "other",
        "others",
        "entire",
        "whole",
        "full",
        "purchased",
        "product",
        "products",
        "item",
        "items",
        "plan",
        "plans",
        "package",
        "packages",
        "order",
        "orders",
        "purchase",
        "purchases",
        "subscription",
        "subscriptions",
        "service",
        "services",
        "account",
        "accounts",
        "acc",
        "slot",
        "slots",
        "offer",
        "offers",
        "key",
        "keys",
        "link",
        "links",
        "code",
        "codes",
        "cdk",
        "buyer",
        "buyers",
        "customer",
        "customers",
        "user",
        "users",
        "member",
        "members",
        "refund",
        "refunds",
        "replacement",
        "replacements",
        "warranty",
        "issue",
        "issues",
        "error",
        "errors",
        "problem",
        "problems",
        "failure",
        "failures",
        "ban",
        "bans",
        "lock",
        "locks",
        "downgrade",
        "downgrades",
        "dead",
        "activation",
        "delivery",
        "usage",
        "use",
        "loss",
        "expiration",
        "expiry",
        "login",
        "version",
        "ver",
        "number",
        "numbers",
        "verification",
        "tool",
        "tools",
        "etc",
        "plus",
        "pro",
        "max",
        "ultra",
        "vip",
        "sale",
        "basic",
        "starter",
        "standard",
        "premium",
        "team",
        "business",
        "personal",
        "family",
        "official",
        "new",
        "old",
        "free",
        "trial",
        "month",
        "months",
        "day",
        "days",
        "year",
        "years",
        "hour",
        "hours",
    }
)
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_DURATION_TOKEN_RE = re.compile(r"^\d+[hdmy]$", re.I)
_LEADING_NUMBER_RE = re.compile(r"^\d+[.)]\s*")
_FULL_WARRANTY_RE = re.compile(
    r"\b(?:full\s+warranty|warranty\s*:?\s*full(?:\s+package|\s+duration|\s+time)?)\b", re.I
)
_DURATION_WARRANTY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(\d+)\s*(?:-\s*)?(?:days?|d)\s+warranty\b", re.I), "d"),
    (re.compile(r"\bwarranty\s*:?\s*(\d+)\s*(?:-\s*)?(?:days?|d)\b", re.I), "d"),
    (re.compile(r"\bfull\s+(\d+)\s*(?:-\s*)?(?:days?|d)\s+warranty\b", re.I), "d"),
    (re.compile(r"\b(\d+)\s*(?:-\s*)?(?:months?|m)\s+warranty\b", re.I), "m"),
    (re.compile(r"\bwarranty\s*:?\s*(\d+)\s*(?:-\s*)?(?:months?|m)\b", re.I), "m"),
    (re.compile(r"\b(\d+)\s*(?:-\s*)?(?:years?|y)\s+warranty\b", re.I), "y"),
    (re.compile(r"\bwarranty\s*:?\s*(\d+)\s*(?:-\s*)?(?:years?|y)\b", re.I), "y"),
    (re.compile(r"\b(\d+)\s*(?:-\s*)?(?:hours?|h)\s+warranty\b", re.I), "h"),
    (re.compile(r"\bwarranty\s*:?\s*(\d+)\s*(?:-\s*)?(?:hours?|h)\b", re.I), "h"),
    (re.compile(r"\bbh\s*(\d+)\s*([hdmy])\b", re.I), "unit"),
)
_WARRANTY_LINE_RE = re.compile(r"warranty|bảo\s*hành|\bbh\b", re.I)


@dataclass(frozen=True)
class WarrantyInfo:
    bucket: str
    summary: str
    min_days: int | None = None


class SupplierFeedError(Exception):
    def __init__(self, code: str, *, wait_seconds: int | None = None, detail: str = "") -> None:
        self.code = code
        self.wait_seconds = wait_seconds
        self.detail = detail
        super().__init__(code)


class SupplierNotConfiguredError(SupplierFeedError):
    def __init__(self) -> None:
        super().__init__("not_configured")


class SupplierRefreshInProgressError(SupplierFeedError):
    def __init__(self) -> None:
        super().__init__("refresh_in_progress")


class SupplierCooldownError(SupplierFeedError):
    def __init__(self, wait_seconds: int) -> None:
        super().__init__("cooldown", wait_seconds=wait_seconds)


class SupplierRateLimitError(SupplierFeedError):
    def __init__(self, wait_seconds: int) -> None:
        super().__init__("rate_limited", wait_seconds=wait_seconds)


def error_message(code: str, *, wait_seconds: int | None = None) -> str:
    if code == "refresh_in_progress" and updates_are_off():
        # Nothing runs then: the refresh asked for before is still waiting for the program.
        return gettext("این فهرست از قبل در صف به‌روزرسانی است.")
    base = str(ERROR_MESSAGES.get(code, ERROR_MESSAGES["upstream_error"]))
    if wait_seconds and wait_seconds > 0 and code in {"cooldown", "rate_limited"}:
        unit = gettext("ثانیه")
        if wait_seconds >= 3600:
            hours = (wait_seconds + 3599) // 3600
            wait_text = f"{formatting.to_panel_digits(hours)} {gettext('ساعت')}"
        elif wait_seconds >= 60:
            minutes = (wait_seconds + 59) // 60
            wait_text = f"{formatting.to_panel_digits(minutes)} {gettext('دقیقه')}"
        else:
            wait_text = f"{formatting.to_panel_digits(wait_seconds)} {unit}"
        return f"{base} ({gettext('زمان انتظار')}: {wait_text})"
    return base


def explain_error(code: str, detail: str = "", *, wait_seconds: int | None = None) -> str:
    """The sentence for the operator: the exact reason where it is known, else the general one."""
    reason, _space, about = detail.partition(" ")
    kind, _colon, value = reason.partition(":")
    values: dict[str, Any] = {}
    if kind == "http":
        values["status"] = formatting.to_panel_digits(value)
        template = ERROR_DETAILS.get(reason) or ERROR_DETAILS.get(reason[:6])
    elif kind == "skipped":
        count, _slash, total = value.partition("/")
        values = {
            "count": formatting.to_panel_digits(count),
            "total": formatting.to_panel_digits(total),
        }
        template = ERROR_DETAILS["repeated" if about == "repeated" else "skipped"]
        value = about.removeprefix("field:")
    else:
        template = ERROR_DETAILS.get(kind)
    if code == "rate_limited" or template is None:
        return error_message(code, wait_seconds=wait_seconds)
    values["field"] = _FIELD_LABELS.get(value, value)
    return str(template) % values


def snapshot_error(row: SupplierSnapshot, *, wait_seconds: int | None = None) -> str:
    """Why the last refresh of this supplier failed, or nothing."""
    if not row.last_error_code:
        return ""
    return explain_error(row.last_error_code, row.last_error_detail, wait_seconds=wait_seconds)


def _subprocess_env() -> dict[str, str]:
    env: dict[str, str] = {"PYTHONUTF8": "1"}
    for key in _SAFE_SUBPROCESS_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    return env


def fetch_upstream_products(
    *,
    url: str,
    header_name: str,
    api_key: str,
    auth_prefix: str = "",
    auth_scheme: str = "",
    api_secret: str = "",
    query_params: dict[str, str | int] | None = None,
    timeout: float | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
    packed: bool = True,
) -> UpstreamResponse:
    """Fetch a supplier endpoint via a short-lived stdlib subprocess.

    Enforces an authoritative wall-clock deadline across DNS, TLS, slow headers,
    and slow body reads, gives up earlier on a connection gone silent, and passes
    credentials strictly over stdin.
    """
    effective_timeout = float(
        timeout if timeout is not None else getattr(settings, "SUPPLIER_API_TIMEOUT", 12.0)
    )
    payload_dict: dict[str, Any] = {
        "url": url,
        "header_name": header_name,
        "api_key": api_key,
        "auth_prefix": auth_prefix,
        "auth_scheme": auth_scheme,
        "api_secret": api_secret,
        "max_bytes": max_bytes,
        "packed": packed,
        "timeout": min(effective_timeout, SILENCE_TIMEOUT_SECONDS),
        "proxy": https.proxy_to(urlsplit(url).hostname or ""),
    }
    if query_params is not None:
        payload_dict["query_params"] = query_params
    stdin_payload = json.dumps(payload_dict).encode("utf-8")

    # Fixed interpreter and internal fetch script, no shell, credentials on stdin only.
    proc = subprocess.Popen(  # noqa: S603  # nosec B603
        [sys.executable, str(_FETCH_SCRIPT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_subprocess_env(),
    )
    try:
        stdout_bytes, _ = proc.communicate(input=stdin_payload, timeout=effective_timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        return UpstreamResponse(error_code="timeout", detail="timeout")
    except OSError:
        proc.kill()
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        return UpstreamResponse(error_code="upstream_error")

    if not stdout_bytes:
        return UpstreamResponse(error_code="upstream_error")
    try:
        result = json.loads(stdout_bytes.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return UpstreamResponse(error_code="upstream_error")
    if not isinstance(result, dict):
        return UpstreamResponse(error_code="upstream_error")

    error_code = str(result.get("error_code") or "")
    status = int(result.get("status") or 0)
    retry_after = str(result.get("retry_after") or "")
    if error_code:
        return UpstreamResponse(
            status=status,
            retry_after=retry_after,
            error_code=error_code,
            detail=str(result.get("detail") or ""),
        )
    body_b64 = result.get("body_b64")
    if not isinstance(body_b64, str):
        return UpstreamResponse(status=status, error_code="upstream_error")
    try:
        body = base64.b64decode(body_b64.encode("ascii"), validate=True)
    except ValueError, UnicodeEncodeError:
        return UpstreamResponse(status=status, error_code="upstream_error")
    return UpstreamResponse(status=status, body=body)


def parse_retry_after(header_value: str, *, now: datetime | None = None) -> int:
    """Parse RFC 9110 Retry-After (delta-seconds or HTTP-date); fallback to 60s."""
    raw = (header_value or "").strip()
    if not raw:
        return FALLBACK_RETRY_AFTER_SECONDS
    if raw.isascii() and raw.isdigit():
        nonzero = raw.lstrip("0")
        if not nonzero:
            return FALLBACK_RETRY_AFTER_SECONDS
        if len(nonzero) > 10:
            return MAX_RETRY_AFTER_SECONDS
        return min(int(nonzero), MAX_RETRY_AFTER_SECONDS)
    if len(raw) > 128:
        return FALLBACK_RETRY_AFTER_SECONDS
    try:
        parsed = parsedate_to_datetime(raw)
    except TypeError, ValueError, IndexError, OverflowError:
        return FALLBACK_RETRY_AFTER_SECONDS
    if parsed is None:
        return FALLBACK_RETRY_AFTER_SECONDS
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    ref = now or timezone.now()
    delta = int((parsed.astimezone(UTC) - ref.astimezone(UTC)).total_seconds())
    if delta <= 0:
        return FALLBACK_RETRY_AFTER_SECONDS
    return min(delta, MAX_RETRY_AFTER_SECONDS)


def owner_waits_until(row: SupplierSnapshot) -> datetime | None:
    """When the owner may ask a supplier again that wants to be left alone: after a minute at the
    most. The scheduled reads keep to the whole wait."""
    if row.retry_after_until is None or row.last_error_at is None:
        return row.retry_after_until
    minute = timedelta(seconds=FALLBACK_RETRY_AFTER_SECONDS)
    return min(row.retry_after_until, row.last_error_at + minute)


def _note_failure(row: SupplierSnapshot, code: str, at: datetime, *, detail: str = "") -> None:
    row.last_error_code = code
    row.last_error_detail = detail[:80]
    row.last_error_at = at


def _clear_claim(row: SupplierSnapshot) -> None:
    row.refresh_token = _EMPTY_CLAIM
    row.refresh_expires_at = None


def _has_active_claim(row: SupplierSnapshot, now: datetime) -> bool:
    """True while a queued (null-expiry) or unexpired running claim is held."""
    return bool(row.refresh_token) and (
        row.refresh_expires_at is None or row.refresh_expires_at > now
    )


def _get_or_create_locked_snapshot(key: str = SNAPSHOT_KEY) -> SupplierSnapshot:
    """Lock the named supplier snapshot row inside an active atomic block.

    When creating a brand-new row, acquires `SupplierSettings` first (matching the
    global `SupplierSettings -> SupplierSnapshot -> SupplierRefreshJob` lock order)
    and initializes `usdt_rate_toman` + `rate_mirrored` from the live shared rate so
    an implicit first fetch never looks like an old-image rate clear. A supplier deleted in the
    panel is never created again here.
    """
    row = SupplierSnapshot.objects.select_for_update(no_key=True).filter(key=key).first()
    if row is not None:
        return row
    settings_row = _get_or_create_locked_settings()
    row = SupplierSnapshot.objects.select_for_update(no_key=True).filter(key=key).first()
    if row is not None:
        return row
    if key in (settings_row.removed_suppliers or {}):
        raise SupplierNotConfiguredError()
    try:
        with transaction.atomic():
            SupplierSnapshot.objects.create(
                key=key,
                usdt_rate_toman=settings_row.usdt_rate_toman,
                rate_mirrored=settings_row.mirrored_rate_synced,
            )
    except IntegrityError:
        pass
    return SupplierSnapshot.objects.select_for_update(no_key=True).get(key=key)


def list_suppliers() -> list[SupplierSnapshot]:
    """Return all configured supplier profiles in operator display order."""
    return list(SupplierSnapshot.objects.defer("avatar_data", "items").order_by("sort_order", "id"))


def get_snapshot(key: str = SNAPSHOT_KEY) -> SupplierSnapshot | None:
    return SupplierSnapshot.objects.defer("avatar_data", "items").filter(key=key).first()


_ALLOWED_AVATAR_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})


def get_supplier_avatar(key: str) -> tuple[bytes, str] | None:
    """Return private re-encoded avatar bytes and MIME type for one supplier."""
    row = SupplierSnapshot.objects.filter(key=key).values_list("avatar_data", "avatar_mime").first()
    if row is None:
        return None
    raw_data, mime = row
    if not raw_data or mime not in _ALLOWED_AVATAR_MIMES:
        return None
    return bytes(raw_data), str(mime)


def configured_connections() -> dict[str, SupplierConnection]:
    """Return all configured read-only supplier connections keyed by exact `SupplierSnapshot.key`."""
    from urllib.parse import parse_qsl

    raw_map = getattr(settings, "SUPPLIER_CONNECTIONS", None)
    connections: dict[str, SupplierConnection] = {}
    if isinstance(raw_map, dict):
        for profile_key, entry in raw_map.items():
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("products_url", "") or "").strip()
            api_key = str(entry.get("api_key", "") or "").strip()
            adapter = str(entry.get("adapter", "") or "").strip()
            if not (profile_key and url and api_key and adapter):
                continue
            raw_sq = entry.get("static_query", "")
            static_query: tuple[tuple[str, str], ...] = ()
            if isinstance(raw_sq, str) and raw_sq.strip():
                static_query = tuple(parse_qsl(raw_sq.strip(), keep_blank_values=False))
            elif isinstance(raw_sq, (list, tuple)):
                static_query = tuple((str(k), str(v)) for k, v in raw_sq)
            connections[str(profile_key)] = SupplierConnection(
                profile_key=str(profile_key),
                adapter=adapter,
                products_url=url,
                balance_url=str(entry.get("balance_url", "") or "").strip(),
                api_key=api_key,
                api_secret=str(entry.get("api_secret", "") or "").strip(),
                auth_header=str(entry.get("auth_header", "") or "X-Api-Key").strip(),
                auth_scheme=str(entry.get("auth_scheme", "") or "header").strip().lower(),
                catalog_mode=str(entry.get("catalog_mode", "") or "full").strip().lower(),
                default_currency=str(entry.get("default_currency", "") or "").strip().upper(),
                static_query=static_query,
            )

    if SNAPSHOT_KEY not in connections:
        legacy_url = str(getattr(settings, "SUPPLIER_PRODUCTS_URL", "") or "").strip()
        legacy_key = str(getattr(settings, "SUPPLIER_API_KEY", "") or "").strip()
        if legacy_url and legacy_key:
            connections[SNAPSHOT_KEY] = SupplierConnection(
                profile_key=SNAPSHOT_KEY,
                adapter="buyer_envelope_v2",
                products_url=legacy_url,
                balance_url=str(getattr(settings, "SUPPLIER_BALANCE_URL", "") or "").strip(),
                api_key=legacy_key,
                auth_header=str(
                    getattr(settings, "SUPPLIER_API_KEY_HEADER", "X-Api-Key") or "X-Api-Key"
                ).strip(),
                auth_scheme="header",
                catalog_mode="full",
            )
    return connections


def get_connection_for(key: str) -> SupplierConnection | None:
    return configured_connections().get(key)


def removed_suppliers() -> dict[str, str]:
    """The suppliers deleted in the panel whose connection the server still has, with their names."""
    removed = SupplierSettings.objects.values_list("removed_suppliers", flat=True).first() or {}
    return {key: removed[key] for key in configured_connections() if key in removed}


def list_configured_keys() -> list[str]:
    """The connected suppliers of the shop, without the ones deleted in the panel."""
    removed = removed_suppliers()
    return [key for key in configured_connections() if key not in removed]


def updates_are_off() -> bool:
    """The program that reads the suppliers' lists is off, so a refresh would wait for ever.
    A shop without a connection reads no list, and nothing is off there."""
    return bool(configured_connections()) and workers.is_off(workers.SUPPLIERS)


def all_configured_secret_tokens() -> tuple[str, ...]:
    """Return every configured supplier secret across all slots for cross-slot echo defense."""
    import os
    from urllib.parse import quote, quote_plus

    seen: dict[str, None] = {}

    def _add(raw: Any) -> None:
        token = str(raw or "").strip()
        if not token:
            return
        seen[token] = None
        if token.lower().startswith("bearer "):
            bare = token[7:].strip()
            if bare:
                seen[bare] = None
        else:
            seen[f"Bearer {token}"] = None
        enc = quote(token, safe="")
        if enc and enc != token:
            seen[enc] = None
        enc_plus = quote_plus(token)
        if enc_plus and enc_plus != token:
            seen[enc_plus] = None

    for conn in configured_connections().values():
        for tok in conn.secret_tokens:
            _add(tok)
    _add(getattr(settings, "SUPPLIER_API_KEY", ""))
    _add(os.environ.get("SUPPLIER_API_KEY", ""))
    for env_key, env_val in os.environ.items():
        if env_key.startswith("SUPPLIER_SLOT_") and env_key.endswith(("_API_KEY", "_API_SECRET")):
            _add(env_val)
    return tuple(seen.keys())


def is_api_configured_for(key: str) -> bool:
    """True when the exact profile key is bound to a configured `.env` supplier slot."""
    return get_connection_for(key) is not None


def _clean_profile_text(raw: str, *, max_len: int, field_label: Any, required: bool = False) -> str:
    text = (raw or "").strip()
    if "\x00" in text:
        raise ValidationError(
            _("%(field)s کاراکتر غیرمجاز دارد. دوباره آن را بنویسید.") % {"field": field_label}
        )
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValidationError(
            _("%(field)s کاراکتر غیرمجاز دارد. دوباره آن را بنویسید.") % {"field": field_label}
        ) from None
    if required and not text:
        raise ValidationError(_("%(field)s را وارد کنید.") % {"field": field_label})
    if len(text) > max_len:
        raise ValidationError(
            _("%(field)s خیلی طولانی است. کوتاه‌ترش کنید.") % {"field": field_label}
        )
    return text


def _reserved_supplier_keys() -> set[str]:
    """Keys owned by `.env` API slots (plus `primary`) that manual creation may never claim."""
    return {SNAPSHOT_KEY, *configured_connections().keys()}


def _next_supplier_key(preferred_name: str) -> str:
    """Generate a unique safe ASCII slug key without claiming primary or any configured API slot."""
    reserved = _reserved_supplier_keys()
    raw_slug = re.sub(r"[^a-z0-9]+", "-", preferred_name.lower()).strip("-")[:24]
    base = (
        raw_slug
        if raw_slug and raw_slug not in reserved and _SUPPLIER_KEY_RE.fullmatch(raw_slug)
        else "supplier"
    )
    if base not in reserved and not SupplierSnapshot.objects.filter(key=base).exists():
        return base
    for idx in range(2, 1000):
        candidate = f"{base[:26]}-{idx}"
        if (
            candidate not in reserved
            and not SupplierSnapshot.objects.filter(key=candidate).exists()
        ):
            return candidate
    while True:
        candidate = f"s-{uuid.uuid4().hex[:12]}"
        if (
            candidate not in reserved
            and not SupplierSnapshot.objects.filter(key=candidate).exists()
        ):
            return candidate


def create_supplier(
    *,
    display_name: str,
    kind: str,
    handle: str = "",
    external_id: str = "",
    language: str = "",
    notes: str = "",
    avatar: Any = None,
    key: str = "",
) -> SupplierSnapshot:
    """Create a validated manual supplier profile row without claiming any `.env` slot."""
    clean_name = _clean_profile_text(
        display_name, max_len=120, field_label=_("نام تأمین‌کننده"), required=True
    )
    clean_kind = (kind or SupplierSnapshot.Kind.TELEGRAM_BOT).strip()
    if clean_kind not in SupplierSnapshot.Kind.values:
        raise ValidationError(_("نوع تأمین‌کننده معتبر نیست."))
    clean_handle = _clean_profile_text(handle, max_len=160, field_label=_("شناسه یا آدرس"))
    clean_ext = _clean_profile_text(external_id, max_len=64, field_label=_("شناسه‌ی عددی"))
    clean_lang = _clean_profile_text(language, max_len=24, field_label=_("زبان"))
    clean_notes = _clean_profile_text(notes, max_len=2000, field_label=_("توضیحات"))

    reserved = _reserved_supplier_keys()
    cleaned_key = key.strip().lower()
    if cleaned_key:
        if cleaned_key in reserved or not _SUPPLIER_KEY_RE.fullmatch(cleaned_key):
            raise ValidationError(_("کلید تأمین‌کننده باید فقط شامل حروف انگلیسی و عدد باشد."))
    else:
        cleaned_key = _next_supplier_key(clean_name or clean_handle)

    avatar_data = b""
    avatar_mime = ""
    avatar_sha256 = ""
    if avatar:
        avatar_data, avatar_mime, avatar_sha256 = encode_private_avatar(avatar)

    reconcile_legacy_rate_if_needed()
    with transaction.atomic():
        settings_row = _get_or_create_locked_settings()
        existing_count = SupplierSnapshot.objects.count()
        removed = dict(settings_row.removed_suppliers or {})
        if removed.pop(cleaned_key, None) is not None:
            # A deleted supplier had this key, and its connection has left the server since.
            settings_row.removed_suppliers = removed
            settings_row.save(update_fields=["removed_suppliers", "updated_at"])
        row = SupplierSnapshot(
            key=cleaned_key,
            display_name=clean_name,
            kind=clean_kind,
            handle=clean_handle,
            external_id=clean_ext,
            language=clean_lang,
            notes=clean_notes,
            avatar_data=avatar_data,
            avatar_mime=avatar_mime,
            avatar_sha256=avatar_sha256,
            usdt_rate_toman=settings_row.usdt_rate_toman,
            rate_mirrored=settings_row.mirrored_rate_synced,
            catalog_mode=SupplierSnapshot.CatalogMode.MANUAL,
            sort_order=(existing_count + 1) * 10,
        )
        row.full_clean()
        row.save()
        return row


@transaction.atomic
def delete_supplier(key: str) -> str | None:
    """Delete a supplier with all that was read from it, and say what it was called.

    Its connection stays in the server's settings, out of the panel's reach, so the key is noted:
    the next refresh of every list would bring the supplier back.
    """
    from apps.catalog import supplier_watch

    settings_row = _get_or_create_locked_settings()
    row = SupplierSnapshot.objects.select_for_update(no_key=True).filter(key=key).first()
    if row is None:
        return None
    supplier_watch.remove_supplier_links(row.pk)
    if is_api_configured_for(key):
        settings_row.removed_suppliers = {**(settings_row.removed_suppliers or {}), key: row.label}
        settings_row.save(update_fields=["removed_suppliers", "updated_at"])
    row.delete()
    return row.label


@transaction.atomic
def restore_supplier(key: str) -> bool:
    """Take a deleted supplier back under its name. Its list comes with the next refresh."""
    settings_row = _get_or_create_locked_settings()
    removed = dict(settings_row.removed_suppliers or {})
    if key not in removed:
        return False
    name = removed.pop(key)
    settings_row.removed_suppliers = removed
    settings_row.save(update_fields=["removed_suppliers", "updated_at"])
    row = _get_or_create_locked_snapshot(key)
    row.display_name = name
    row.save(update_fields=["display_name"])
    return True


def update_supplier_profile(
    key: str,
    *,
    display_name: str,
    kind: str,
    handle: str = "",
    external_id: str = "",
    language: str = "",
    notes: str = "",
    avatar: Any = None,
    clear_avatar: bool = False,
) -> SupplierSnapshot:
    """Update only profile metadata under row lock so concurrent refreshes/rates stay intact."""
    clean_name = _clean_profile_text(
        display_name, max_len=120, field_label=_("نام تأمین‌کننده"), required=True
    )
    clean_kind = (kind or SupplierSnapshot.Kind.TELEGRAM_BOT).strip()
    if clean_kind not in SupplierSnapshot.Kind.values:
        raise ValidationError(_("نوع تأمین‌کننده معتبر نیست."))
    clean_handle = _clean_profile_text(handle, max_len=160, field_label=_("شناسه یا آدرس"))
    clean_ext = _clean_profile_text(external_id, max_len=64, field_label=_("شناسه‌ی عددی"))
    clean_lang = _clean_profile_text(language, max_len=24, field_label=_("زبان"))
    clean_notes = _clean_profile_text(notes, max_len=2000, field_label=_("توضیحات"))

    encoded_avatar: tuple[bytes, str, str] | None = None
    if avatar:
        encoded_avatar = encode_private_avatar(avatar)

    with transaction.atomic():
        row = _get_or_create_locked_snapshot(key)
        row.display_name = clean_name
        row.kind = clean_kind
        row.handle = clean_handle
        row.external_id = clean_ext
        row.language = clean_lang
        row.notes = clean_notes
        updated_fields = ["display_name", "kind", "handle", "external_id", "language", "notes"]
        if encoded_avatar is not None:
            row.avatar_data, row.avatar_mime, row.avatar_sha256 = encoded_avatar
            updated_fields.extend(["avatar_data", "avatar_mime", "avatar_sha256"])
        elif clear_avatar and (row.avatar_sha256 or row.avatar_data):
            row.avatar_data = b""
            row.avatar_mime = ""
            row.avatar_sha256 = ""
            updated_fields.extend(["avatar_data", "avatar_mime", "avatar_sha256"])
        row.full_clean(
            exclude=[
                "avatar_data",
                "catalog_mode",
                "usdt_rate_toman",
                "rate_mirrored",
                "wallet_balance_amount",
                "wallet_balance_currency",
                "wallet_secondary_amount",
                "wallet_secondary_currency",
                "wallet_balance_updated_at",
                "wallet_checked_at",
                "wallet_error_code",
                "items",
                "items_synced_at",
                "last_diff_summary",
                "item_count",
                "currency",
                "source_lang",
                "fetched_at",
                "last_attempted_at",
                *_ERROR_FIELDS,
                "retry_after_until",
                "refresh_token",
                "refresh_expires_at",
            ]
        )
        row.save(update_fields=updated_fields)
        return row


def _get_or_create_locked_settings() -> SupplierSettings:
    row = SupplierSettings.objects.select_for_update().filter(id=1).first()
    if row is not None:
        return row
    try:
        with transaction.atomic():
            SupplierSettings.objects.create(id=1)
    except IntegrityError:
        pass
    return SupplierSettings.objects.select_for_update().get(id=1)


def _diverged_legacy_rate_qs(mirrored: Decimal | None) -> Any:
    """Return snapshots whose legacy `usdt_rate_toman` genuinely diverged from `mirrored`.

    Brand-new rows inserted by an older release start with `rate_mirrored=False` and
    `usdt_rate_toman=None` so they never wipe out an active shared rate. Any row that was
    previously mirrored (`rate_mirrored=True`) and later cleared to `None` (primary or
    non-primary, fetched or unfetched) IS detected as a deliberate rollback-era clear.
    """
    if mirrored is None:
        return SupplierSnapshot.objects.filter(usdt_rate_toman__isnull=False)
    return SupplierSnapshot.objects.filter(
        (Q(usdt_rate_toman__isnull=False) & ~Q(usdt_rate_toman=mirrored))
        | (Q(usdt_rate_toman__isnull=True) & Q(rate_mirrored=True))
    )


def reconcile_legacy_rate_if_needed() -> SupplierSettings:
    """Preserve rate edits/clears written to `SupplierSnapshot.usdt_rate_toman` under rollback."""
    settings_row = SupplierSettings.objects.filter(id=1).first()
    if settings_row is not None and settings_row.mirrored_rate_synced:
        has_diverged = _diverged_legacy_rate_qs(settings_row.mirrored_usdt_rate_toman).exists()
        has_unmirrored = SupplierSnapshot.objects.filter(rate_mirrored=False).exists()
        if not has_diverged and not has_unmirrored:
            return settings_row

    # Re-evaluate strictly under `SupplierSettings -> SupplierSnapshot(id)` locks so a
    # concurrent `save_shared_usdt_rate` can never be overwritten by a stale pre-lock read.
    with transaction.atomic():
        locked = _get_or_create_locked_settings()
        list(
            SupplierSnapshot.objects.select_for_update(no_key=True)
            .order_by("id")
            .values_list("pk", flat=True)
        )
        if locked.mirrored_rate_synced:
            mirrored = locked.mirrored_usdt_rate_toman
            diverged_qs = _diverged_legacy_rate_qs(mirrored)
            if diverged_qs.exists():
                diverged = (
                    diverged_qs.annotate(
                        _primary_rank=Case(
                            When(key=SNAPSHOT_KEY, then=Value(0)),
                            default=Value(1),
                            output_field=IntegerField(),
                        )
                    )
                    .order_by(
                        "_primary_rank",
                        F("fetched_at").desc(nulls_last=True),
                        "sort_order",
                        "id",
                    )
                    .values_list("usdt_rate_toman", flat=True)
                    .first()
                )
                locked.usdt_rate_toman = diverged
                locked.mirrored_usdt_rate_toman = diverged
                locked.mirrored_rate_synced = True
                locked.save(
                    update_fields=[
                        "usdt_rate_toman",
                        "mirrored_usdt_rate_toman",
                        "mirrored_rate_synced",
                        "updated_at",
                    ]
                )
                SupplierSnapshot.objects.update(usdt_rate_toman=diverged, rate_mirrored=True)
            else:
                # Stamp unmirrored NULL rows (e.g. created under rollback) without altering rate.
                SupplierSnapshot.objects.filter(rate_mirrored=False).update(
                    usdt_rate_toman=mirrored, rate_mirrored=True
                )
            return locked

        # First-time initialization (or fresh test DB without 0057 row yet): pick primary first.
        primary_rate = (
            SupplierSnapshot.objects.filter(key=SNAPSHOT_KEY, usdt_rate_toman__isnull=False)
            .values_list("usdt_rate_toman", flat=True)
            .first()
        )
        if primary_rate is not None:
            chosen = primary_rate
        else:
            chosen = (
                SupplierSnapshot.objects.filter(usdt_rate_toman__isnull=False)
                .order_by(F("fetched_at").desc(nulls_last=True), "sort_order", "id")
                .values_list("usdt_rate_toman", flat=True)
                .first()
            )
        locked.usdt_rate_toman = chosen
        locked.mirrored_usdt_rate_toman = chosen
        locked.mirrored_rate_synced = True
        locked.save(
            update_fields=[
                "usdt_rate_toman",
                "mirrored_usdt_rate_toman",
                "mirrored_rate_synced",
                "updated_at",
            ]
        )
        if SupplierSnapshot.objects.exists():
            SupplierSnapshot.objects.update(usdt_rate_toman=chosen, rate_mirrored=True)
        return locked


def get_shared_usdt_rate() -> int | None:
    """Return the shared shop USDT-to-toman reference rate, reconciling rollback edits if any."""
    row = reconcile_legacy_rate_if_needed()
    return int(row.usdt_rate_toman) if row.usdt_rate_toman is not None else None


def save_shared_usdt_rate(
    rate_toman: int | None, *, other_rates: Mapping[str, Decimal] | None = None
) -> SupplierSettings:
    """Persist the shared USDT rate and mirror it to `SupplierSnapshot` for rollback safety.

    ``other_rates`` are those of the currencies beside the dollar, by code. None leaves them.
    """
    value = Decimal(rate_toman) if rate_toman is not None else None
    with transaction.atomic():
        row = _get_or_create_locked_settings()
        list(
            SupplierSnapshot.objects.select_for_update(no_key=True)
            .order_by("id")
            .values_list("pk", flat=True)
        )
        row.usdt_rate_toman = value
        row.mirrored_usdt_rate_toman = value
        row.mirrored_rate_synced = True
        row.usdt_rate_at = timezone.now() if value is not None else None
        if other_rates is not None:
            _apply_currency_rates(row, other_rates)
        row.save()
        SupplierSnapshot.objects.update(usdt_rate_toman=value, rate_mirrored=True)
        from apps.catalog import supplier_watch

        supplier_watch.settle_after_rate_change()
        return row


def currency_rates(row: SupplierSettings | None = None) -> dict[str, Decimal]:
    """Units of another currency for one Tether, where the operator has set them."""
    row = row or SupplierSettings.objects.filter(id=1).first()
    return {code: Decimal(rate) for code, rate in ((row and row.currency_rates) or {}).items()}


def _apply_currency_rates(row: SupplierSettings, rates: Mapping[str, Decimal]) -> None:
    before = currency_rates(row)
    row.currency_rates = {code: str(rate) for code, rate in rates.items()}
    for code in {*before, *rates}:
        if before.get(code) == rates.get(code):
            continue
        # Without a rate the dollar price is the supplier's own again, from its next list.
        in_dollars = None
        if rate := rates.get(code):
            # Above the highest price we take, one of the two numbers is a mistake.
            in_reach = When(price_amount__lte=MAX_PRICE_USD * rate, then=F("price_amount") / rate)
            in_dollars = Case(in_reach)
        SupplierItem.objects.filter(price_currency=code).update(usd_equivalent_price=in_dollars)


def foreign_currencies() -> list[str]:
    """The currencies of current offers that a Tether rate alone does not turn into toman."""
    return sorted(
        SupplierItem.objects.filter(is_active=True)
        .exclude(price_currency__in=USD_EQUIVALENT_CURRENCIES)
        .order_by()
        .values_list("price_currency", flat=True)
        .distinct()
    )


def save_usdt_rate(rate_toman: int | None, *, key: str = SNAPSHOT_KEY) -> SupplierSnapshot:
    """Compatibility wrapper updating the shared rate and ensuring `key` exists."""
    with transaction.atomic():
        _get_or_create_locked_settings()
        SupplierSnapshot.objects.get_or_create(key=key)
        save_shared_usdt_rate(rate_toman)
        return SupplierSnapshot.objects.get(key=key)


def _duration_label_from_requirements(reqs: dict[str, Any]) -> str:
    allowed = reqs.get("allowed_months")
    if isinstance(allowed, list) and allowed:
        valid = [m for m in allowed if isinstance(m, int) and not isinstance(m, bool) and m > 0]
        if valid:
            if len(valid) == 1:
                return f"{valid[0]}m"
            return f"{min(valid)}-{max(valid)}m"
    return ""


def _legacy_snapshot_to_normalized(snapshot: SupplierSnapshot) -> list[NormalizedSupplierItem]:
    raw_items = snapshot.items if isinstance(snapshot.items, list) else []
    valid_stock = {"in_stock", "manual", "out_of_stock", "unknown"}
    out: list[NormalizedSupplierItem] = []
    seen: set[str] = set()
    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            continue
        product_id = str(raw.get("product_id", "")).strip()[:128]
        name = str(raw.get("name", "")).strip()[:500]
        if not product_id or not name or product_id in seen:
            continue
        seen.add(product_id)
        try:
            price_dec = Decimal(str(raw.get("price_amount", "0")).strip())
        except InvalidOperation:
            continue
        if not price_dec.is_finite() or price_dec < 0:
            continue
        price_str = format(price_dec.normalize(), "f")
        if "." in price_str:
            price_str = price_str.rstrip("0").rstrip(".") or "0"
        currency = str(raw.get("price_currency") or snapshot.currency or "USD").strip().upper()[:12]
        stock_status = str(raw.get("stock_status", "unknown")).strip()
        if stock_status not in valid_stock:
            stock_status = "unknown"
        raw_avail = raw.get("available")
        available = (
            raw_avail
            if isinstance(raw_avail, int) and not isinstance(raw_avail, bool) and raw_avail >= 0
            else None
        )
        raw_sold = raw.get("sold", 0)
        sold = (
            raw_sold
            if isinstance(raw_sold, int) and not isinstance(raw_sold, bool) and raw_sold >= 0
            else 0
        )
        raw_index = raw.get("source_index", idx)
        source_index = (
            raw_index
            if isinstance(raw_index, int) and not isinstance(raw_index, bool) and raw_index >= 0
            else idx
        )
        raw_reqs = raw.get("purchase_requirements")
        reqs: dict[str, Any] = raw_reqs if isinstance(raw_reqs, dict) else {}
        raw_promos = raw.get("promotions")
        promos: list[dict[str, Any]] = raw_promos if isinstance(raw_promos, list) else []
        fixed_qty = reqs.get("quantity_fixed")
        min_qty = (
            fixed_qty
            if isinstance(fixed_qty, int) and not isinstance(fixed_qty, bool) and fixed_qty >= 1
            else 1
        )
        out.append(
            NormalizedSupplierItem(
                product_id=product_id,
                source_index=source_index,
                name=name,
                description=str(raw.get("description", "") or ""),
                product_type=str(raw.get("product_type", "") or "").strip()[:64],
                price_amount=price_str,
                price_currency=currency,
                usd_equivalent_price=price_str if currency in USD_EQUIVALENT_CURRENCIES else None,
                stock_status=stock_status,
                available=available,
                sold=sold,
                duration_label=_duration_label_from_requirements(reqs),
                min_quantity=min_qty,
                promotions=promos,
                purchase_requirements=reqs,
            )
        )
    return out


def reconcile_legacy_snapshots_if_needed() -> int:
    """Import any `SupplierSnapshot.items` refreshed by an older release during a rollback."""
    stale_ids = list(
        SupplierSnapshot.objects.filter(fetched_at__isnull=False)
        .filter(Q(items_synced_at__isnull=True) | Q(fetched_at__gt=F("items_synced_at")))
        .values_list("pk", flat=True)
    )
    if not stale_ids:
        return 0
    synced = 0
    for snap_id in stale_ids:
        with transaction.atomic():
            row = SupplierSnapshot.objects.select_for_update(no_key=True).filter(pk=snap_id).first()
            if (
                row is None
                or row.fetched_at is None
                or (row.items_synced_at is not None and row.fetched_at <= row.items_synced_at)
            ):
                continue
            normalized = _legacy_snapshot_to_normalized(row)
            if (
                not normalized
                and row.item_count > 0
                and SupplierItem.objects.filter(supplier=row, is_active=True).exists()
            ):
                row.items_synced_at = row.fetched_at
                row.save(update_fields=["items_synced_at"])
                continue
            _sync_normalized_items_under_lock(
                row,
                AdapterCatalogResult(normalized, "full", is_complete=True, currency=row.currency),
                texts=_read_texts(normalized),
                finished=row.fetched_at,
                refresh_job=None,
                record_changes=False,
            )
            row.items_synced_at = row.fetched_at
            row.save(update_fields=["items_synced_at"])
            synced += 1
    return synced


def drop_warning_token(snapshot: SupplierSnapshot | None) -> str:
    """Bind a browser large-drop confirmation to one active warning revision."""
    if (
        snapshot is None
        or snapshot.last_error_code != "suspicious_drop"
        or snapshot.last_error_at is None
    ):
        return ""
    fetched = snapshot.fetched_at.isoformat() if snapshot.fetched_at is not None else ""
    return f"{snapshot.last_error_at.isoformat()}|{snapshot.item_count}|{fetched}"


def _tokens_match(expected: str, submitted: str) -> bool:
    if (
        not expected
        or not submitted
        or not expected.isascii()
        or not submitted.isascii()
        or len(submitted) > 128
    ):
        return False
    return secrets.compare_digest(expected.encode("ascii"), submitted.encode("ascii"))


def _legacy_usd_items(items: list[NormalizedSupplierItem]) -> list[dict[str, Any]]:
    """Build USD-only legacy `SupplierSnapshot.items` payload for rollback compatibility.

    Non-USD-only items (`usd_equivalent_price is None`) are intentionally omitted so
    a rolled-back release that treats every legacy item as USD can never render a
    VND/RUB/EUR price as dollars or multiply it by the USDT-to-toman rate.
    """
    out: list[dict[str, Any]] = []
    for item in items:
        if item.usd_equivalent_price is None:
            continue
        out.append(
            {
                "product_id": item.product_id,
                "source_index": item.source_index,
                "name": item.name,
                "description": item.description,
                "product_type": item.product_type,
                "price_amount": item.usd_equivalent_price,
                "price_currency": "USD",
                "stock_status": item.stock_status,
                "available": item.available,
                "sold": item.sold,
                "promotions": item.promotions,
                "purchase_requirements": item.purchase_requirements,
            }
        )
    return out


def _read_texts(items: list[NormalizedSupplierItem]) -> dict[str, tuple[str, WarrantyInfo]]:
    """The section and the warranty of every offer, by its id."""
    return {
        item.product_id: (
            classify_item_section(item.name, item.upstream_category),
            resolve_warranty(
                item.name,
                item.description,
                structured_days=item.structured_warranty_days,
                structured_minutes=item.structured_warranty_minutes,
                structured_type=item.structured_warranty_type,
                structured_text=item.structured_warranty_text,
            ),
        )
        for item in items
    }


def _sync_normalized_items_under_lock(
    row: SupplierSnapshot,
    fetched: AdapterCatalogResult,
    *,
    texts: dict[str, tuple[str, WarrantyInfo]],
    finished: datetime,
    refresh_job: SupplierRefreshJob | None,
    record_changes: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Upsert `SupplierItem` rows, reconcile absent offers, and log per-item changes."""
    # An offer that left the list long ago is read only when it returns.
    existing_map: dict[str, SupplierItem] = {
        obj.product_id: obj
        for obj in SupplierItem.objects.filter(supplier=row).filter(
            Q(is_active=True) | Q(product_id__in=[item.product_id for item in fetched.items])
        )
    }
    # Track baseline by whether the supplier has completed any prior successful fetch,
    # so an empty successful `in_stock_only` first fetch establishes the baseline.
    is_baseline = row.fetched_at is None
    log_diffs = record_changes and not is_baseline

    incoming_ids: set[str] = set()
    to_create: list[SupplierItem] = []
    to_update: list[SupplierItem] = []
    changes_to_create: list[SupplierItemChange] = []
    counts = {
        "price_drops": 0,
        "price_hikes": 0,
        "currency_changed": 0,
        "restocked": 0,
        "out_of_stock": 0,
        "added": 0,
        "removed": 0,
    }
    highlights: list[tuple[int, Decimal, dict[str, Any]]] = []

    def _add_highlight(
        *,
        kind: str,
        product_id: str,
        name: str,
        old_price: str = "",
        new_price: str = "",
        currency: str = "",
        share: Decimal = Decimal(0),
    ) -> None:
        highlights.append(
            (
                DIFF_HIGHLIGHT_ORDER.index(kind),
                -share,
                {
                    "kind": kind,
                    "product_id": product_id,
                    "name": name[:120],
                    "old_price": old_price,
                    "new_price": new_price,
                    "currency": currency,
                },
            )
        )

    update_fields = [
        "source_index",
        "is_active",
        "removed_at",
        "name",
        "name_sort_key",
        "description",
        "search_text",
        "price_amount",
        "price_currency",
        "usd_equivalent_price",
        "secondary_price_amount",
        "secondary_price_currency",
        "stock_status",
        "available",
        "sold",
        "stock_inferred_oos",
        "section_key",
        "product_type",
        "access_type",
        "duration_days",
        "duration_label",
        "min_quantity",
        "max_quantity",
        "region",
        "upstream_category",
        "warranty_bucket",
        "warranty_min_days",
        "warranty_summary",
        "structured_warranty_days",
        "promotions",
        "purchase_requirements",
        "previous_price_amount",
        "previous_price_currency",
        "price_changed_at",
        "restocked_at",
        "last_seen_at",
    ]

    pending_new_changes: list[tuple[str, SupplierItemChange]] = []
    rates = currency_rates()

    for item in fetched.items:
        incoming_ids.add(item.product_id)
        sec_key, warranty = texts[item.product_id]
        name_sort_key = fold_for_match(item.name)[:1000]
        search_text = fold_for_match(f"{item.name} {item.product_id} {item.description}")
        price_dec = Decimal(item.price_amount).quantize(Decimal("0.0001"))
        usd_dec = None
        if item.price_currency in rates:
            # The operator's rate decides, also where the supplier names a dollar price.
            in_dollars = price_dec / rates[item.price_currency]
            if in_dollars <= MAX_PRICE_USD:
                usd_dec = in_dollars.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        elif item.usd_equivalent_price is not None:
            usd_dec = Decimal(item.usd_equivalent_price).quantize(Decimal("0.0001"))
        sec_dec = (
            Decimal(item.secondary_price_amount).quantize(Decimal("0.0001"))
            if item.secondary_price_amount is not None
            else None
        )

        existing = existing_map.get(item.product_id)
        if existing is None:
            new_obj = SupplierItem(
                supplier=row,
                product_id=item.product_id,
                source_index=item.source_index,
                is_active=True,
                removed_at=None,
                name=item.name,
                name_sort_key=name_sort_key,
                description=item.description,
                search_text=search_text,
                price_amount=price_dec,
                price_currency=item.price_currency,
                usd_equivalent_price=usd_dec,
                secondary_price_amount=sec_dec,
                secondary_price_currency=item.secondary_price_currency,
                stock_status=item.stock_status,
                available=item.available,
                sold=item.sold,
                stock_inferred_oos=False,
                section_key=sec_key,
                product_type=item.product_type,
                access_type=item.access_type,
                duration_days=item.duration_days,
                duration_label=item.duration_label,
                min_quantity=item.min_quantity,
                max_quantity=item.max_quantity,
                region=item.region,
                upstream_category=item.upstream_category,
                warranty_bucket=warranty.bucket,
                warranty_min_days=warranty.min_days,
                warranty_summary=warranty.summary[:300],
                structured_warranty_days=item.structured_warranty_days,
                promotions=item.promotions,
                purchase_requirements=item.purchase_requirements,
                first_seen_at=finished,
                last_seen_at=finished,
            )
            to_create.append(new_obj)
            if log_diffs:
                counts["added"] += 1
                pending_new_changes.append(
                    (
                        item.product_id,
                        SupplierItemChange(
                            supplier=row,
                            refresh_job=refresh_job,
                            product_id=item.product_id,
                            item_name=item.name,
                            section_key=sec_key,
                            kind=SupplierItemChange.Kind.ADDED,
                            new_price_amount=price_dec,
                            new_currency=item.price_currency,
                            new_stock_status=item.stock_status,
                            detected_at=finished,
                        ),
                    )
                )
                _add_highlight(
                    kind="added",
                    product_id=item.product_id,
                    name=item.name,
                    new_price=item.price_amount,
                    currency=item.price_currency,
                )
            continue

        was_active = existing.is_active
        old_price = existing.price_amount
        old_cur = existing.price_currency
        old_stock = existing.stock_status

        if log_diffs and not was_active:
            counts["added"] += 1
            changes_to_create.append(
                SupplierItemChange(
                    supplier=row,
                    refresh_job=refresh_job,
                    item=existing,
                    product_id=item.product_id,
                    item_name=item.name,
                    section_key=sec_key,
                    kind=SupplierItemChange.Kind.ADDED,
                    new_price_amount=price_dec,
                    new_currency=item.price_currency,
                    old_stock_status=old_stock,
                    new_stock_status=item.stock_status,
                    detected_at=finished,
                )
            )
            _add_highlight(
                kind="added",
                product_id=item.product_id,
                name=item.name,
                new_price=item.price_amount,
                currency=item.price_currency,
            )
        elif log_diffs and was_active:
            if old_cur != item.price_currency:
                existing.previous_price_amount = old_price
                existing.previous_price_currency = old_cur
                existing.price_changed_at = finished
                counts["currency_changed"] += 1
                changes_to_create.append(
                    SupplierItemChange(
                        supplier=row,
                        refresh_job=refresh_job,
                        item=existing,
                        product_id=item.product_id,
                        item_name=item.name,
                        section_key=sec_key,
                        kind=SupplierItemChange.Kind.CURRENCY_CHANGED,
                        old_price_amount=old_price,
                        new_price_amount=price_dec,
                        old_currency=old_cur,
                        new_currency=item.price_currency,
                        old_stock_status=old_stock,
                        new_stock_status=item.stock_status,
                        detected_at=finished,
                    )
                )
            elif price_dec != old_price:
                existing.previous_price_amount = old_price
                existing.previous_price_currency = old_cur
                existing.price_changed_at = finished
                if price_dec < old_price:
                    kind = SupplierItemChange.Kind.PRICE_DROP
                    counts["price_drops"] += 1
                else:
                    kind = SupplierItemChange.Kind.PRICE_HIKE
                    counts["price_hikes"] += 1
                changes_to_create.append(
                    SupplierItemChange(
                        supplier=row,
                        refresh_job=refresh_job,
                        item=existing,
                        product_id=item.product_id,
                        item_name=item.name,
                        section_key=sec_key,
                        kind=kind,
                        old_price_amount=old_price,
                        new_price_amount=price_dec,
                        old_currency=old_cur,
                        new_currency=item.price_currency,
                        old_stock_status=old_stock,
                        new_stock_status=item.stock_status,
                        detected_at=finished,
                    )
                )
                _add_highlight(
                    kind=str(kind),
                    product_id=item.product_id,
                    name=item.name,
                    old_price=_trim_decimal_str(old_price),
                    new_price=item.price_amount,
                    currency=item.price_currency,
                    share=abs(price_dec - old_price) / old_price if old_price else Decimal(0),
                )

            if old_stock == "out_of_stock" and item.stock_status in ("in_stock", "manual"):
                existing.restocked_at = finished
                counts["restocked"] += 1
                changes_to_create.append(
                    SupplierItemChange(
                        supplier=row,
                        refresh_job=refresh_job,
                        item=existing,
                        product_id=item.product_id,
                        item_name=item.name,
                        section_key=sec_key,
                        kind=SupplierItemChange.Kind.RESTOCKED,
                        old_price_amount=old_price,
                        new_price_amount=price_dec,
                        old_currency=old_cur,
                        new_currency=item.price_currency,
                        old_stock_status=old_stock,
                        new_stock_status=item.stock_status,
                        detected_at=finished,
                    )
                )
                _add_highlight(
                    kind="restocked",
                    product_id=item.product_id,
                    name=item.name,
                    new_price=item.price_amount,
                    currency=item.price_currency,
                )
            elif old_stock != "out_of_stock" and item.stock_status == "out_of_stock":
                existing.restocked_at = None
                counts["out_of_stock"] += 1
                changes_to_create.append(
                    SupplierItemChange(
                        supplier=row,
                        refresh_job=refresh_job,
                        item=existing,
                        product_id=item.product_id,
                        item_name=item.name,
                        section_key=sec_key,
                        kind=SupplierItemChange.Kind.OUT_OF_STOCK,
                        old_price_amount=old_price,
                        new_price_amount=price_dec,
                        old_currency=old_cur,
                        new_currency=item.price_currency,
                        old_stock_status=old_stock,
                        new_stock_status=item.stock_status,
                        detected_at=finished,
                    )
                )
                _add_highlight(
                    kind="out_of_stock",
                    product_id=item.product_id,
                    name=item.name,
                    new_price=item.price_amount,
                    currency=item.price_currency,
                )

        existing.source_index = item.source_index
        existing.is_active = True
        existing.removed_at = None
        existing.name = item.name
        existing.name_sort_key = name_sort_key
        existing.description = item.description
        existing.search_text = search_text
        existing.price_amount = price_dec
        existing.price_currency = item.price_currency
        existing.usd_equivalent_price = usd_dec
        existing.secondary_price_amount = sec_dec
        existing.secondary_price_currency = item.secondary_price_currency
        existing.stock_status = item.stock_status
        existing.available = item.available
        existing.sold = item.sold
        existing.stock_inferred_oos = False
        existing.section_key = sec_key
        existing.product_type = item.product_type
        existing.access_type = item.access_type
        existing.duration_days = item.duration_days
        existing.duration_label = item.duration_label
        existing.min_quantity = item.min_quantity
        existing.max_quantity = item.max_quantity
        existing.region = item.region
        existing.upstream_category = item.upstream_category
        existing.warranty_bucket = warranty.bucket
        existing.warranty_min_days = warranty.min_days
        existing.warranty_summary = warranty.summary[:300]
        existing.structured_warranty_days = item.structured_warranty_days
        existing.promotions = item.promotions
        existing.purchase_requirements = item.purchase_requirements
        existing.last_seen_at = finished
        to_update.append(existing)

    # Reconcile previously active items absent from this completed fetch.
    for product_id, existing in existing_map.items():
        if not existing.is_active or product_id in incoming_ids:
            continue
        old_stock = existing.stock_status
        is_sold_out = product_id in fetched.sold_out_ids
        if not is_sold_out and (fetched.has_gaps or product_id in fetched.unread_ids):
            # It is on the list, or may be, and could not be read: not gone, only not known. One
            # that had none left has none until a list says otherwise.
            if old_stock != "out_of_stock" and (
                old_stock != "unknown" or existing.available is not None
            ):
                existing.stock_status = "unknown"
                existing.available = None
                existing.stock_inferred_oos = False
                to_update.append(existing)
        elif is_sold_out or fetched.catalog_mode == "in_stock_only":
            # Missing from an in-stock-only feed never proves removal: keep item active as inferred OOS.
            if (
                existing.stock_status != "out_of_stock"
                or existing.stock_inferred_oos == is_sold_out
            ):
                existing.stock_status = "out_of_stock"
                existing.available = 0
                existing.stock_inferred_oos = not is_sold_out
                existing.restocked_at = None
                to_update.append(existing)
                if log_diffs and old_stock != "out_of_stock":
                    counts["out_of_stock"] += 1
                    changes_to_create.append(
                        SupplierItemChange(
                            supplier=row,
                            refresh_job=refresh_job,
                            item=existing,
                            product_id=existing.product_id,
                            item_name=existing.name,
                            section_key=existing.section_key,
                            kind=SupplierItemChange.Kind.OUT_OF_STOCK,
                            old_price_amount=existing.price_amount,
                            new_price_amount=existing.price_amount,
                            old_currency=existing.price_currency,
                            new_currency=existing.price_currency,
                            old_stock_status=old_stock,
                            new_stock_status="out_of_stock",
                            inferred=not is_sold_out,
                            detected_at=finished,
                        )
                    )
                    _add_highlight(
                        kind="out_of_stock",
                        product_id=existing.product_id,
                        name=existing.name,
                        new_price=_trim_decimal_str(existing.price_amount),
                        currency=existing.price_currency,
                    )
        else:
            existing.is_active = False
            existing.removed_at = finished
            to_update.append(existing)
            if log_diffs:
                counts["removed"] += 1
                changes_to_create.append(
                    SupplierItemChange(
                        supplier=row,
                        refresh_job=refresh_job,
                        item=existing,
                        product_id=existing.product_id,
                        item_name=existing.name,
                        section_key=existing.section_key,
                        kind=SupplierItemChange.Kind.REMOVED,
                        old_price_amount=existing.price_amount,
                        old_currency=existing.price_currency,
                        old_stock_status=old_stock,
                        detected_at=finished,
                    )
                )
                _add_highlight(
                    kind="removed",
                    product_id=existing.product_id,
                    name=existing.name,
                    old_price=_trim_decimal_str(existing.price_amount),
                    currency=existing.price_currency,
                )

    created_objs: list[SupplierItem] = []
    if to_create:
        created_objs = SupplierItem.objects.bulk_create(to_create, batch_size=500)
    if to_update:
        SupplierItem.objects.bulk_update(to_update, update_fields, batch_size=500)

    if pending_new_changes:
        created_by_pid = {obj.product_id: obj for obj in created_objs}
        for pid, change in pending_new_changes:
            change.item = created_by_pid.get(pid)
            changes_to_create.append(change)

    if changes_to_create:
        SupplierItemChange.objects.bulk_create(changes_to_create, batch_size=500)

    active_count = SupplierItem.objects.filter(supplier=row, is_active=True).count()
    highlights.sort(key=lambda found: found[:2])
    diff_summary: dict[str, Any] = {
        "baseline": is_baseline,
        **counts,
        "skipped": fetched.skipped,
        "highlights": [found for _, _, found in highlights[:DIFF_HIGHLIGHT_LIMIT]],
    }
    return active_count, diff_summary


def _trim_decimal_str(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _reading_error(error: Exception, conn: SupplierConnection) -> SupplierAdapterError:
    """What a failed read is saved as. One nobody foresaw must not leave the refresh open either."""
    if isinstance(error, SupplierAdapterError):
        return error
    logger.exception("Supplier read broke down key=%s", conn.profile_key)
    return SupplierAdapterError(
        "upstream_error" if isinstance(error, OSError) else "invalid_payload"
    )


def _fetch_catalog_and_balance(conn: SupplierConnection, *, claim_expires_at: datetime) -> tuple[
    AdapterCatalogResult | None,
    WalletBalanceResult | None,
    str,
    int | None,
    str,
    str,
]:
    """Execute Phase 2 network fetch and adapter validation outside any DB lock."""
    adapter = get_adapter(conn.adapter)
    remaining_claim = max(0.2, (claim_expires_at - timezone.now()).total_seconds())
    catalog_budget = min(TOTAL_FETCH_DEADLINE_SECONDS, remaining_claim)
    catalog_deadline = time.monotonic() + catalog_budget

    catalog_result: AdapterCatalogResult | None = None
    balance_result: WalletBalanceResult | None = None
    err_code = err_detail = ""
    retry_wait: int | None = None
    wallet_error_code = ""

    all_secrets = all_configured_secret_tokens()
    try:
        catalog_result = adapter.fetch_catalog(
            conn,
            fetcher=fetch_upstream_products,
            deadline=catalog_deadline,
            all_secrets=all_secrets,
        )
        if not catalog_result.is_complete:
            err_code = "incomplete_feed"
            catalog_result = None
    except Exception as error:  # noqa: BLE001 — every failure is saved with its reason
        exc = _reading_error(error, conn)
        err_code, err_detail = exc.code, exc.detail
        if err_code == "rate_limited":
            retry_wait = parse_retry_after(exc.retry_after)
        logger.warning(
            "Supplier refresh failed key=%s code=%s detail=%s",
            conn.profile_key,
            err_code,
            err_detail,
        )

    if not err_code and catalog_result is not None and conn.balance_url:
        rem_after = max(0.2, (claim_expires_at - timezone.now()).total_seconds())
        balance_deadline = time.monotonic() + min(BALANCE_FETCH_TIMEOUT_SECONDS, rem_after)
        try:
            balance_result = adapter.fetch_balance(
                conn,
                fetcher=fetch_upstream_products,
                deadline=balance_deadline,
                all_secrets=all_secrets,
            )
        except Exception as error:  # noqa: BLE001 — the list is saved without its balance
            wallet_error_code = _reading_error(error, conn).code
            logger.warning(
                "Supplier balance read failed key=%s code=%s",
                conn.profile_key,
                wallet_error_code,
            )

    return catalog_result, balance_result, err_code, retry_wait, wallet_error_code, err_detail


def _publish_refresh_result_under_lock(
    *,
    key: str,
    claim_token: str,
    catalog_result: AdapterCatalogResult | None,
    balance_result: WalletBalanceResult | None,
    err_code: str,
    err_detail: str = "",
    retry_wait: int | None,
    wallet_error_code: str,
    allow_drop: bool,
    confirm_drop_token: str | None,
    job_id: int | None = None,
) -> tuple[SupplierSnapshot | None, SupplierFeedError | None]:
    """Phase 3: verify claim ownership & expiry, check drop guard, publish atomically."""
    pending_error: SupplierFeedError | None = None
    published: SupplierSnapshot | None = None
    # Before the lock: a long list takes a while, and a new rate and every other check wait for it.
    texts = _read_texts(catalog_result.items) if catalog_result is not None else {}

    with transaction.atomic():
        row = SupplierSnapshot.objects.select_for_update(no_key=True).filter(key=key).first()
        if row is None:
            # Deleted in the panel while its list was on the way.
            return None, SupplierNotConfiguredError()
        job = (
            SupplierRefreshJob.objects.select_for_update().filter(pk=job_id).first()
            if job_id is not None
            else None
        )
        finished = timezone.now()

        def _fail_job(code: str) -> None:
            if job is not None:
                job.status = SupplierRefreshJob.Status.FAILED
                job.error_code = code
                job.finished_at = finished
                job.save(update_fields=["status", "error_code", "finished_at"])

        if row.refresh_token == claim_token and (
            row.refresh_expires_at is None or row.refresh_expires_at <= finished
        ):
            # Whatever was read came too late, and that is a failure like the others.
            err_code, err_detail, retry_wait = "claim_expired", "", None
        if row.refresh_token != claim_token:
            _fail_job("claim_expired")
            pending_error = SupplierFeedError("claim_expired")
        elif err_code:
            _note_failure(row, err_code, finished, detail=err_detail)
            if retry_wait is not None:
                row.retry_after_until = finished + timedelta(seconds=retry_wait)
            _clear_claim(row)
            row.save(
                update_fields=[
                    *_ERROR_FIELDS,
                    "retry_after_until",
                    "refresh_token",
                    "refresh_expires_at",
                ]
            )
            _fail_job(err_code)
            from apps.catalog import supplier_watch

            supplier_watch.evaluate_supplier_after_refresh(
                row,
                catalog_succeeded=False,
                error_code=err_code,
                refresh_job=job,
                finished=finished,
            )
            if err_code == "rate_limited" and retry_wait is not None:
                pending_error = SupplierRateLimitError(retry_wait)
            else:
                pending_error = SupplierFeedError(err_code, detail=err_detail)
        elif catalog_result is None or not catalog_result.is_complete:
            _fail_job("incomplete_feed")
            pending_error = SupplierFeedError("incomplete_feed")
        else:
            incoming = catalog_result.items
            try:
                verify_items_json_safe(incoming, all_configured_secret_tokens())
            except SupplierAdapterError as exc:
                _note_failure(row, exc.code, finished, detail=exc.detail)
                _clear_claim(row)
                row.save(
                    update_fields=[
                        *_ERROR_FIELDS,
                        "refresh_token",
                        "refresh_expires_at",
                    ]
                )
                _fail_job(exc.code)
                from apps.catalog import supplier_watch

                supplier_watch.evaluate_supplier_after_refresh(
                    row,
                    catalog_succeeded=False,
                    error_code=exc.code,
                    refresh_job=job,
                    finished=finished,
                )
                pending_error = SupplierFeedError(exc.code, detail=exc.detail)
                return published, pending_error
            if catalog_result.catalog_mode == "in_stock_only":
                baseline_count = SupplierItem.objects.filter(
                    supplier=row, is_active=True, stock_status="in_stock"
                ).count()
            else:
                active_db_count = SupplierItem.objects.filter(supplier=row, is_active=True).count()
                baseline_count = max(row.item_count, active_db_count)

            drop_token_supplied = confirm_drop_token is not None
            drop_token_valid = drop_token_supplied and _tokens_match(
                drop_warning_token(row), confirm_drop_token or ""
            )
            if drop_token_supplied and not drop_token_valid:
                # Reject a supplied stale drop confirmation on every publish attempt,
                # even when the new feed is smaller than the >50% large-drop threshold.
                _clear_claim(row)
                row.save(update_fields=["refresh_token", "refresh_expires_at"])
                _fail_job("stale_drop_confirmation")
                pending_error = SupplierFeedError("stale_drop_confirmation")
            elif (
                not (allow_drop or drop_token_valid)
                and baseline_count >= MAX_ITEM_COUNT_DROP_FLOOR
                and 2 * (len(incoming) + catalog_result.skipped + len(catalog_result.sold_out_ids))
                < baseline_count
            ):
                _note_failure(row, "suspicious_drop", finished)
                _clear_claim(row)
                row.save(
                    update_fields=[
                        *_ERROR_FIELDS,
                        "refresh_token",
                        "refresh_expires_at",
                    ]
                )
                _fail_job("suspicious_drop")
                from apps.catalog import supplier_watch

                supplier_watch.evaluate_supplier_after_refresh(
                    row,
                    catalog_succeeded=False,
                    error_code="suspicious_drop",
                    refresh_job=job,
                    finished=finished,
                )
                pending_error = SupplierFeedError("suspicious_drop")
            else:
                active_count, diff_summary = _sync_normalized_items_under_lock(
                    row,
                    catalog_result,
                    texts=texts,
                    finished=finished,
                    refresh_job=job,
                    record_changes=True,
                )
                # Dual-write strictly USD/USDT items to legacy `SupplierSnapshot.items`.
                legacy_items = _legacy_usd_items(incoming)
                row.items = legacy_items
                row.item_count = active_count
                row.currency = catalog_result.currency[:8]
                row.source_lang = catalog_result.source_lang[:16]
                row.catalog_mode = catalog_result.catalog_mode
                # The claim was taken as the read began, and the list may be as old as that.
                read_until = cast(datetime, row.refresh_expires_at)
                row.fetched_at = read_until - timedelta(seconds=CLAIM_TTL_SECONDS)
                row.items_synced_at = finished
                row.last_diff_summary = diff_summary
                row.last_error_code = row.last_error_detail = ""
                row.last_error_at = None
                row.retry_after_until = None
                if balance_result is not None:
                    row.wallet_balance_amount = balance_result.amount
                    row.wallet_balance_currency = balance_result.currency
                    row.wallet_secondary_amount = balance_result.secondary_amount
                    row.wallet_secondary_currency = balance_result.secondary_currency
                    row.wallet_balance_updated_at = finished
                    row.wallet_checked_at = finished
                    row.wallet_error_code = ""
                elif wallet_error_code:
                    row.wallet_error_code = wallet_error_code
                    row.wallet_checked_at = finished
                _clear_claim(row)
                row.save(
                    update_fields=[
                        "items",
                        "item_count",
                        "currency",
                        "source_lang",
                        "catalog_mode",
                        "fetched_at",
                        "items_synced_at",
                        "last_diff_summary",
                        *_ERROR_FIELDS,
                        "retry_after_until",
                        "wallet_balance_amount",
                        "wallet_balance_currency",
                        "wallet_secondary_amount",
                        "wallet_secondary_currency",
                        "wallet_balance_updated_at",
                        "wallet_checked_at",
                        "wallet_error_code",
                        "refresh_token",
                        "refresh_expires_at",
                    ]
                )
                if job is not None:
                    job.status = SupplierRefreshJob.Status.SUCCEEDED
                    job.error_code = ""
                    job.item_count = active_count
                    job.diff_summary = diff_summary
                    job.finished_at = finished
                    job.save(
                        update_fields=[
                            "status",
                            "error_code",
                            "item_count",
                            "diff_summary",
                            "finished_at",
                        ]
                    )
                from apps.catalog import supplier_watch

                supplier_watch.evaluate_supplier_after_refresh(
                    row,
                    catalog_succeeded=True,
                    error_code="",
                    refresh_job=job,
                    finished=finished,
                )
                published = row

    return published, pending_error


def enqueue_supplier_refresh(
    key: str = SNAPSHOT_KEY,
    *,
    confirm_drop_token: str | None = None,
    batch_id: str = "",
    trigger: str = SupplierRefreshJob.Trigger.MANUAL,
) -> SupplierRefreshJob:
    """Create a recoverable refresh job under row lock and enqueue it on `SUPPLIER_HUEY`."""
    from apps.catalog import supplier_queue

    conn = get_connection_for(key)
    if conn is None:
        raise SupplierNotConfiguredError()

    token = uuid.uuid4().hex
    with transaction.atomic():
        row = _get_or_create_locked_snapshot(key)
        now = timezone.now()
        if confirm_drop_token is not None:
            active_drop_token = drop_warning_token(row)
            if not _tokens_match(active_drop_token, confirm_drop_token):
                raise SupplierFeedError("stale_drop_confirmation")
        is_scheduled = trigger == SupplierRefreshJob.Trigger.SCHEDULED
        waits_until = row.retry_after_until if is_scheduled else owner_waits_until(row)
        if waits_until and waits_until > now:
            wait = max(1, int((waits_until - now).total_seconds()))
            raise SupplierRateLimitError(wait)
        if _has_active_claim(row, now):
            raise SupplierRefreshInProgressError()
        if row.last_attempted_at is not None:
            elapsed = (now - row.last_attempted_at).total_seconds()
            if 0 <= elapsed < COOLDOWN_SECONDS:
                raise SupplierCooldownError(max(1, int(COOLDOWN_SECONDS - elapsed + 0.999)))
        prev_attempted_at = row.last_attempted_at
        row.refresh_token = token
        # Queued jobs wait without ticking the running lease; the 120s lease starts at RUNNING.
        row.refresh_expires_at = None
        row.last_attempted_at = now
        row.save(update_fields=["refresh_token", "refresh_expires_at", "last_attempted_at"])
        job = SupplierRefreshJob.objects.create(
            supplier=row,
            token=token,
            batch_id=batch_id[:36],
            trigger=trigger,
            status=SupplierRefreshJob.Status.QUEUED,
            confirm_drop_token=confirm_drop_token or "",
            queued_at=now,
        )

    try:
        supplier_queue.execute_supplier_refresh_job(job.pk)
    except Exception:  # noqa: BLE001 — Redis outage or lost ack; verify DB job state under locks
        logger.exception("Failed to enqueue supplier refresh job=%s key=%s", job.pk, key)
        failed_at = timezone.now()
        observed_job: SupplierRefreshJob | None = None
        with transaction.atomic():
            locked_row = (
                SupplierSnapshot.objects.select_for_update(no_key=True).filter(key=key).first()
            )
            locked_job = SupplierRefreshJob.objects.select_for_update().filter(pk=job.pk).first()
            if locked_job is not None and locked_job.status != SupplierRefreshJob.Status.QUEUED:
                # Worker already started or finished this job despite the enqueue exception:
                # preserve its live claim and actual outcome.
                if locked_job.enqueued_at is None:
                    locked_job.enqueued_at = locked_job.started_at or locked_job.queued_at
                    locked_job.save(update_fields=["enqueued_at"])
                observed_job = locked_job
            else:
                if locked_row is not None and locked_row.refresh_token == token:
                    _clear_claim(locked_row)
                    locked_row.last_attempted_at = prev_attempted_at
                    _note_failure(locked_row, "queue_unavailable", failed_at)
                    locked_row.save(
                        update_fields=[
                            "refresh_token",
                            "refresh_expires_at",
                            "last_attempted_at",
                            *_ERROR_FIELDS,
                        ]
                    )
                if locked_job is not None:
                    locked_job.status = SupplierRefreshJob.Status.FAILED
                    locked_job.error_code = "queue_unavailable"
                    locked_job.finished_at = failed_at
                    locked_job.save(update_fields=["status", "error_code", "finished_at"])
        if observed_job is not None:
            return observed_job
        raise SupplierFeedError("queue_unavailable") from None

    enqueued_at = timezone.now()
    SupplierRefreshJob.objects.filter(pk=job.pk, enqueued_at__isnull=True).update(
        enqueued_at=enqueued_at
    )
    job.refresh_from_db()
    return job


def enqueue_all_configured_refreshes() -> (
    tuple[str, list[SupplierRefreshJob], list[tuple[str, str]]]
):
    """Queue refreshes for every configured `.env` supplier; return (batch_id, queued, skipped)."""
    connections = list_configured_keys()
    if not connections:
        return "", [], []

    existing_order = {
        key: (sort_order, pk)
        for key, sort_order, pk in SupplierSnapshot.objects.filter(key__in=connections).values_list(
            "key", "sort_order", "id"
        )
    }
    ordered_keys = sorted(
        connections,
        key=lambda k: (existing_order.get(k, (9999, 999999)), k),
    )

    batch_id = uuid.uuid4().hex
    queued: list[SupplierRefreshJob] = []
    skipped: list[tuple[str, str]] = []
    for key in ordered_keys:
        try:
            job = enqueue_supplier_refresh(key, batch_id=batch_id)
        except SupplierFeedError as exc:
            skipped.append((key, exc.code))
        else:
            queued.append(job)
    return batch_id, queued, skipped


def enqueue_failed_refreshes() -> tuple[str, list[SupplierRefreshJob], list[tuple[str, str]]]:
    """Queue refreshes only for configured suppliers that failed last time or never fetched."""
    connections = list_configured_keys()
    if not connections:
        return "", [], []

    existing_rows = {
        row.key: row
        for row in SupplierSnapshot.objects.filter(key__in=connections).only(
            "id", "key", "sort_order", "fetched_at", "last_error_code"
        )
    }
    target_keys = [
        key
        for key in connections
        if (
            key not in existing_rows
            or existing_rows[key].fetched_at is None
            or bool(existing_rows[key].last_error_code)
        )
    ]
    if not target_keys:
        return "", [], []

    ordered_keys = sorted(
        target_keys,
        key=lambda k: (
            (
                (existing_rows[k].sort_order, existing_rows[k].pk)
                if k in existing_rows
                else (9999, 999999)
            ),
            k,
        ),
    )
    batch_id = uuid.uuid4().hex
    queued: list[SupplierRefreshJob] = []
    skipped: list[tuple[str, str]] = []
    for key in ordered_keys:
        try:
            job = enqueue_supplier_refresh(key, batch_id=batch_id)
        except SupplierFeedError as exc:
            skipped.append((key, exc.code))
        else:
            queued.append(job)
    return batch_id, queued, skipped


def run_supplier_refresh_job(job_id: int) -> SupplierSnapshot | None:
    """Atomically claim `queued -> running` and execute one supplier refresh job.

    Locks `SupplierSnapshot` first and `SupplierRefreshJob` second (no joined lock)
    so concurrent publication and recovery can never deadlock. Duplicate broker
    deliveries see `status != QUEUED` under lock and exit without fetching twice.
    """
    supplier_id = (
        SupplierRefreshJob.objects.filter(pk=job_id).values_list("supplier_id", flat=True).first()
    )
    if supplier_id is None:
        return None

    with transaction.atomic():
        row = SupplierSnapshot.objects.select_for_update(no_key=True).filter(pk=supplier_id).first()
        job = SupplierRefreshJob.objects.select_for_update().filter(pk=job_id).first()
        if row is None or job is None or job.status != SupplierRefreshJob.Status.QUEUED:
            return None
        now = timezone.now()
        if row.refresh_token != job.token or (
            row.refresh_expires_at is not None and row.refresh_expires_at <= now
        ):
            if row.refresh_token == job.token:
                _clear_claim(row)
                _note_failure(row, "claim_expired", now)
                row.save(
                    update_fields=[
                        "refresh_token",
                        "refresh_expires_at",
                        *_ERROR_FIELDS,
                    ]
                )
            job.status = SupplierRefreshJob.Status.FAILED
            job.error_code = "claim_expired"
            job.finished_at = now
            job.save(update_fields=["status", "error_code", "finished_at"])
            return None
        claim_expires_at = now + timedelta(seconds=CLAIM_TTL_SECONDS)
        row.refresh_expires_at = claim_expires_at
        row.save(update_fields=["refresh_expires_at"])
        job.status = SupplierRefreshJob.Status.RUNNING
        job.started_at = now
        job.save(update_fields=["status", "started_at"])
        supplier_key = row.key
        claim_token = job.token
        confirm_drop_token = job.confirm_drop_token or None

    conn = get_connection_for(supplier_key)
    if conn is None:
        _publish_refresh_result_under_lock(
            key=supplier_key,
            claim_token=claim_token,
            catalog_result=None,
            balance_result=None,
            err_code="not_configured",
            retry_wait=None,
            wallet_error_code="",
            allow_drop=False,
            confirm_drop_token=confirm_drop_token,
            job_id=job_id,
        )
        return None

    catalog_result, balance_result, err_code, retry_wait, wallet_err, err_detail = (
        _fetch_catalog_and_balance(conn, claim_expires_at=claim_expires_at)
    )
    published, _ = _publish_refresh_result_under_lock(
        key=supplier_key,
        claim_token=claim_token,
        catalog_result=catalog_result,
        balance_result=balance_result,
        err_code=err_code,
        err_detail=err_detail,
        retry_wait=retry_wait,
        wallet_error_code=wallet_err,
        allow_drop=False,
        confirm_drop_token=confirm_drop_token,
        job_id=job_id,
    )
    return published


def reconcile_stalled_jobs() -> int:
    """Recover dead-worker claims and re-enqueue un-pushed queued jobs.

    Running jobs expire after their 120s running lease (`CLAIM_TTL_SECONDS`).
    Queued jobs wait safely while the worker is actively draining a batch, and
    expire only after `QUEUE_IDLE_TIMEOUT_SECONDS` with zero live running jobs
    and zero recent starts or completions.

    Always acquires `SupplierSnapshot` before `SupplierRefreshJob` (no joined lock)
    to match `_publish_refresh_result_under_lock` and eliminate AB-BA deadlocks.
    """
    from apps.catalog import supplier_queue

    recovered = 0
    sweep_now = timezone.now()
    idle_cutoff = sweep_now - timedelta(seconds=QUEUE_IDLE_TIMEOUT_SECONDS)
    has_live_running = SupplierRefreshJob.objects.filter(
        status=SupplierRefreshJob.Status.RUNNING,
        supplier__refresh_token=F("token"),
        supplier__refresh_expires_at__gt=sweep_now,
    ).exists()
    has_recent_activity = SupplierRefreshJob.objects.filter(
        Q(started_at__gt=idle_cutoff) | Q(finished_at__gt=idle_cutoff)
    ).exists()
    queue_making_progress = has_live_running or has_recent_activity

    active_pairs = list(
        SupplierRefreshJob.objects.filter(
            status__in=[SupplierRefreshJob.Status.QUEUED, SupplierRefreshJob.Status.RUNNING]
        )
        .order_by("supplier_id", "id")
        .values_list("pk", "supplier_id")
    )
    for job_id, supplier_id in active_pairs:
        reenqueue_id: int | None = None
        with transaction.atomic():
            row = (
                SupplierSnapshot.objects.select_for_update(no_key=True)
                .filter(pk=supplier_id)
                .first()
            )
            job = SupplierRefreshJob.objects.select_for_update().filter(pk=job_id).first()
            if (
                row is None
                or job is None
                or job.status
                not in (
                    SupplierRefreshJob.Status.QUEUED,
                    SupplierRefreshJob.Status.RUNNING,
                )
            ):
                continue
            now = timezone.now()
            if job.status == SupplierRefreshJob.Status.RUNNING:
                claim_live = (
                    row.refresh_token == job.token
                    and row.refresh_expires_at is not None
                    and row.refresh_expires_at > now
                )
            else:
                explicit_expired = (
                    row.refresh_expires_at is not None and row.refresh_expires_at <= now
                )
                idle_stalled = (
                    job.queued_at <= now - timedelta(seconds=QUEUE_IDLE_TIMEOUT_SECONDS)
                    and not queue_making_progress
                )
                claim_live = (
                    row.refresh_token == job.token and not explicit_expired and not idle_stalled
                )
            if not claim_live:
                job.status = SupplierRefreshJob.Status.FAILED
                job.error_code = "worker_interrupted"
                job.finished_at = now
                job.save(update_fields=["status", "error_code", "finished_at"])
                if row.refresh_token == job.token:
                    _clear_claim(row)
                    _note_failure(row, "worker_interrupted", now)
                    row.save(
                        update_fields=[
                            "refresh_token",
                            "refresh_expires_at",
                            *_ERROR_FIELDS,
                        ]
                    )
                    from apps.catalog import supplier_watch

                    supplier_watch.evaluate_supplier_after_refresh(
                        row,
                        catalog_succeeded=False,
                        error_code="worker_interrupted",
                        refresh_job=job,
                        finished=now,
                    )
                recovered += 1
            elif (
                job.status == SupplierRefreshJob.Status.QUEUED
                and job.enqueued_at is None
                and (now - job.queued_at).total_seconds() >= 5
            ):
                reenqueue_id = job.pk
        if reenqueue_id is not None:
            try:
                supplier_queue.execute_supplier_refresh_job(reenqueue_id)
            except Exception:  # noqa: BLE001
                logger.warning("Re-enqueue failed for supplier job=%s", reenqueue_id)
            else:
                SupplierRefreshJob.objects.filter(pk=reenqueue_id).update(
                    enqueued_at=timezone.now()
                )
                recovered += 1

    # Also clear any orphaned claims (expired or null-expiry) left without an active job.
    orphan_ids = list(
        SupplierSnapshot.objects.filter(
            Q(refresh_expires_at__lte=timezone.now()) | Q(refresh_expires_at__isnull=True)
        )
        .exclude(refresh_token="")  # nosec B106
        .order_by("id")
        .values_list("pk", flat=True)
    )
    for snap_id in orphan_ids:
        with transaction.atomic():
            row = SupplierSnapshot.objects.select_for_update(no_key=True).filter(pk=snap_id).first()
            now = timezone.now()
            if (
                row is None
                or not row.refresh_token
                or (row.refresh_expires_at is not None and row.refresh_expires_at > now)
            ):
                continue
            still_tracked = SupplierRefreshJob.objects.filter(
                supplier_id=row.pk,
                token=row.refresh_token,
                status__in=[SupplierRefreshJob.Status.QUEUED, SupplierRefreshJob.Status.RUNNING],
            ).exists()
            if still_tracked:
                continue
            _clear_claim(row)
            if not row.last_error_code:
                _note_failure(row, "worker_interrupted", row.last_error_at or now)
            row.save(
                update_fields=[
                    "refresh_token",
                    "refresh_expires_at",
                    *_ERROR_FIELDS,
                ]
            )
            recovered += 1

    return recovered


def purge_old_history(*, days: int = HISTORY_RETENTION_DAYS) -> int:
    """Prune per-item change history, finished refresh jobs, terminal alerts, and offers that no
    plan is linked to and that left their list, all older than `days`. A list of what is in
    stock alone says of such an offer only that it is sold out."""
    from apps.catalog.models import SupplierAlert

    cutoff = timezone.now() - timedelta(days=days)
    changes_deleted, _ = SupplierItemChange.objects.filter(detected_at__lt=cutoff).delete()
    jobs_deleted, _ = SupplierRefreshJob.objects.filter(
        status__in=[SupplierRefreshJob.Status.SUCCEEDED, SupplierRefreshJob.Status.FAILED],
        queued_at__lt=cutoff,
    ).delete()
    alerts_deleted, _ = SupplierAlert.objects.filter(
        status__in=[
            SupplierAlert.Status.SENT,
            SupplierAlert.Status.FAILED,
            SupplierAlert.Status.SKIPPED,
        ],
        created_at__lt=cutoff,
    ).delete()
    left = Q(is_active=False, removed_at__lt=cutoff)
    left |= Q(stock_inferred_oos=True, last_seen_at__lt=cutoff)
    offers_deleted, _ = SupplierItem.objects.only("pk").filter(left, plan_links=None).delete()
    return changes_deleted + jobs_deleted + alerts_deleted + offers_deleted


def refresh_snapshot(
    *,
    allow_drop: bool = False,
    confirm_drop_token: str | None = None,
    key: str = SNAPSHOT_KEY,
) -> SupplierSnapshot:
    """Synchronously claim, fetch, validate, and publish one supplier (CLI & tests)."""
    conn = get_connection_for(key)
    if conn is None:
        raise SupplierNotConfiguredError()

    token = uuid.uuid4().hex
    with transaction.atomic():
        row = _get_or_create_locked_snapshot(key)
        now = timezone.now()
        if confirm_drop_token is not None:
            active_drop_token = drop_warning_token(row)
            if not _tokens_match(active_drop_token, confirm_drop_token):
                raise SupplierFeedError("stale_drop_confirmation")
        waits_until = owner_waits_until(row)
        if waits_until and waits_until > now:
            wait = max(1, int((waits_until - now).total_seconds()))
            raise SupplierRateLimitError(wait)
        if _has_active_claim(row, now):
            raise SupplierRefreshInProgressError()
        if row.last_attempted_at is not None:
            elapsed = (now - row.last_attempted_at).total_seconds()
            if 0 <= elapsed < COOLDOWN_SECONDS:
                raise SupplierCooldownError(max(1, int(COOLDOWN_SECONDS - elapsed + 0.999)))
        claim_expires_at = now + timedelta(seconds=CLAIM_TTL_SECONDS)
        row.refresh_token = token
        row.refresh_expires_at = claim_expires_at
        row.last_attempted_at = now
        row.save(update_fields=["refresh_token", "refresh_expires_at", "last_attempted_at"])

    catalog_result, balance_result, err_code, retry_wait, wallet_err, err_detail = (
        _fetch_catalog_and_balance(conn, claim_expires_at=claim_expires_at)
    )
    published, pending_error = _publish_refresh_result_under_lock(
        key=key,
        claim_token=token,
        catalog_result=catalog_result,
        balance_result=balance_result,
        err_code=err_code,
        err_detail=err_detail,
        retry_wait=retry_wait,
        wallet_error_code=wallet_err,
        allow_drop=allow_drop,
        confirm_drop_token=confirm_drop_token,
        job_id=None,
    )
    if pending_error is not None:
        raise pending_error
    if published is None:
        raise SupplierFeedError("upstream_error")
    return published


_SECTION_PATTERNS: dict[str, re.Pattern[str]] = {key: pattern for key, _label, pattern in SECTIONS}


def classify_section(name: str) -> str:
    text = str(name or "")
    for key in _PRECEDENCE_SECTION_KEYS:
        if _SECTION_PATTERNS[key].search(text):
            return key
    for key, _label, pattern in SECTIONS:
        if key in _PRECEDENCE_SECTION_KEYS:
            continue
        if pattern.search(text):
            return key
    return "other"


def classify_item_section(name: str, upstream_category: str = "") -> str:
    """Classify an item by name first, falling back to its upstream category when generic."""
    section_key = classify_section(name)
    if section_key == "other" and upstream_category:
        section_key = classify_section(upstream_category)
    return section_key


def resolve_section_filter(section: str) -> tuple[str, tuple[str, ...]]:
    """Return `(normalized_key, matching_db_keys)` supporting split legacy aliases."""
    cleaned = (section or "").strip()
    if cleaned in SECTION_LABELS:
        return cleaned, (cleaned,)
    if cleaned in LEGACY_SECTION_ALIASES:
        return cleaned, (*LEGACY_SECTION_ALIASES[cleaned], cleaned)
    return "all", ()


def section_picture(section_key: str) -> dict[str, str]:
    """The section's brand logo, or the icon that stands for it."""
    slug = SECTION_LOGOS.get(section_key, "")
    return {
        "logo": f"img/supplier-brands/{slug}.svg" if slug else "",
        "icon": "" if slug else SECTION_ICONS.get(section_key, SECTION_ICONS["other"]),
    }


def section_label_for(section_key: str) -> str:
    if section_key in SECTION_LABELS:
        return str(SECTION_LABELS[section_key])
    if section_key in LEGACY_SECTION_LABELS:
        return str(LEGACY_SECTION_LABELS[section_key])
    return str(SECTION_LABELS["other"])


_BRAND_LOGOS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bopenrouter\b", re.I), "openrouter"),
    (re.compile(r"\bdeepseek\b", re.I), "deepseek"),
    (re.compile(r"\bmistral\b", re.I), "mistral"),
    (
        re.compile(
            r"\b(chatgpt|openai|sora|codex|gpt\s*(?:plus|pro|team|go|business|4o?|5))\b", re.I
        ),
        "openai",
    ),
    (re.compile(r"\b(claude|anthropic)\b", re.I), "claude"),
    (
        re.compile(r"\b(gemini|veo\s*[234]?|antigravity|google\s*ai|google\s*flow)\b", re.I),
        "gemini",
    ),
    (
        re.compile(r"\b(google\s*(?:one|drive|workspace)|(?:google|goolge)\s*ul+tra)\b", re.I),
        "google-one",
    ),
    (re.compile(r"\b(grok|supergrok|xai)\b", re.I), "grok"),
    (re.compile(r"\bperplexity\b", re.I), "perplexity"),
    (re.compile(r"\bpoe\b", re.I), "poe"),
    (re.compile(r"\bcursor\b", re.I), "cursor"),
    (re.compile(r"\b(github|copilot)\b", re.I), "github"),
    (re.compile(r"\bjetbrain(?:s)?\b", re.I), "jetbrains"),
    (re.compile(r"\bwindsurf\b", re.I), "windsurf"),
    (re.compile(r"\breplit\b", re.I), "replit"),
    (re.compile(r"\bvercel\b", re.I), "vercel"),
    (re.compile(r"\bsupabase\b", re.I), "supabase"),
    (re.compile(r"\brailway\b", re.I), "railway"),
    (re.compile(r"\bsentry\b", re.I), "sentry"),
    (re.compile(r"\bwarp\b", re.I), "warp"),
    (re.compile(r"\bmidjourney\b", re.I), "midjourney"),
    (re.compile(r"\b(eleven\s*labs?|elevanlabs|elevenslabs)\b", re.I), "elevenlabs"),
    (re.compile(r"\brunway\b", re.I), "runway"),
    (re.compile(r"\bkrea\b", re.I), "krea"),
    (re.compile(r"\bpika\b", re.I), "pika"),
    (re.compile(r"\bideogram\b", re.I), "ideogram"),
    (re.compile(r"\bcapcut\b", re.I), "capcut"),
    (re.compile(r"\bphotoshop\b", re.I), "photoshop"),
    (re.compile(r"\bpremiere\b", re.I), "premiere"),
    (re.compile(r"\bafter\s*effects\b", re.I), "after-effects"),
    (re.compile(r"\billustrator\b", re.I), "illustrator"),
    (re.compile(r"\blightroom\b", re.I), "lightroom"),
    (re.compile(r"\b(adobe|creative\s*cloud)\b", re.I), "adobe"),
    (re.compile(r"\bfigma\b", re.I), "figma"),
    (re.compile(r"\bframer\b", re.I), "framer"),
    (re.compile(r"\benvato\b", re.I), "envato"),
    (re.compile(r"\bfreepik\b", re.I), "freepik"),
    (re.compile(r"\bpicsart\b", re.I), "picsart"),
    (re.compile(r"\bdavinci\b", re.I), "davinci"),
    (re.compile(r"\b(youtube|ytb)\b", re.I), "youtube"),
    (re.compile(r"\bnetflix\b", re.I), "netflix"),
    (re.compile(r"\bspotify\b", re.I), "spotify"),
    (re.compile(r"\bdisney\b", re.I), "disney"),
    (re.compile(r"\bcrunchyroll\b", re.I), "crunchyroll"),
    (re.compile(r"\btidal\b", re.I), "tidal"),
    (re.compile(r"\bhbo\b", re.I), "hbo"),
    (re.compile(r"\bparamount\b", re.I), "paramount"),
    (re.compile(r"\btwitch\b", re.I), "twitch"),
    (re.compile(r"\bsoundcloud\b", re.I), "soundcloud"),
    (re.compile(r"\bsteam\b", re.I), "steam"),
    (re.compile(r"\b(playstation|psn|ps\s*plus)\b", re.I), "playstation"),
    (re.compile(r"\b(xbox|game\s*pass)\b", re.I), "xbox"),
    (re.compile(r"\b(roblox|robux)\b", re.I), "roblox"),
    (re.compile(r"\btelegram\b", re.I), "telegram"),
    (re.compile(r"\b(discord|nitro)\b", re.I), "discord"),
    (re.compile(r"\bzoom\b", re.I), "zoom"),
    (re.compile(r"\b(microsoft|ms\s*365|office\s*365|365)\b", re.I), "microsoft-365"),
    (re.compile(r"\blinkedin\b", re.I), "linkedin"),
    (re.compile(r"\b(x\s*premium|account\s*x\b|twitter)\b", re.I), "x"),
    (re.compile(r"\bnotion\b", re.I), "notion"),
    (re.compile(r"\bduolingo\b", re.I), "duolingo"),
    (re.compile(r"\bgrammarly\b", re.I), "grammarly"),
    (re.compile(r"\bcoursera\b", re.I), "coursera"),
    (re.compile(r"\budemy\b", re.I), "udemy"),
    (re.compile(r"\bquizlet\b", re.I), "quizlet"),
    (re.compile(r"\bscribd\b", re.I), "scribd"),
    (re.compile(r"\bmiro\b", re.I), "miro"),
    (re.compile(r"\braycast\b", re.I), "raycast"),
    (re.compile(r"\bproton\b", re.I), "proton"),
    (re.compile(r"\b1password\b", re.I), "1password"),
    (re.compile(r"\bbitwarden\b", re.I), "bitwarden"),
    (re.compile(r"\bdropbox\b", re.I), "dropbox"),
    (re.compile(r"\bslack\b", re.I), "slack"),
)


def resolve_brand_logo(name: str) -> str:
    """Return a self-hosted static SVG path for recognized services, or empty string."""
    for pattern, slug in _BRAND_LOGOS:
        if pattern.search(name):
            return f"img/supplier-brands/{slug}.svg"
    return ""


def resolve_brand(name: str, section_key: str) -> tuple[str, str, str]:
    for pattern, key, mono, tone in _BRAND_BADGES:
        if pattern.search(name):
            return key, mono, tone
    letters = "".join(ch for ch in name if ch.isascii() and ch.isalnum())[:2].upper() or "SP"
    return section_key, letters, "slate"


def _extract_duration_days(text: str) -> list[tuple[int, int, str]]:
    """Return bounded (hours, days, excerpt) tuples for explicit warranty durations."""
    found: list[tuple[int, int, str]] = []
    for pattern, unit in _DURATION_WARRANTY_PATTERNS:
        for match in pattern.finditer(text):
            raw_digits = match.group(1)
            if not raw_digits.isascii() or len(raw_digits) > 4:
                continue
            count = int(raw_digits)
            if count <= 0:
                continue
            eff_unit = match.group(2).lower() if unit == "unit" else unit
            if eff_unit == "h":
                if count > 168:
                    continue
                hours = count
                days = count // 24
            elif eff_unit == "d":
                hours = count * 24
                days = count
            elif eff_unit == "m":
                hours = count * 30 * 24
                days = count * 30
            elif eff_unit == "y":
                hours = count * 365 * 24
                days = count * 365
            else:
                hours = count * 24
                days = count
            if days > 3650:
                continue
            found.append((hours, days, match.group(0).strip()))
    return found


def _bucket_for_days(days: int) -> str:
    if days >= 28:
        return "days_28_plus"
    if days >= 8:
        return "days_8_27"
    return "short"


def _clean_excerpt_line(line: str) -> str:
    """Strip leading bullet/symbol/numbering markers while keeping trailing digits intact."""
    text = line.strip()
    while text:
        if text[0].isspace() or text[0] in "-*•·:" or unicodedata.category(text[0]) in ("So", "Cf"):
            text = text[1:].lstrip()
            continue
        match = _LEADING_NUMBER_RE.match(text)
        if match:
            text = text[match.end() :].lstrip()
            continue
        break
    return text.strip()


def _subject_tokens(text: str) -> set[str]:
    """Extract non-generic identifying tokens (brand/feature names) from a phrase."""
    tokens: set[str] = set()
    for raw in _WORD_TOKEN_RE.findall(text.lower()):
        if len(raw) < 2 or _DURATION_TOKEN_RE.match(raw):
            continue
        if raw in _GENERIC_DENIAL_TOKENS:
            continue
        tokens.add(raw)
    return tokens


def _offered_product_tokens(name: str) -> set[str]:
    """Identify the offered product's core tokens from its title, excluding warranty clauses."""
    # Strip parenthetical notes and trailing warranty/denial segments so add-on exclusions
    # placed in the title don't pollute the offered product's own identity.
    head = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", name)
    head = _SUBJECT_NOT_COVERED_RE.sub(" ", head)
    for marker in (_NO_WARRANTY_RE, _EXCLUSION_RE, _FULL_WARRANTY_RE):
        match = marker.search(head)
        if match:
            head = head[: match.start()]
    return _subject_tokens(head)


def _is_scoped_target(target_phrase: str, product_tokens: set[str]) -> bool:
    """Return True only when a denial targets a concrete add-on distinct from the offered product."""
    if _WHOLE_OFFER_DENIAL_RE.search(f"no warranty for {target_phrase}"):
        return False
    for part in re.split(r"\s+(?:and|or|&)\s+|/", target_phrase, flags=re.I):
        piece = part.strip()
        if piece and _WHOLE_OFFER_DENIAL_RE.search(f"no warranty for {piece}"):
            return False
    target_tokens = _subject_tokens(target_phrase)
    if not target_tokens:
        return False
    if target_tokens & product_tokens:
        return False
    return True


def _iter_warranty_clauses(text: str) -> list[str]:
    """Split text into cleaned clauses, separating mixed positive and negative segments."""
    clauses: list[str] = []
    for raw_line in text.splitlines():
        for sentence in _SENTENCE_SPLIT_RE.split(raw_line):
            cleaned = _clean_excerpt_line(sentence).strip("()[] ")
            if not cleaned:
                continue
            has_pos = bool(_extract_duration_days(cleaned) or _FULL_WARRANTY_RE.search(cleaned))
            has_neg = bool(_NO_WARRANTY_RE.search(cleaned) or _EXCLUSION_RE.search(cleaned))
            if has_pos and has_neg and _CLAUSE_SPLIT_RE.search(cleaned):
                for part in _CLAUSE_SPLIT_RE.split(cleaned):
                    piece = _clean_excerpt_line(part).strip("()[] ")
                    if piece:
                        clauses.append(piece)
            else:
                clauses.append(cleaned)
    return clauses


def _is_misuse_target(target_phrase: str, product_tokens: set[str]) -> bool:
    """True when a denial target names a concrete misuse action rather than the whole product.

    Examples: "this account deletion" or "ChatGPT Plus password changes" are misuse
    conditions (retaining qualifying warranty duration), while "this product and
    password changes" still contains a standalone whole-offer denial and returns False.
    """
    if not _MISUSE_ACTION_RE.search(target_phrase):
        return False
    parts = [
        p.strip() for p in re.split(r"\s+(?:and|or|&)\s+|/", target_phrase, flags=re.I) if p.strip()
    ]
    for part in parts:
        if _MISUSE_ACTION_RE.search(part):
            continue
        if _WHOLE_OFFER_DENIAL_RE.search(f"no warranty for {part}"):
            return False
        part_tokens = _subject_tokens(part)
        if part_tokens and (part_tokens & product_tokens):
            return False
    return True


def _inspect_denials(text: str, product_tokens: set[str]) -> tuple[str, str]:
    """Classify denial clauses symmetrically into (outright_or_ambiguous, scoped_caveat).

    Whole-offer and self-referential denials take precedence over misuse keywords in the
    same clause so an outright denial never preserves a qualifying duration, while a
    clause whose direct target is a named misuse action retains its duration.
    """
    outright = ""
    scoped = ""
    for clause in _iter_warranty_clauses(text):
        has_no = bool(_NO_WARRANTY_RE.search(clause))
        has_excl = bool(_EXCLUSION_RE.search(clause))
        if not has_no and not has_excl:
            continue
        for_match = _DENIAL_FOR_TARGET_RE.search(clause)
        if for_match:
            target = for_match.group(1)
            direct_target = _TARGET_QUALIFIER_SPLIT_RE.split(target, maxsplit=1)[0].strip(" ,;:-()")
            if not direct_target or _WHOLE_OFFER_DENIAL_RE.search(
                f"no warranty for {direct_target}"
            ):
                if not outright:
                    outright = clause[:90]
                continue
            if _is_misuse_target(direct_target, product_tokens):
                if not scoped:
                    scoped = for_match.group(0).strip()[:90]
                continue
            if not _is_scoped_target(direct_target, product_tokens):
                if not outright:
                    outright = clause[:90]
                continue
            if not scoped:
                scoped = for_match.group(0).strip()[:90]
            continue
        subj_match = _SUBJECT_NOT_COVERED_RE.search(clause)
        if subj_match:
            target = subj_match.group(1)
            direct_target = _TARGET_QUALIFIER_SPLIT_RE.split(target, maxsplit=1)[0].strip(" ,;:-()")
            if not direct_target or _WHOLE_OFFER_DENIAL_RE.search(
                f"no warranty for {direct_target}"
            ):
                if not outright:
                    outright = clause[:90]
                continue
            if _is_misuse_target(direct_target, product_tokens):
                if not scoped:
                    scoped = clause[:90]
                continue
            if not _is_scoped_target(direct_target, product_tokens):
                if not outright:
                    outright = clause[:90]
                continue
            if not scoped:
                scoped = clause[:90]
            continue
        if _WHOLE_OFFER_DENIAL_RE.search(clause):
            if not outright:
                outright = clause[:90]
            continue
        if _MISUSE_CAVEAT_RE.search(clause):
            if not scoped:
                scoped = clause[:90]
            continue
        if not outright:
            outright = clause[:90]
    return outright, scoped


def resolve_warranty(
    name: str,
    description: str,
    *,
    structured_days: int | None = None,
    structured_minutes: int | None = None,
    structured_type: str = "",
    structured_text: str = "",
) -> WarrantyInfo:
    """Resolve warranty from both text and structured API fields under one denial rule.

    An outright whole-offer or self-referential denial in name, description, or
    structured warranty text always clears `min_days`, even when structured days
    are provided. Genuine misuse caveats retain `min_days`.
    """
    name, description, structured_text = (
        _WIDE_GAP_RE.sub(lambda gap: "\n" if "\n" in gap[0] else " ", text)
        for text in (name, description, structured_text)
    )
    product_tokens = _offered_product_tokens(name)
    name_outright, name_scoped = _inspect_denials(name, product_tokens)
    desc_outright, desc_scoped = _inspect_denials(description, product_tokens)
    struct_outright, struct_scoped = (
        _inspect_denials(structured_text, product_tokens) if structured_text else ("", "")
    )
    norm_type = structured_type.strip().lower()
    if norm_type in {"none", "no_warranty", "no"} and not struct_outright:
        struct_outright = structured_text.strip()[:90] or "No warranty"
    elif (
        structured_minutes is not None
        and structured_minutes == 0
        and not structured_days
        and norm_type not in {"full", "full_term"}
        and not struct_outright
    ):
        struct_outright = structured_text.strip()[:90] or "No warranty"

    outright_excerpt = name_outright or desc_outright or struct_outright
    scoped_excerpt = name_scoped or desc_scoped or struct_scoped

    name_full = _FULL_WARRANTY_RE.search(name)
    desc_full = _FULL_WARRANTY_RE.search(description)
    struct_full = norm_type in {"full", "full_term"} or bool(
        structured_text and _FULL_WARRANTY_RE.search(structured_text)
    )
    name_durs = _extract_duration_days(name)
    desc_durs = _extract_duration_days(description)
    struct_durs: list[tuple[int, int, str]] = []
    if structured_days is not None and structured_days > 0:
        struct_durs.append((structured_days * 24, structured_days, f"{structured_days}D warranty"))
    elif structured_minutes is not None and structured_minutes > 0:
        hours = max(1, structured_minutes // 60)
        days = structured_minutes // 1440
        label = (
            f"{days}D warranty"
            if structured_minutes % 1440 == 0 and days > 0
            else f"{hours}H warranty"
        )
        struct_durs.append((hours, days, label))
    if structured_text:
        struct_durs.extend(_extract_duration_days(structured_text))

    all_durs = [*struct_durs, *name_durs, *desc_durs]

    distinct_hours = {hours for hours, _days, _label in all_durs}
    duration_conflict = len(distinct_hours) > 1
    has_positive_claim = bool(all_durs or name_full or desc_full or struct_full)
    min_days = (
        min(days for _hours, days, _label in all_durs)
        if (all_durs and not outright_excerpt)
        else None
    )

    snippets: list[str] = []

    def _add_snippet(text: str) -> None:
        cleaned = text.strip()
        if cleaned and cleaned.lower() not in {s.lower() for s in snippets}:
            snippets.append(cleaned)

    if struct_durs:
        _add_snippet(struct_durs[0][2])
        primary_hours = struct_durs[0][0]
        for hours, _days, label in all_durs[1:]:
            if hours != primary_hours:
                _add_snippet(label)
                break
    elif name_durs:
        _add_snippet(name_durs[0][2])
        primary_hours = name_durs[0][0]
        for hours, _days, label in all_durs[1:]:
            if hours != primary_hours:
                _add_snippet(label)
                break
    elif desc_durs:
        if name_full:
            _add_snippet(name_full.group(0))
        if name_outright:
            no_match = _NO_WARRANTY_RE.search(name_outright)
            _add_snippet(no_match.group(0) if no_match else name_outright)
        _add_snippet(desc_durs[0][2])
        primary_hours = desc_durs[0][0]
        for hours, _days, label in desc_durs[1:]:
            if hours != primary_hours:
                _add_snippet(label)
                break
    else:
        if name_full:
            _add_snippet(name_full.group(0))
        elif struct_full:
            _add_snippet(structured_text.strip()[:90] or "Full warranty")
        if name_outright:
            no_match = _NO_WARRANTY_RE.search(name_outright)
            _add_snippet(no_match.group(0) if no_match else name_outright)

    if outright_excerpt and has_positive_claim:
        _add_snippet(outright_excerpt)
    if scoped_excerpt and (has_positive_claim or not outright_excerpt):
        _add_snippet(scoped_excerpt)

    if not snippets and structured_text.strip():
        _add_snippet(structured_text.strip()[:90])
    if not snippets:
        for line in description.splitlines():
            cleaned = _clean_excerpt_line(line)
            if cleaned and _WARRANTY_LINE_RE.search(cleaned):
                _add_snippet(cleaned[:90])
                break

    summary = " · ".join(snippets[:3])

    if outright_excerpt and not has_positive_claim:
        return WarrantyInfo(bucket="none", summary=summary, min_days=None)
    if outright_excerpt and has_positive_claim:
        return WarrantyInfo(bucket="conditional", summary=summary, min_days=None)
    if scoped_excerpt or duration_conflict:
        return WarrantyInfo(bucket="conditional", summary=summary, min_days=min_days)
    if all_durs:
        return WarrantyInfo(
            bucket=_bucket_for_days(min_days or 0),
            summary=summary,
            min_days=min_days,
        )
    if name_full or desc_full or struct_full:
        return WarrantyInfo(bucket="full_term", summary=summary, min_days=None)
    return WarrantyInfo(bucket="unknown", summary=summary, min_days=None)


def extract_warranty(name: str, description: str) -> WarrantyInfo:
    """Inspect both name and description symmetrically and surface supplier wording honestly."""
    return resolve_warranty(name, description)


def sanitize_query_text(raw: str, *, max_len: int = MAX_QUERY_CODEPOINTS) -> str:
    """Strip NUL bytes and lone surrogates, then trim before and after codepoint clamping."""
    cleaned = "".join(
        ch for ch in str(raw or "") if ch != "\x00" and not (0xD800 <= ord(ch) <= 0xDFFF)
    )
    return cleaned.strip()[:max_len].strip()


def clamp_search_query(raw: str) -> str:
    """Sanitize, trim, clamp to MAX_QUERY_CODEPOINTS, then trim again so browser and server match."""
    return sanitize_query_text(raw, max_len=MAX_QUERY_CODEPOINTS)


def supplier_freshness_state(
    snapshot: SupplierSnapshot | None, *, now: datetime | None = None
) -> str:
    """Classify a supplier's catalog freshness: never, unverified, stale, or fresh.

    Offers from a supplier whose latest refresh failed are treated as unverified
    even when the last successful fetch occurred inside the six-hour window.
    """
    if snapshot is None or snapshot.fetched_at is None:
        return "never"
    if snapshot.last_error_code:
        return "unverified"
    ref = now or timezone.now()
    if (ref - snapshot.fetched_at) > STALE_AFTER:
        return "stale"
    return "fresh"


def format_currency_amount(price_str: str, currency: str) -> str:
    """Format native prices without ever disguising non-USD currencies as dollars."""
    code = (currency or "USD").strip().upper()
    val = Decimal(str(price_str))
    if code == TOMAN:
        return formatting.panel_toman(val)
    text = format(val, "f")
    if code in USD_EQUIVALENT_CURRENCIES:
        if "." not in text:
            formatted = f"{text}.00"
        else:
            whole, frac = text.split(".", 1)
            formatted = f"{whole}.{frac.ljust(2, '0')}"
        return f"${formatted}" if code == "USD" else f"{formatted} USDT"
    if "." in text:
        text = text.rstrip("0").rstrip(".") or "0"
    if "." not in text:
        text = f"{int(text):,}"
    return f"{text} {code}"


def format_wallet_balance(snapshot: SupplierSnapshot | None) -> str:
    """Render read-only supplier wallet balances cleanly without floats."""
    if snapshot is None or snapshot.wallet_balance_amount is None:
        return ""
    parts = [
        format_currency_amount(
            _trim_decimal_str(snapshot.wallet_balance_amount),
            snapshot.wallet_balance_currency or "USD",
        )
    ]
    if snapshot.wallet_secondary_amount is not None and snapshot.wallet_secondary_currency:
        parts.append(
            format_currency_amount(
                _trim_decimal_str(snapshot.wallet_secondary_amount),
                snapshot.wallet_secondary_currency,
            )
        )
    return " · ".join(parts)


def aggregate_wallet_balances(snapshots: Iterable[SupplierSnapshot]) -> str:
    """Sum cached supplier wallet balances per currency without ever mixing currencies."""
    totals: dict[str, Decimal] = {}
    for snap in snapshots:
        if snap.wallet_balance_amount is not None:
            cur = (snap.wallet_balance_currency or "USD").strip().upper()
            totals[cur] = totals.get(cur, Decimal("0")) + snap.wallet_balance_amount
        if snap.wallet_secondary_amount is not None and snap.wallet_secondary_currency:
            sec_cur = snap.wallet_secondary_currency.strip().upper()
            totals[sec_cur] = totals.get(sec_cur, Decimal("0")) + snap.wallet_secondary_amount
    if not totals:
        return ""
    ordered_codes = sorted(
        totals.keys(),
        key=lambda code: (0 if code == "USD" else (1 if code == "USDT" else 2), code),
    )
    return " · ".join(
        format_currency_amount(_trim_decimal_str(totals[code]), code) for code in ordered_codes
    )


def parse_usd_bound(raw: str) -> Decimal | None:
    """Parse an optional non-negative USD filter bound; raise ValidationError on invalid input."""
    cleaned = str(raw or "").strip().translate(_ALL_DIGITS_TO_LATIN)
    if not cleaned:
        return None
    if cleaned.startswith("$"):
        cleaned = cleaned[1:].strip()
    if not cleaned or len(cleaned) > 24 or not _USD_BOUND_RE.fullmatch(cleaned):
        raise ValidationError(_("مبلغ دلاری را با عدد وارد کنید، مثل ۱۲٫۵ یا ۱۲.۵."))
    normalized = cleaned.replace(",", "").replace("٬", "").replace("٫", ".")
    try:
        val = Decimal(normalized)
    except InvalidOperation:
        raise ValidationError(_("مبلغ دلاری را با عدد وارد کنید، مثل ۱۲٫۵ یا ۱۲.۵.")) from None
    if not val.is_finite() or val < 0 or val > MAX_PRICE_USD:
        raise ValidationError(_("مبلغ دلاری باید بین ۰ تا ۱,۰۰۰,۰۰۰ دلار باشد."))
    return val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def parse_toman_rate(raw: str) -> int | None:
    """Parse a positive bounded whole-toman USDT rate from Persian, Arabic, or Latin digits."""
    cleaned = raw.strip().translate(_ALL_DIGITS_TO_LATIN)
    if not cleaned:
        return None
    if len(cleaned) > 32 or not (
        _PLAIN_RATE_RE.fullmatch(cleaned) or _GROUPED_RATE_RE.fullmatch(cleaned)
    ):
        raise ValidationError(_("نرخ تتر را به تومان و بدون اعشار وارد کنید، مثل ۹۵,۰۰۰."))
    digits = cleaned.replace(",", "").replace("٬", "")
    value = int(digits)
    if value < 1 or value > SupplierSnapshot.MAX_USDT_RATE_TOMAN:
        raise ValidationError(_("نرخ تتر باید بین ۱ تا ۱۰۰,۰۰۰,۰۰۰ تومان باشد."))
    return value


# The dearest currency there is stands at about 0.3 for one Tether.
MIN_CURRENCY_RATE = Decimal("0.1")


def parse_currency_rate(raw: str) -> Decimal | None:
    """Parse how many units of another currency one Tether is, with at most four decimals.

    A comma only parts thousands: read as nothing at all it would make 815 of «81,5».
    """
    cleaned = raw.strip().translate(_ALL_DIGITS_TO_LATIN)
    if not cleaned:
        return None
    if not re.fullmatch(
        r"([0-9]{1,7}|[0-9]{1,3}([,٬][0-9]{3}){1,2})([.٫/][0-9]{1,4})?", cleaned
    ) or not (value := Decimal(re.sub(r"[٫/]", ".", re.sub(r"[,٬]", "", cleaned)))):
        raise ValidationError(_("نرخ را با عدد وارد کنید، مثل ۸۱.۵."))
    if value < MIN_CURRENCY_RATE:
        raise ValidationError(
            _("این نرخ خیلی کم است. بنویسید هر تتر چند واحد از این ارز می‌شود، مثل ۸۱.۵.")
        )
    return value


def estimate_toman(price_str: str, rate_toman: int | None) -> int | None:
    """Exact Decimal half-up multiplication matching browser BigInt arithmetic."""
    if rate_toman is None:
        return None
    result = (Decimal(price_str) * Decimal(rate_toman)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return int(result)


def format_usd_display(price_str: str) -> str:
    """Display USD amounts with at least two decimal places while keeping exact sub-cent precision."""
    val = Decimal(price_str)
    text = format(val, "f")
    if "." not in text:
        return f"${text}.00"
    whole, frac = text.split(".", 1)
    if len(frac) < 2:
        frac = frac.ljust(2, "0")
    return f"${whole}.{frac}"


def format_estimate_toman(amount: int | None) -> str:
    """Format an estimated supplier cost in toman; renders zero numerically, never 'Free'."""
    if amount is None:
        return ""
    number = formatting.panel_toman(amount, with_unit=False)
    return f"{number} {gettext('تومان')}"


def _warranty_filter_q(warranty: str) -> Q:
    if warranty in {"days_28_plus", "days_8_27", "short"}:
        if warranty == "days_28_plus":
            return Q(warranty_bucket="days_28_plus") | (
                Q(warranty_bucket="conditional") & Q(warranty_min_days__gte=28)
            )
        if warranty == "days_8_27":
            return Q(warranty_bucket="days_8_27") | (
                Q(warranty_bucket="conditional")
                & Q(warranty_min_days__gte=8, warranty_min_days__lte=27)
            )
        return Q(warranty_bucket="short") | (
            Q(warranty_bucket="conditional") & Q(warranty_min_days__lt=8)
        )
    return Q(warranty_bucket=warranty)


ENDLESS_LABELS = frozenset({"lifetime", "perpetual"})
_PLAIN_LENGTH_RE = re.compile(r"(\d{1,4})\s*(d|days?|m|months?|y|years?)", re.IGNORECASE)


def length_label(number: int, unit: str) -> str:
    """«۳ ماه», and "3 months" in the English panel."""
    pattern = {
        "d": ngettext("%(number)s روز", "%(number)s روز", number),
        "m": ngettext("%(number)s ماه", "%(number)s ماه", number),
        "y": ngettext("%(number)s سال", "%(number)s سال", number),
    }[unit]
    return pattern % {"number": formatting.to_panel_digits(number)}


def _format_duration_human(duration_days: int | None, duration_label: str) -> str:
    if duration_days is not None and duration_days > 0:
        if duration_days >= 365 and duration_days % 365 == 0:
            return length_label(duration_days // 365, "y")
        if duration_days >= 30 and duration_days % 30 == 0:
            return length_label(duration_days // 30, "m")
        return length_label(duration_days, "d")
    label = duration_label.strip()
    if match := _PLAIN_LENGTH_RE.fullmatch(label):
        return length_label(int(match[1]), match[2][0].lower())
    if label.lower() in ENDLESS_LABELS:
        return gettext("بدون پایان")
    if label.lower() == "not specified":
        return ""
    # A range or a count of uses stays the way the supplier wrote it.
    return label


def serialize_supplier_item(
    obj: SupplierItem,
    *,
    rate_toman: int | None,
    now: datetime | None = None,
    with_description: bool = True,
) -> dict[str, Any]:
    """Convert a `SupplierItem` (with `select_related('supplier')`) into display dict.

    A list that defers the description leaves it out, or every row would fetch its own."""
    sup = obj.supplier
    price_str = _trim_decimal_str(obj.price_amount)
    usd_str = (
        _trim_decimal_str(obj.usd_equivalent_price) if obj.usd_equivalent_price is not None else ""
    )
    sec_str = (
        _trim_decimal_str(obj.secondary_price_amount)
        if obj.secondary_price_amount is not None
        else ""
    )
    est = estimate_toman(usd_str, rate_toman) if usd_str else None
    brand_key, brand_mono, brand_tone = resolve_brand(obj.name, obj.section_key)
    ref_now = now or timezone.now()
    freshness = supplier_freshness_state(sup, now=ref_now)
    hint_cutoff = ref_now - CHANGE_HINT_TTL
    price_recent = (
        obj.previous_price_amount is not None
        and obj.price_changed_at is not None
        and obj.price_changed_at >= hint_cutoff
    )
    restock_recent = (
        obj.restocked_at is not None
        and obj.restocked_at >= hint_cutoff
        and obj.stock_status in ("in_stock", "manual")
    )
    price_hint = ""
    if price_recent and obj.previous_price_amount is not None:
        if obj.previous_price_currency and obj.previous_price_currency != obj.price_currency:
            price_hint = "currency_changed"
        elif obj.price_amount < obj.previous_price_amount:
            price_hint = "price_drop"
        elif obj.price_amount > obj.previous_price_amount:
            price_hint = "price_hike"

    if restock_recent and (
        not price_hint
        or (
            obj.restocked_at is not None
            and obj.price_changed_at is not None
            and obj.restocked_at >= obj.price_changed_at
        )
    ):
        change_hint = "restocked"
    else:
        change_hint = price_hint
    return {
        "id": obj.pk,
        "supplier_key": sup.key,
        "supplier_label": sup.label,
        "supplier_monogram": sup.monogram,
        "supplier_has_avatar": bool(sup.avatar_sha256),
        "supplier_avatar_sha256": sup.avatar_sha256,
        "supplier_fetched_at": sup.fetched_at,
        "supplier_freshness": freshness,
        "supplier_last_error_code": sup.last_error_code,
        "product_id": obj.product_id,
        "source_index": obj.source_index,
        "name": obj.name,
        "name_sort_key": obj.name_sort_key or fold_for_match(obj.name),
        "description": obj.description if with_description else "",
        "product_type": obj.product_type,
        "product_type_label": product_type_label(obj.product_type),
        "access_type": obj.access_type,
        "access_type_label": str(ACCESS_TYPE_LABELS.get(obj.access_type, obj.access_type)),
        "duration_days": obj.duration_days,
        "duration_label": _format_duration_human(obj.duration_days, obj.duration_label),
        "min_quantity": obj.min_quantity,
        "max_quantity": obj.max_quantity,
        "region": obj.region,
        "upstream_category": obj.upstream_category,
        "price_amount": price_str,
        "price_currency": obj.price_currency,
        "price_display": format_currency_amount(price_str, obj.price_currency),
        "price_usd_display": format_usd_display(usd_str) if usd_str else "",
        "usd_equivalent_price": usd_str,
        "secondary_price_amount": sec_str,
        "secondary_price_currency": obj.secondary_price_currency,
        "secondary_price_display": (
            format_currency_amount(sec_str, obj.secondary_price_currency)
            if sec_str and obj.secondary_price_currency
            else ""
        ),
        "stock_status": obj.stock_status,
        "stock_inferred_oos": obj.stock_inferred_oos,
        "available": obj.available,
        "sold": obj.sold,
        "stock_label": str(STOCK_LABELS.get(obj.stock_status, STOCK_LABELS["unknown"])),
        "section_key": obj.section_key,
        "section_label": section_label_for(obj.section_key),
        "warranty_bucket": obj.warranty_bucket,
        "warranty_label": str(WARRANTY_LABELS.get(obj.warranty_bucket, WARRANTY_LABELS["unknown"])),
        "warranty_summary": obj.warranty_summary,
        "warranty_min_days": obj.warranty_min_days,
        "brand_key": brand_key,
        "brand_mono": brand_mono,
        "brand_tone": brand_tone,
        "brand_logo": resolve_brand_logo(obj.name),
        "promotions": obj.promotions if isinstance(obj.promotions, list) else [],
        "purchase_requirements": (
            obj.purchase_requirements if isinstance(obj.purchase_requirements, dict) else {}
        ),
        "estimated_toman": est,
        "estimated_toman_display": format_estimate_toman(est),
        "change_hint": change_hint,
        "restocked_recently": restock_recent,
        "previous_price_display": (
            format_currency_amount(
                _trim_decimal_str(obj.previous_price_amount),
                obj.previous_price_currency or obj.price_currency,
            )
            if price_recent and obj.previous_price_amount is not None and price_hint
            else ""
        ),
        "price_changed_at": obj.price_changed_at,
        "restocked_at": obj.restocked_at,
    }


_DEFERRED_SUPPLIER_COLS_FOR_ITEMS = (
    "supplier__avatar_data",
    "supplier__avatar_mime",
    "supplier__items",
    "supplier__notes",
    "supplier__last_diff_summary",
    "supplier__external_id",
    "supplier__language",
    "supplier__kind",
    "supplier__catalog_mode",
    "supplier__usdt_rate_toman",
    "supplier__rate_mirrored",
    "supplier__wallet_balance_amount",
    "supplier__wallet_balance_currency",
    "supplier__wallet_secondary_amount",
    "supplier__wallet_secondary_currency",
    "supplier__wallet_balance_updated_at",
    "supplier__wallet_checked_at",
    "supplier__wallet_error_code",
    "supplier__currency",
    "supplier__source_lang",
    "supplier__item_count",
    "supplier__items_synced_at",
    "supplier__last_attempted_at",
    "supplier__last_error_at",
    "supplier__retry_after_until",
    "supplier__refresh_token",
    "supplier__refresh_expires_at",
)


_SEARCH_WORD_RE = re.compile(r"[^\W_]+")


def whole_words_q(text: str) -> Q:
    """Every word of the text, each as a word of its own in the offer's name or text."""
    folded = fold_for_match(text)
    words = list(dict.fromkeys(_SEARCH_WORD_RE.findall(folded)))[:MAX_QUERY_WORDS]
    if not words:
        return Q(search_text__contains=folded)
    condition = Q()
    for word in words:
        # The plain search is the cheaper of the two and leaves the pattern few rows to read.
        condition &= Q(search_text__contains=word) & Q(
            search_text__regex=rf"(?<![[:alnum:]]){re.escape(word)}(?![[:alnum:]])"
        )
    return condition


def query_supplier_items(
    *,
    supplier_keys: list[str] | None = None,
    section: str = "all",
    q: str = "",
    stock: str = "all",
    warranty: str = "all",
    product_type: str = "all",
    currency: str = "all",
    min_usd: Decimal | None = None,
    max_usd: Decimal | None = None,
    fresh_only: bool = False,
    linked: str = "all",
    only: Iterable[int] | None = None,
    sort: str = "cheapest_available",
    group_by_section: bool = False,
    now: datetime | None = None,
    whole_words: bool = False,
    closeness: Callable[[SupplierItem], int] | None = None,
) -> tuple[Any, dict[str, int]]:
    """Build a deterministically ordered `SupplierItem` queryset and section counts.

    A search matches the whole phrase; only a phrase no offer holds falls back to every
    word on its own, so «netflix 1 month» still finds «Netflix Premium 1 Month». With
    ``whole_words`` part of a word is not a match. The order «match» asks ``closeness`` for
    each offer's rank by its name, category and length, puts the smallest first as
    ``_closeness``, and orders offers of one rank like the cheapest available."""
    ref_now = now or timezone.now()
    stale_cutoff = ref_now - STALE_AFTER
    is_verified_fresh = (
        Q(supplier__fetched_at__isnull=False)
        & Q(supplier__fetched_at__gt=stale_cutoff)
        & Q(supplier__last_error_code="")
        & Q(stock_inferred_oos=False)
    )
    base_qs = (
        SupplierItem.objects.filter(is_active=True)
        .select_related("supplier")
        .defer(*_DEFERRED_SUPPLIER_COLS_FOR_ITEMS)
    )
    if supplier_keys is not None:
        clean_keys = [sanitize_query_text(k, max_len=32) for k in supplier_keys]
        base_qs = base_qs.filter(supplier__key__in=[k for k in clean_keys if k])

    if stock == "available":
        base_qs = base_qs.filter(stock_status__in=["in_stock", "manual"])
    elif stock in ("in_stock", "manual", "out_of_stock", "unknown"):
        base_qs = base_qs.filter(stock_status=stock)

    if fresh_only:
        base_qs = base_qs.filter(is_verified_fresh & Q(stock_status="in_stock"))

    if warranty != "all" and warranty in WARRANTY_LABELS:
        base_qs = base_qs.filter(_warranty_filter_q(warranty))

    clean_type = sanitize_query_text(product_type, max_len=64) if product_type != "all" else "all"
    if clean_type == OTHER_PRODUCT_TYPE:
        base_qs = base_qs.exclude(product_type__in=["", *PRODUCT_TYPE_LABELS])
    elif clean_type != "all" and clean_type:
        base_qs = base_qs.filter(product_type__in=product_types_named_like(clean_type))

    clean_currency = sanitize_query_text(currency, max_len=16) if currency != "all" else "all"
    if clean_currency == "usd_group":
        base_qs = base_qs.filter(price_currency__in=USD_EQUIVALENT_CURRENCIES)
    elif clean_currency and clean_currency != "all":
        base_qs = base_qs.filter(price_currency=clean_currency.upper())

    if only is not None:
        base_qs = base_qs.filter(pk__in=only)

    if min_usd is not None:
        base_qs = base_qs.filter(usd_equivalent_price__gte=min_usd)
    if max_usd is not None:
        base_qs = base_qs.filter(usd_equivalent_price__lte=max_usd)

    if linked == "linked":
        base_qs = base_qs.filter(
            Exists(PlanSupplierLink.objects.filter(supplier_item=OuterRef("pk")))
        )
    elif linked == "unlinked":
        base_qs = base_qs.filter(
            ~Exists(PlanSupplierLink.objects.filter(supplier_item=OuterRef("pk")))
        )

    needle = fold_for_match(clamp_search_query(q))
    if needle and whole_words:
        base_qs = base_qs.filter(whole_words_q(needle))
    elif needle:
        phrase_qs = base_qs.filter(search_text__contains=needle)
        words = list(dict.fromkeys(needle.split()))[:MAX_QUERY_WORDS]
        if len(words) > 1 and not phrase_qs.exists():
            for word in words:
                base_qs = base_qs.filter(search_text__contains=word)
        else:
            base_qs = phrase_qs

    section_counts = {
        row["section_key"]: int(row["total"])
        for row in base_qs.values("section_key").annotate(total=Count("id"))
    }

    qs = base_qs
    _norm_sec, matching_sections = resolve_section_filter(section)
    if matching_sections:
        if len(matching_sections) == 1:
            qs = qs.filter(section_key=matching_sections[0])
        else:
            qs = qs.filter(section_key__in=matching_sections)

    section_prefix: tuple[str, ...] = ()
    if group_by_section:
        qs = qs.annotate(
            _section_rank=Case(
                *[
                    When(section_key=sec_key, then=Value(idx))
                    for sec_key, idx in SECTION_ORDER.items()
                ],
                default=Value(999),
                output_field=IntegerField(),
            )
        )
        section_prefix = ("_section_rank",)

    tie: tuple[Any, ...] = (
        "supplier__sort_order",
        "supplier_id",
        "source_index",
        Collate("product_id", "C"),
        "id",
    )

    match_prefix: tuple[str, ...] = ()
    if sort == "match" and closeness is not None:
        ranks: dict[int, list[int]] = {}
        named = SupplierItem.objects.filter(pk__in=qs.values("pk")).only(
            "name", "upstream_category", "duration_days", "duration_label"
        )
        for item in named:
            ranks.setdefault(closeness(item), []).append(item.pk)
        qs = qs.annotate(
            _closeness=Case(
                *[When(pk__in=pks, then=Value(rank)) for rank, pks in ranks.items()],
                default=Value(999),
                output_field=IntegerField(),
            )
        )
        match_prefix = ("_closeness",)

    # A price of zero is a supplier's trial entry, not the cheapest offer.
    is_priced = Q(usd_equivalent_price__gt=0)
    if sort in {"cheapest_available", "match"}:
        qs = qs.annotate(
            _offer_tier=Case(
                When(
                    is_verified_fresh & Q(stock_status="in_stock") & is_priced,
                    then=Value(0),
                ),
                When(
                    is_verified_fresh & Q(stock_status="manual") & is_priced,
                    then=Value(1),
                ),
                When(
                    ~is_verified_fresh & Q(stock_status__in=["in_stock", "manual"]) & is_priced,
                    then=Value(2),
                ),
                When(
                    Q(stock_status="unknown") & is_priced,
                    then=Value(3),
                ),
                When(
                    Q(stock_status__in=["in_stock", "manual", "unknown"]) & ~is_priced,
                    then=Value(4),
                ),
                default=Value(5),
                output_field=IntegerField(),
            )
        ).order_by(
            *section_prefix,
            *match_prefix,
            "_offer_tier",
            F("usd_equivalent_price").asc(nulls_last=True),
            F("supplier__fetched_at").desc(nulls_last=True),
            Collate("price_currency", "C"),
            "price_amount",
            *tie,
        )
    elif sort == "price_asc":
        qs = qs.annotate(
            _usd_missing=Case(
                When(is_priced, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        ).order_by(
            *section_prefix,
            "_usd_missing",
            F("usd_equivalent_price").asc(nulls_last=True),
            Collate("price_currency", "C"),
            "price_amount",
            *tie,
        )
    elif sort == "price_desc":
        qs = qs.annotate(
            _usd_missing=Case(
                When(is_priced, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        ).order_by(
            *section_prefix,
            "_usd_missing",
            F("usd_equivalent_price").desc(nulls_last=True),
            Collate("price_currency", "C"),
            "-price_amount",
            *tie,
        )
    elif sort == "sold":
        # What cannot be bought now comes last, however much of it was once sold.
        qs = qs.annotate(
            _unavailable=Case(
                When(stock_status="out_of_stock", then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        ).order_by(*section_prefix, "_unavailable", "-sold", *tie)
    elif sort == "stock":
        qs = qs.annotate(
            _stock_rank=Case(
                When(stock_status="in_stock", then=Value(0)),
                When(stock_status="manual", then=Value(1)),
                When(stock_status="unknown", then=Value(2)),
                When(stock_status="out_of_stock", then=Value(3)),
                default=Value(4),
                output_field=IntegerField(),
            ),
            _avail_sort=Case(
                When(available__isnull=True, then=Value(-1)),
                default=F("available"),
                output_field=IntegerField(),
            ),
        ).order_by(*section_prefix, "_stock_rank", "-_avail_sort", *tie)
    elif sort == "name":
        qs = qs.order_by(*section_prefix, "name_sort_key", *tie)
    else:
        qs = qs.order_by(*section_prefix, *tie)

    return qs, section_counts


def first_of_each_section(offers: Any, count: int) -> Any:
    """Only the first offers of every section, in the order the list already has."""
    order = [part for part in offers.query.order_by if part != "_section_rank"]
    return offers.annotate(
        _place=Window(RowNumber(), partition_by=[F("section_key")], order_by=order)
    ).filter(_place__lte=count)


def stock_by_section(offers: Any) -> dict[str, dict[str, Any]]:
    """How many offers of each section can be bought now, and the lowest price among them. A price
    of zero is a supplier's trial entry."""
    can_be_bought = Q(stock_status__in=["in_stock", "manual"])
    return {
        row.pop("section_key"): row
        for row in offers.order_by()
        .values("section_key")
        .annotate(
            in_stock=Count("id", filter=Q(stock_status="in_stock")),
            available=Count("id", filter=can_be_bought),
            lowest_usd=Min(
                "usd_equivalent_price", filter=can_be_bought & Q(usd_equivalent_price__gt=0)
            ),
        )
    }


def query_supplier_changes(
    *,
    supplier_keys: list[str] | None = None,
    kind: str = "all",
    section: str = "all",
    days: int | None = None,
    q: str = "",
    product_id: str = "",
) -> Any:
    """Build a filtered `SupplierItemChange` queryset ordered newest first."""
    qs = SupplierItemChange.objects.select_related("supplier").defer(
        *_DEFERRED_SUPPLIER_COLS_FOR_ITEMS
    )
    if supplier_keys is not None:
        clean_keys = [sanitize_query_text(k, max_len=32) for k in supplier_keys]
        qs = qs.filter(supplier__key__in=[k for k in clean_keys if k])
    if kind != "all" and kind in SupplierItemChange.Kind.values:
        qs = qs.filter(kind=kind)
    _norm_sec, matching_sections = resolve_section_filter(section)
    if matching_sections:
        if len(matching_sections) == 1:
            qs = qs.filter(section_key=matching_sections[0])
        else:
            qs = qs.filter(section_key__in=matching_sections)
    if days is not None and days > 0:
        qs = qs.filter(detected_at__gte=timezone.now() - timedelta(days=days))
    clean_pid = sanitize_query_text(product_id, max_len=128)
    if clean_pid:
        qs = qs.filter(product_id=clean_pid)
    needle = clamp_search_query(q)
    if needle:
        qs = qs.filter(Q(item_name__icontains=needle) | Q(product_id__icontains=needle))
    return qs.order_by("-detected_at", "-id")


def enrich_item(item: dict[str, Any], *, rate_toman: int | None) -> dict[str, Any]:
    name = str(item.get("name", ""))
    description = str(item.get("description", ""))
    section_key = classify_item_section(name, str(item.get("upstream_category", "") or ""))
    warranty = resolve_warranty(
        name,
        description,
        structured_days=item.get("structured_warranty_days"),
    )
    brand_key, brand_mono, brand_tone = resolve_brand(name, section_key)
    price_amount = str(item.get("price_amount", "0"))
    currency = str(item.get("price_currency", "USD")).upper()
    usd_equiv = price_amount if currency in USD_EQUIVALENT_CURRENCIES else None
    est = estimate_toman(usd_equiv, rate_toman) if usd_equiv is not None else None
    stock_status = str(item.get("stock_status", "unknown"))
    product_type = str(item.get("product_type", ""))
    return {
        **item,
        "name_sort_key": fold_for_match(name),
        "section_key": section_key,
        "section_label": section_label_for(section_key),
        "warranty_bucket": warranty.bucket,
        "warranty_label": str(WARRANTY_LABELS[warranty.bucket]),
        "warranty_summary": warranty.summary,
        "warranty_min_days": warranty.min_days,
        "brand_key": brand_key,
        "brand_mono": brand_mono,
        "brand_tone": brand_tone,
        "brand_logo": resolve_brand_logo(name),
        "product_type_label": product_type_label(product_type),
        "stock_label": str(STOCK_LABELS.get(stock_status, STOCK_LABELS["unknown"])),
        "estimated_toman": est,
        "estimated_toman_display": format_estimate_toman(est),
        "price_usd_display": format_usd_display(usd_equiv) if usd_equiv is not None else "",
        "price_display": format_currency_amount(price_amount, currency),
    }


def fold_for_match(text: str) -> str:
    """Shared Unicode normalization and folding matched verbatim by supplier-catalog.js."""
    return (
        unicodedata.normalize("NFC", text)
        .lower()
        .replace("\u00df", "ss")
        .replace("\u1e9e", "ss")
        .replace("\u03c2", "\u03c3")
    )


def sort_enriched_items(items: list[dict[str, Any]], sort_key: str) -> list[dict[str, Any]]:
    """Deterministic sort with (source_index, product_id) tie-breaker."""

    def tie(item: dict[str, Any]) -> tuple[int, str]:
        return (int(item.get("source_index", 0)), str(item.get("product_id", "")))

    if sort_key == "sold":
        return sorted(items, key=lambda i: (-int(i.get("sold", 0)), tie(i)))
    if sort_key == "price_asc":
        return sorted(items, key=lambda i: (Decimal(str(i["price_amount"])), tie(i)))
    if sort_key == "price_desc":
        return sorted(items, key=lambda i: (-Decimal(str(i["price_amount"])), tie(i)))
    if sort_key == "stock":
        rank = {"in_stock": 0, "manual": 1, "unknown": 2, "out_of_stock": 3}
        return sorted(
            items,
            key=lambda i: (
                rank.get(str(i.get("stock_status")), 4),
                -(int(i["available"]) if isinstance(i.get("available"), int) else -1),
                tie(i),
            ),
        )
    if sort_key == "name":
        return sorted(items, key=lambda i: (fold_for_match(str(i.get("name", ""))), tie(i)))
    return sorted(items, key=tie)


def query_snapshot_items(
    snapshot: SupplierSnapshot | None,
    *,
    section: str = "",
    q: str = "",
    stock: str = "all",
    warranty: str = "all",
    product_type: str = "all",
    sort: str = "supplier",
    rate_override: int | None = None,
    use_rate_override: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Filter and sort cached snapshot items; returns (filtered_items, section_counts)."""
    if snapshot is None or not snapshot.items:
        return [], {}
    rate = (
        rate_override
        if use_rate_override
        else (int(snapshot.usdt_rate_toman) if snapshot.usdt_rate_toman is not None else None)
    )
    enriched = [enrich_item(raw, rate_toman=rate) for raw in snapshot.items]
    needle = fold_for_match(clamp_search_query(q))

    pre_section: list[dict[str, Any]] = []
    for item in enriched:
        if stock == "available" and item["stock_status"] not in ("in_stock", "manual"):
            continue
        if (
            stock in ("in_stock", "manual", "out_of_stock", "unknown")
            and item["stock_status"] != stock
        ):
            continue
        if warranty != "all" and warranty in WARRANTY_LABELS:
            bucket = item["warranty_bucket"]
            min_days = item.get("warranty_min_days")
            if bucket != warranty:
                if not (
                    bucket == "conditional"
                    and isinstance(min_days, int)
                    and (
                        (warranty == "days_28_plus" and min_days >= 28)
                        or (warranty == "days_8_27" and 8 <= min_days <= 27)
                        or (warranty == "short" and min_days < 8)
                    )
                ):
                    continue
        if product_type != "all" and item["product_type"] != product_type:
            continue
        if needle:
            haystack = fold_for_match(f"{item['name']} {item['product_id']} {item['description']}")
            if needle not in haystack:
                continue
        pre_section.append(item)

    section_counts: dict[str, int] = {}
    for item in pre_section:
        sec = item["section_key"]
        section_counts[sec] = section_counts.get(sec, 0) + 1

    _norm_sec, matching_sections = resolve_section_filter(section)
    if matching_sections:
        allowed = set(matching_sections)
        filtered = [item for item in pre_section if item["section_key"] in allowed]
    else:
        filtered = pre_section

    return sort_enriched_items(filtered, sort), section_counts
