"""Read-only supplier catalog snapshot service, validation, and derivation.

Keeps one last-known-good `SupplierSnapshot` row in PostgreSQL. Network calls
run inside a short-lived stdlib subprocess (`_supplier_fetch.py`) with zero
database access and a hard wall-clock deadline below the web worker's timeout.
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
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog.models import SupplierSnapshot, encode_private_avatar
from apps.core import formatting

logger = logging.getLogger(__name__)

SNAPSHOT_KEY = "primary"
COOLDOWN_SECONDS = 20
CLAIM_TTL_SECONDS = 60
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
FALLBACK_RETRY_AFTER_SECONDS = 60
MAX_RETRY_AFTER_SECONDS = 30 * 86_400
MAX_PRICE_USD = Decimal("1000000")
MAX_ITEM_COUNT_DROP_FLOOR = 20
MAX_SOLD_OR_STOCK = 100_000_000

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
_SUPPLIER_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

_PAGINATION_KEYS = ("nextCursor", "next_cursor", "nextPage", "next_page")
_HAS_MORE_KEYS = ("hasMore", "has_more")
_TOTAL_PAGES_KEYS = ("totalPages", "total_pages")
_TOTAL_COUNT_KEYS = ("total", "totalCount", "total_count")

ERROR_MESSAGES: dict[str, Any] = {
    "not_configured": _("آدرس یا کلید API تأمین‌کننده در تنظیمات سرور ثبت نشده است."),
    "auth_failed": _("کلید API تأمین‌کننده پذیرفته نشد. تنظیمات سرور را بررسی کنید."),
    "rate_limited": _("تأمین‌کننده فعلاً درخواست جدید را محدود کرده است."),
    "timeout": _("پاسخ تأمین‌کننده در زمان مجاز نرسید. کمی بعد دوباره امتحان کنید."),
    "redirect_refused": _("تغییر مسیر غیرمنتظره از سمت تأمین‌کننده رد شد."),
    "upstream_error": _("ارتباط با سرویس تأمین‌کننده برقرار نشد."),
    "incomplete_feed": _("فهرست دریافتی ناقص یا صفحه‌بندی‌شده بود و جایگزین نشد."),
    "empty_feed": _("فهرست دریافتی خالی بود، بنابراین نسخه‌ی قبلی نگه داشته شد."),
    "suspicious_drop": _(
        "تعداد محصول‌های دریافتی بیش از نصف کاهش یافته است. برای جایگزینی باید دوباره تأیید کنید."
    ),
    "stale_drop_confirmation": _(
        "تأیید کاهش زیاد باطل شده است. اگر هنوز لازم است، دوباره بروزرسانی کنید."
    ),
    "secret_echoed": _("پاسخ دریافتی کلید امنیتی را برگرداند و برای محافظت رد شد."),
    "invalid_payload": _("ساختار داده‌ی تأمین‌کننده معتبر نبود و نسخه‌ی قبلی نگه داشته شد."),
    "claim_expired": _("زمان بروزرسانی تمام شد و نتیجه ذخیره نشد. دوباره امتحان کنید."),
    "refresh_in_progress": _("بروزرسانی دیگری در حال اجرا است. چند ثانیه دیگر صفحه را ببینید."),
    "cooldown": _("به‌تازگی درخواست بروزرسانی فرستاده شده است. چند ثانیه صبر کنید."),
}

# Approximate topic sections derived from product names (in display order).
SECTIONS: tuple[tuple[str, Any, re.Pattern[str]], ...] = (
    (
        "chatgpt",
        _("ChatGPT و OpenAI"),
        re.compile(r"\b(chatgpt|openai|sora|codex|gpt\s*business)\b", re.I),
    ),
    (
        "claude",
        _("Claude و Anthropic"),
        re.compile(r"\b(claude|anthropic)\b", re.I),
    ),
    (
        "google_ai",
        _("Google AI، Gemini و Veo"),
        re.compile(
            r"\b(gemini|google\s*(?:ai|one|ultra|workspace|flow)|antigravity|veo\s*3?"
            r"|ultra\s*(?:random|slot|family)|flow\s*veo|notebooklm|google\s*drive)\b",
            re.I,
        ),
    ),
    (
        "grok",
        _("Grok و xAI"),
        re.compile(r"\b(grok|supergrok|xai)\b", re.I),
    ),
    (
        "ai_video_image",
        _("هوش مصنوعی ویدیو، تصویر و صدا"),
        re.compile(
            r"\b(kling(?:ai)?|pixverse|runway|heygen|suno|midjourney|eleven\s*labs?"
            r"|elevanlabs|elevenslabs|hailuo|minimax|higgsfield|luma|pika|udio|ideogram"
            r"|leonardo|freepik|magnific|muse|morphic|tryclico|pollo|vidu|seaart|krea"
            r"|recraft|flux|hedra|d-id|invideo|vidiq|opus\s*clip|descript|synthesia|artlist"
            r"|envato|shutterstock|vecteezy|lovart|open\s*art|dreamina|jimeng|seedance"
            r"|akool|viggle|topaz|gamma|napkin|lartai|elser|domo|flora\.ai|pippit|drama\s*plus)\b",
            re.I,
        ),
    ),
    (
        "ai_coding_writing",
        _("برنامه‌نویسی، آموزش و بهره‌وری"),
        re.compile(
            r"\b(cursor|copilot|github|windsurf|codeium|trae|augment|perplexity|poe"
            r"|character\.?ai|quillbot|grammarly|turnitin|scispace|consensus|elicit|jenni"
            r"|chatpdf|notion|linear|raycast|figma|canva|miro|beautiful\.?ai|tome|zapier"
            r"|n8n|replit|bolt|lovable|vercel|manus|genspark|kimi|deepseek|qwen|abacus"
            r"|monica|sider|merlin|harpa|blackbox|tabnine|jetbrain(?:s)?|kiro|wispr|ilovepdf"
            r"|kahoot|quizlet|brainfm|duolingo|elsa|cambly|busuu|babbel|coursera|udemy"
            r"|datacamp|codecademy|skillshare|masterclass|scribd|everand|blinkist|headway)\b",
            re.I,
        ),
    ),
    (
        "editing_media",
        _("تدوین، طراحی و سرگرمی"),
        re.compile(
            r"\b(capcut|adobe|photoshop|premiere|creative\s*cloud|meitu|xingtu|wink"
            r"|lightroom|picsart|remini|photoroom|remove\.?bg|alight\s*motion|locket"
            r"|youtube|netflix|spotify|apple\s*music|tidal|disney|crunchyroll|hbo"
            r"|prime\s*video|paramount|iqiyi|wetv|youku|bilibili|twitch|soundcloud|deezer"
            r"|plex|audible|kindle|chess\.com|calm|headspace|strava)\b",
            re.I,
        ),
    ),
    (
        "social_messaging",
        _("تلگرام، شبکه‌های اجتماعی و اداری"),
        re.compile(
            r"\b(telegram|tiktok|linkedin|x\s*premium|account\s*x\b|twitter|instagram"
            r"|facebook|discord|nitro|whatsapp|zoom|google\s*meet|microsoft|office|365"
            r"|windows|onedrive|icloud|dropbox|mega\.nz|terabox|pcloud|tradingview|investing"
            r"|bloomberg|wsj|economist|nytimes|medium|substack|similarweb|semrush|ahrefs"
            r"|helium\s*10|shopify)\b",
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
SECTION_LABELS: dict[str, Any] = {
    **{key: label for key, label, _ in SECTIONS},
    "other": _("سایر محصولات"),
}
SECTION_ORDER: dict[str, int] = {key: idx for idx, key in enumerate(SECTION_LABELS)}

WARRANTY_BUCKETS: tuple[tuple[str, Any], ...] = (
    ("days_28_plus", _("۲۸ روز و بیشتر")),
    ("full_term", _("تمام دوره (طبق مدت پلن)")),
    ("days_8_27", _("۸ تا ۲۷ روز")),
    ("short", _("کوتاه‌مدت (تا ۷ روز)")),
    ("conditional", _("مشروط (توضیحات را ببینید)")),
    ("none", _("بدون گارانتی")),
    ("unknown", _("نامشخص (توضیحات را ببینید)")),
)
WARRANTY_LABELS: dict[str, Any] = dict(WARRANTY_BUCKETS)

PRODUCT_TYPE_LABELS: dict[str, Any] = {
    "account": _("اکانت آماده"),
    "slot": _("اسلات / دعوت به تیم"),
    "upgrade_account": _("ارتقای اکانت"),
}

STOCK_LABELS: dict[str, Any] = {
    "in_stock": _("موجود"),
    "manual": _("سفارشی / دستی"),
    "out_of_stock": _("ناموجود"),
    "unknown": _("نامشخص"),
}

_BRAND_BADGES: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(r"\b(chatgpt|openai|sora|codex|gpt\s*business)\b", re.I),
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
            r"\b(kling|pixverse|runway|heygen|higgsfield|minimax|open\s*art|krea|suno)\b", re.I
        ),
        "media-ai",
        "AI",
        "plum",
    ),
    (re.compile(r"\b(eleven\s*labs?|elevanlabs|elevenslabs)\b", re.I), "eleven", "EL", "plum"),
    (re.compile(r"\b(cursor|github|copilot|jetbrain|kiro)\b", re.I), "dev", "DV", "indigo"),
    (
        re.compile(r"\b(canva|figma|adobe|photoshop|capcut|meitu|xingtu)\b", re.I),
        "design",
        "DS",
        "teal",
    ),
    (re.compile(r"\b(youtube|netflix|spotify)\b", re.I), "stream", "MD", "rose"),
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
_WHOLE_OFFER_DENIAL_RE = re.compile(
    r"\b(?:no\s+warranty|without\s+warranty|not\s+warrant(?:ied|ed)|not\s+covered)\s+"
    r"(?:for|on|of)\s+(?:(?:this|the|these|all|any|purchased|entire|whole)\s+)*"
    r"(?:products?|items?|plans?|packages?|orders?|purchases?|subscriptions?|"
    r"services?|accounts?|slots?|offers?|all|any|everything|anything|it|this|that)\b",
    re.I,
)
_MISUSE_CAVEAT_RE = re.compile(
    r"\b(?:violat\w*|abuse\w*|misuse\w*|immediate\s+kick|kick\w*\s+from|delet\w*"
    r"|prohibit\w*|forbidden|forgot\w*|forget\w*|voluntar\w*"
    r"|frequent\s+(?:access|login)|multiple\s+devices?|too\s+many\s+devices?"
    r"|changing\s+(?:the\s+)?(?:password|email|2fa|region)|changes\s+account\s+information"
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
_SENTENCE_SPLIT_RE = re.compile(r"[;|]+|\.+\s+")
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
class UpstreamResponse:
    status: int = 0
    body: bytes = b""
    retry_after: str = ""
    error_code: str = ""


@dataclass(frozen=True)
class WarrantyInfo:
    bucket: str
    summary: str
    min_days: int | None = None


class SupplierFeedError(Exception):
    def __init__(self, code: str, *, wait_seconds: int | None = None) -> None:
        self.code = code
        self.wait_seconds = wait_seconds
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
    query_params: dict[str, str | int] | None = None,
    timeout: float | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> UpstreamResponse:
    """Fetch a supplier endpoint via a short-lived stdlib subprocess.

    Enforces an authoritative wall-clock deadline across DNS, TLS, slow headers,
    and slow body reads, and passes credentials strictly over stdin.
    """
    effective_timeout = float(
        timeout if timeout is not None else getattr(settings, "SUPPLIER_API_TIMEOUT", 12.0)
    )
    payload_dict: dict[str, Any] = {
        "url": url,
        "header_name": header_name,
        "api_key": api_key,
        "auth_prefix": auth_prefix,
        "max_bytes": max_bytes,
        "timeout": effective_timeout,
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
        return UpstreamResponse(error_code="timeout")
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
        return UpstreamResponse(status=status, retry_after=retry_after, error_code=error_code)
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


def _canonical_decimal_str(raw: Any, *, max_value: Decimal, max_places: int = 4) -> str:
    if isinstance(raw, bool) or raw is None:
        raise SupplierFeedError("invalid_payload")
    if isinstance(raw, Decimal):
        val = raw
    elif isinstance(raw, int):
        val = Decimal(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > 64:
            raise SupplierFeedError("invalid_payload")
        try:
            val = Decimal(text)
        except InvalidOperation:
            raise SupplierFeedError("invalid_payload") from None
    else:
        raise SupplierFeedError("invalid_payload")
    if not val.is_finite() or val < 0 or val > max_value:
        raise SupplierFeedError("invalid_payload")
    sign, digits, exponent = val.as_tuple()
    if sign or not isinstance(exponent, int):
        raise SupplierFeedError("invalid_payload")
    if not digits or all(d == 0 for d in digits):
        return "0"
    trimmed = list(digits)
    while trimmed and trimmed[-1] == 0:
        trimmed.pop()
        exponent += 1
    while len(trimmed) > 1 and trimmed[0] == 0:
        trimmed.pop(0)
    if -exponent > max_places:
        raise SupplierFeedError("invalid_payload")
    rendered = format(Decimal((0, tuple(trimmed), exponent)), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def _opt_nonneg_int(raw: Any, *, max_value: int = MAX_SOLD_OR_STOCK) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise SupplierFeedError("invalid_payload")
    if raw < 0 or raw > max_value:
        raise SupplierFeedError("invalid_payload")
    return raw


def _validate_safe_text(value: str) -> str:
    """Reject NUL bytes and lone surrogates that PostgreSQL JSONB or UTF-8 encoders reject."""
    if "\x00" in value:
        raise SupplierFeedError("invalid_payload")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise SupplierFeedError("invalid_payload") from None
    return value


def _parse_json_int(raw: str) -> int:
    if len(raw) > 64:
        raise SupplierFeedError("invalid_payload")
    return int(raw)


def _parse_json_float(raw: str) -> Decimal:
    if len(raw) > 64:
        raise SupplierFeedError("invalid_payload")
    return Decimal(raw)


def _reject_json_constant(_raw: str) -> Any:
    raise SupplierFeedError("invalid_payload")


def _whitelist_promotions(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 50:
        raise SupplierFeedError("invalid_payload")
    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise SupplierFeedError("invalid_payload")
        promo_type = entry.get("type")
        if not isinstance(promo_type, str) or not promo_type.strip() or len(promo_type) > 64:
            raise SupplierFeedError("invalid_payload")
        item: dict[str, Any] = {"type": _validate_safe_text(promo_type.strip())}
        if "minQty" in entry and entry["minQty"] is not None:
            item["min_qty"] = _opt_nonneg_int(entry["minQty"])
        if "percent" in entry and entry["percent"] is not None:
            item["percent"] = _canonical_decimal_str(entry["percent"], max_value=Decimal("100"))
        if "bonusQty" in entry and entry["bonusQty"] is not None:
            item["bonus_qty"] = _opt_nonneg_int(entry["bonusQty"])
        if "unitUsdPrice" in entry and entry["unitUsdPrice"] is not None:
            item["unit_usd_price"] = _canonical_decimal_str(
                entry["unitUsdPrice"], max_value=MAX_PRICE_USD
            )
        out.append(item)
    return out


def _whitelist_requirements(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SupplierFeedError("invalid_payload")
    out: dict[str, Any] = {}
    for src, dst in (
        ("customerEmail", "customer_email"),
        ("customerAccounts", "customer_accounts"),
        ("slotMonths", "slot_months"),
    ):
        if src in raw:
            if not isinstance(raw[src], bool):
                raise SupplierFeedError("invalid_payload")
            if raw[src]:
                out[dst] = True
    if "quantityFixed" in raw and raw["quantityFixed"] is not None:
        qty = _opt_nonneg_int(raw["quantityFixed"], max_value=10_000)
        if qty is None or qty < 1:
            raise SupplierFeedError("invalid_payload")
        out["quantity_fixed"] = qty
    if "allowedMonths" in raw and raw["allowedMonths"] is not None:
        months = raw["allowedMonths"]
        if not isinstance(months, list) or len(months) > 36:
            raise SupplierFeedError("invalid_payload")
        cleaned: list[int] = []
        for month in months:
            if isinstance(month, bool) or not isinstance(month, int) or not (1 <= month <= 120):
                raise SupplierFeedError("invalid_payload")
            cleaned.append(month)
        out["allowed_months"] = cleaned
    return out


def _contains_secret(node: Any, secret: str) -> bool:
    """Iteratively check decoded fields before JSON serialization so escaped keys cannot hide."""
    if not secret:
        return False
    stack: list[tuple[Any, int]] = [(node, 0)]
    visited = 0
    while stack:
        current, depth = stack.pop()
        visited += 1
        if depth > 64 or visited > 250_000:
            raise SupplierFeedError("invalid_payload")
        if isinstance(current, str):
            if secret in current:
                return True
        elif isinstance(current, dict):
            for key, val in current.items():
                if isinstance(key, str) and secret in key:
                    return True
                stack.append((val, depth + 1))
        elif isinstance(current, list):
            for item in current:
                stack.append((item, depth + 1))
    return False


def validate_products_payload(
    raw_body: bytes, *, api_key: str = ""
) -> tuple[list[dict[str, Any]], str, str]:
    """Validate and whitelist the complete supplier response into JSON-safe primitives."""
    try:
        envelope = json.loads(
            raw_body.decode("utf-8"),
            parse_int=_parse_json_int,
            parse_float=_parse_json_float,
            parse_constant=_reject_json_constant,
        )
    except UnicodeDecodeError, json.JSONDecodeError, InvalidOperation, ValueError, RecursionError:
        raise SupplierFeedError("invalid_payload") from None

    if not isinstance(envelope, dict) or envelope.get("success") is not True:
        raise SupplierFeedError("invalid_payload")

    currency = envelope.get("walletCurrency")
    if currency != "USD":
        raise SupplierFeedError("invalid_payload")

    source_lang = envelope.get("lang", "")
    if not isinstance(source_lang, str) or len(source_lang) > 16:
        raise SupplierFeedError("invalid_payload")
    source_lang = _validate_safe_text(source_lang)

    products = envelope.get("products")
    if not isinstance(products, list):
        raise SupplierFeedError("invalid_payload")

    # Reject any sign of truncated/paginated output.
    for key in _PAGINATION_KEYS:
        if envelope.get(key):
            raise SupplierFeedError("incomplete_feed")
    for key in _HAS_MORE_KEYS:
        if envelope.get(key) is True:
            raise SupplierFeedError("incomplete_feed")
    for key in _TOTAL_PAGES_KEYS:
        val = envelope.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 1:
            raise SupplierFeedError("incomplete_feed")
    for key in _TOTAL_COUNT_KEYS:
        val = envelope.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > len(products):
            raise SupplierFeedError("incomplete_feed")

    if len(products) == 0:
        raise SupplierFeedError("empty_feed")

    if api_key and _contains_secret(envelope, api_key):
        raise SupplierFeedError("secret_echoed")

    seen_ids: set[str] = set()
    cleaned_items: list[dict[str, Any]] = []
    for source_index, raw_item in enumerate(products):
        if not isinstance(raw_item, dict):
            raise SupplierFeedError("invalid_payload")
        raw_id = raw_item.get("productId")
        if not isinstance(raw_id, str) or not raw_id.strip() or len(raw_id.strip()) > 128:
            raise SupplierFeedError("invalid_payload")
        product_id = _validate_safe_text(raw_id.strip())
        if product_id in seen_ids:
            raise SupplierFeedError("invalid_payload")
        seen_ids.add(product_id)

        raw_name = raw_item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name.strip()) > 500:
            raise SupplierFeedError("invalid_payload")
        name = _validate_safe_text(raw_name.strip())

        raw_desc = raw_item.get("description", "")
        if raw_desc is None:
            description = ""
        elif isinstance(raw_desc, str) and len(raw_desc) <= 20_000:
            description = _validate_safe_text(raw_desc)
        else:
            raise SupplierFeedError("invalid_payload")

        raw_type = raw_item.get("productType")
        if not isinstance(raw_type, str) or not raw_type.strip() or len(raw_type.strip()) > 64:
            raise SupplierFeedError("invalid_payload")
        product_type = _validate_safe_text(raw_type.strip())

        price = raw_item.get("price")
        if not isinstance(price, dict) or price.get("currency") != currency:
            raise SupplierFeedError("invalid_payload")
        price_amount = _canonical_decimal_str(price.get("amount"), max_value=MAX_PRICE_USD)

        availability = raw_item.get("availability")
        if not isinstance(availability, dict):
            raise SupplierFeedError("invalid_payload")
        if "available" not in availability:
            stock_status = "unknown"
            available: int | None = None
        else:
            raw_avail = availability["available"]
            if raw_avail is None:
                stock_status = "manual"
                available = None
            elif isinstance(raw_avail, bool) or not isinstance(raw_avail, int):
                raise SupplierFeedError("invalid_payload")
            elif raw_avail < 0 or raw_avail > MAX_SOLD_OR_STOCK:
                raise SupplierFeedError("invalid_payload")
            elif raw_avail == 0:
                stock_status = "out_of_stock"
                available = 0
            else:
                stock_status = "in_stock"
                available = raw_avail

        sold = _opt_nonneg_int(availability.get("sold", 0))
        if sold is None:
            sold = 0

        promotions = _whitelist_promotions(raw_item.get("promotions"))
        requirements = _whitelist_requirements(raw_item.get("purchaseRequirements"))

        cleaned_items.append(
            {
                "product_id": product_id,
                "source_index": source_index,
                "name": name,
                "description": description,
                "product_type": product_type,
                "price_amount": price_amount,
                "price_currency": currency,
                "stock_status": stock_status,
                "available": available,
                "sold": sold,
                "promotions": promotions,
                "purchase_requirements": requirements,
            }
        )

    # Verify the normalized payload is strictly JSON-serializable before touching PostgreSQL.
    if api_key and _contains_secret(cleaned_items, api_key):
        raise SupplierFeedError("secret_echoed")
    try:
        serialized = json.dumps(cleaned_items, allow_nan=False)
    except TypeError, ValueError:
        raise SupplierFeedError("invalid_payload") from None
    if api_key and api_key in serialized:
        raise SupplierFeedError("secret_echoed")

    return cleaned_items, currency, source_lang.strip()


def _clear_claim(row: SupplierSnapshot) -> None:
    row.refresh_token = _EMPTY_CLAIM
    row.refresh_expires_at = None


def _get_or_create_locked_snapshot(key: str = SNAPSHOT_KEY) -> SupplierSnapshot:
    """Lock the named supplier snapshot row inside an active atomic block."""
    row = SupplierSnapshot.objects.select_for_update().filter(key=key).first()
    if row is not None:
        return row
    try:
        with transaction.atomic():
            SupplierSnapshot.objects.create(key=key)
    except IntegrityError:
        pass
    return SupplierSnapshot.objects.select_for_update().get(key=key)


def list_suppliers() -> list[SupplierSnapshot]:
    """Return all configured supplier profiles in operator display order."""
    return list(SupplierSnapshot.objects.defer("avatar_data").order_by("sort_order", "id"))


def get_snapshot(key: str = SNAPSHOT_KEY) -> SupplierSnapshot | None:
    return SupplierSnapshot.objects.defer("avatar_data").filter(key=key).first()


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


def is_api_configured_for(key: str) -> bool:
    """Only the primary `.env`-bound supplier slot may execute live HTTP fetches."""
    if key != SNAPSHOT_KEY:
        return False
    return bool(
        str(getattr(settings, "SUPPLIER_PRODUCTS_URL", "") or "").strip()
        and str(getattr(settings, "SUPPLIER_API_KEY", "") or "").strip()
    )


def _clean_profile_text(raw: str, *, max_len: int, field_label: Any, required: bool = False) -> str:
    text = (raw or "").strip()
    if "\x00" in text:
        raise ValidationError(_("متن %(field)s کاراکتر غیرمجاز دارد.") % {"field": field_label})
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValidationError(
            _("متن %(field)s کاراکتر غیرمجاز دارد.") % {"field": field_label}
        ) from None
    if required and not text:
        raise ValidationError(_("فیلد %(field)s را وارد کنید.") % {"field": field_label})
    if len(text) > max_len:
        raise ValidationError(_("متن %(field)s بیش از حد مجاز است.") % {"field": field_label})
    return text


def _next_supplier_key(preferred_name: str) -> str:
    """Generate a unique safe ASCII slug key without ever claiming the reserved primary slot."""
    raw_slug = re.sub(r"[^a-z0-9]+", "-", preferred_name.lower()).strip("-")[:24]
    base = (
        raw_slug
        if raw_slug and raw_slug != SNAPSHOT_KEY and _SUPPLIER_KEY_RE.fullmatch(raw_slug)
        else "supplier"
    )
    if base != SNAPSHOT_KEY and not SupplierSnapshot.objects.filter(key=base).exists():
        return base
    for idx in range(2, 1000):
        candidate = f"{base[:26]}-{idx}"
        if (
            candidate != SNAPSHOT_KEY
            and not SupplierSnapshot.objects.filter(key=candidate).exists()
        ):
            return candidate
    return f"s-{uuid.uuid4().hex[:12]}"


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
    """Create a validated supplier profile row without touching `.env` credentials."""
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

    cleaned_key = key.strip().lower()
    if cleaned_key:
        if cleaned_key == SNAPSHOT_KEY or not _SUPPLIER_KEY_RE.fullmatch(cleaned_key):
            raise ValidationError(_("کلید تأمین‌کننده باید فقط شامل حروف انگلیسی و عدد باشد."))
    else:
        cleaned_key = _next_supplier_key(clean_name or clean_handle)

    avatar_data = b""
    avatar_mime = ""
    avatar_sha256 = ""
    if avatar:
        avatar_data, avatar_mime, avatar_sha256 = encode_private_avatar(avatar)

    existing_count = SupplierSnapshot.objects.count()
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
        sort_order=(existing_count + 1) * 10,
    )
    row.full_clean()
    row.save()
    return row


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
                "usdt_rate_toman",
                "items",
                "item_count",
                "currency",
                "source_lang",
                "fetched_at",
                "last_attempted_at",
                "last_error_code",
                "last_error_at",
                "retry_after_until",
                "refresh_token",
                "refresh_expires_at",
            ]
        )
        row.save(update_fields=updated_fields)
        return row


def save_usdt_rate(rate_toman: int | None, *, key: str = SNAPSHOT_KEY) -> SupplierSnapshot:
    """Persist only `usdt_rate_toman` under row lock so concurrent refreshes stay intact."""
    with transaction.atomic():
        row = _get_or_create_locked_snapshot(key)
        row.usdt_rate_toman = Decimal(rate_toman) if rate_toman is not None else None
        row.save(update_fields=["usdt_rate_toman"])
        return row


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


def refresh_snapshot(
    *,
    allow_drop: bool = False,
    confirm_drop_token: str | None = None,
    key: str = SNAPSHOT_KEY,
) -> SupplierSnapshot:
    """Claim one refresh, fetch and validate outside the DB lock, then publish safely."""
    if key != SNAPSHOT_KEY:
        raise SupplierNotConfiguredError()
    url = str(getattr(settings, "SUPPLIER_PRODUCTS_URL", "") or "").strip()
    api_key = str(getattr(settings, "SUPPLIER_API_KEY", "") or "").strip()
    header_name = str(getattr(settings, "SUPPLIER_API_KEY_HEADER", "X-Api-Key") or "").strip()
    if not url or not api_key:
        raise SupplierNotConfiguredError()

    token = uuid.uuid4().hex
    with transaction.atomic():
        row = _get_or_create_locked_snapshot(key)
        now = timezone.now()
        if confirm_drop_token is not None:
            active_drop_token = drop_warning_token(row)
            if not _tokens_match(active_drop_token, confirm_drop_token):
                raise SupplierFeedError("stale_drop_confirmation")
        if row.retry_after_until and row.retry_after_until > now:
            wait = max(1, int((row.retry_after_until - now).total_seconds()))
            raise SupplierRateLimitError(wait)
        if row.refresh_token and row.refresh_expires_at and row.refresh_expires_at > now:
            raise SupplierRefreshInProgressError()
        if row.last_attempted_at is not None:
            elapsed = (now - row.last_attempted_at).total_seconds()
            if elapsed < COOLDOWN_SECONDS:
                raise SupplierCooldownError(max(1, int(COOLDOWN_SECONDS - elapsed + 0.999)))
        row.refresh_token = token
        row.refresh_expires_at = now + timedelta(seconds=CLAIM_TTL_SECONDS)
        row.last_attempted_at = now
        row.save(update_fields=["refresh_token", "refresh_expires_at", "last_attempted_at"])

    # Phase 2: perform HTTP and validation with no DB lock held.
    response = fetch_upstream_products(url=url, header_name=header_name, api_key=api_key)
    err_code = response.error_code
    retry_wait: int | None = None
    validated: tuple[list[dict[str, Any]], str, str] | None = None

    if err_code:
        if err_code == "rate_limited":
            retry_wait = parse_retry_after(response.retry_after)
        logger.warning("Supplier refresh failed with code=%s status=%s", err_code, response.status)
    else:
        try:
            validated = validate_products_payload(response.body, api_key=api_key)
        except SupplierFeedError as exc:
            err_code = exc.code
            logger.warning("Supplier payload rejected with code=%s", err_code)

    # Phase 3: verify ownership AND unexpired claim before writing.
    # Raise outside transaction.atomic() so recorded error codes, retry_after_until,
    # and cleared refresh tokens actually commit rather than rolling back.
    pending_error: SupplierFeedError | None = None
    published: SupplierSnapshot | None = None
    with transaction.atomic():
        row = _get_or_create_locked_snapshot(key)
        finished = timezone.now()
        if (
            row.refresh_token != token
            or row.refresh_expires_at is None
            or row.refresh_expires_at <= finished
        ):
            pending_error = SupplierFeedError("claim_expired")
        elif err_code:
            row.last_error_code = err_code
            row.last_error_at = finished
            if retry_wait is not None:
                row.retry_after_until = finished + timedelta(seconds=retry_wait)
            _clear_claim(row)
            row.save(
                update_fields=[
                    "last_error_code",
                    "last_error_at",
                    "retry_after_until",
                    "refresh_token",
                    "refresh_expires_at",
                ]
            )
            if err_code == "rate_limited" and retry_wait is not None:
                pending_error = SupplierRateLimitError(retry_wait)
            else:
                pending_error = SupplierFeedError(err_code)
        elif validated is None:
            pending_error = SupplierFeedError("invalid_payload")
        else:
            items, currency, source_lang = validated
            drop_authorized = allow_drop or (
                confirm_drop_token is not None
                and _tokens_match(drop_warning_token(row), confirm_drop_token)
            )
            if (
                not drop_authorized
                and row.item_count >= MAX_ITEM_COUNT_DROP_FLOOR
                and 2 * len(items) < row.item_count
            ):
                row.last_error_code = "suspicious_drop"
                row.last_error_at = finished
                _clear_claim(row)
                row.save(
                    update_fields=[
                        "last_error_code",
                        "last_error_at",
                        "refresh_token",
                        "refresh_expires_at",
                    ]
                )
                pending_error = SupplierFeedError("suspicious_drop")
            else:
                row.items = items
                row.item_count = len(items)
                row.currency = currency
                row.source_lang = source_lang
                row.fetched_at = finished
                row.last_error_code = ""
                row.last_error_at = None
                row.retry_after_until = None
                _clear_claim(row)
                row.save(
                    update_fields=[
                        "items",
                        "item_count",
                        "currency",
                        "source_lang",
                        "fetched_at",
                        "last_error_code",
                        "last_error_at",
                        "retry_after_until",
                        "refresh_token",
                        "refresh_expires_at",
                    ]
                )
                published = row

    if pending_error is not None:
        raise pending_error
    if published is None:
        raise SupplierFeedError("upstream_error")
    return published


def classify_section(name: str) -> str:
    for key, _label, pattern in SECTIONS:
        if pattern.search(name):
            return key
    return "other"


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


def _inspect_denials(text: str, product_tokens: set[str]) -> tuple[str, str]:
    """Classify denial clauses symmetrically into (outright_or_ambiguous, scoped_caveat)."""
    outright = ""
    scoped = ""
    for clause in _iter_warranty_clauses(text):
        has_no = bool(_NO_WARRANTY_RE.search(clause))
        has_excl = bool(_EXCLUSION_RE.search(clause))
        if not has_no and not has_excl:
            continue
        if _MISUSE_CAVEAT_RE.search(clause):
            if not scoped:
                scoped = clause[:90]
            continue
        if _WHOLE_OFFER_DENIAL_RE.search(clause):
            if not outright:
                outright = clause[:90]
            continue
        for_match = _DENIAL_FOR_TARGET_RE.search(clause)
        if for_match:
            if _is_scoped_target(for_match.group(1), product_tokens):
                if not scoped:
                    scoped = for_match.group(0).strip()[:90]
                continue
            if not outright:
                outright = clause[:90]
            continue
        subj_match = _SUBJECT_NOT_COVERED_RE.search(clause)
        if subj_match:
            if _is_scoped_target(subj_match.group(1), product_tokens):
                if not scoped:
                    scoped = clause[:90]
                continue
            if not outright:
                outright = clause[:90]
            continue
        if not outright:
            outright = clause[:90]
    return outright, scoped


def extract_warranty(name: str, description: str) -> WarrantyInfo:
    """Inspect both name and description symmetrically and surface supplier wording honestly."""
    product_tokens = _offered_product_tokens(name)
    name_outright, name_scoped = _inspect_denials(name, product_tokens)
    desc_outright, desc_scoped = _inspect_denials(description, product_tokens)
    outright_excerpt = name_outright or desc_outright
    scoped_excerpt = name_scoped or desc_scoped

    name_full = _FULL_WARRANTY_RE.search(name)
    desc_full = _FULL_WARRANTY_RE.search(description)
    name_durs = _extract_duration_days(name)
    desc_durs = _extract_duration_days(description)
    all_durs = [*name_durs, *desc_durs]

    distinct_hours = {hours for hours, _days, _label in all_durs}
    duration_conflict = len(distinct_hours) > 1
    has_positive_claim = bool(all_durs or name_full or desc_full)
    min_days = (
        min(days for _hours, days, _label in all_durs)
        if (all_durs and not outright_excerpt)
        else None
    )

    # Build concise verbatim snippets covering stated durations, conflicts, and caveats.
    snippets: list[str] = []

    def _add_snippet(text: str) -> None:
        cleaned = text.strip()
        if cleaned and cleaned.lower() not in {s.lower() for s in snippets}:
            snippets.append(cleaned)

    if name_durs:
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
        if name_outright:
            no_match = _NO_WARRANTY_RE.search(name_outright)
            _add_snippet(no_match.group(0) if no_match else name_outright)

    if outright_excerpt and has_positive_claim:
        _add_snippet(outright_excerpt)
    if scoped_excerpt and (has_positive_claim or not outright_excerpt):
        _add_snippet(scoped_excerpt)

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
    if name_full or desc_full:
        return WarrantyInfo(bucket="full_term", summary=summary, min_days=None)
    return WarrantyInfo(bucket="unknown", summary=summary, min_days=None)


def parse_toman_rate(raw: str) -> int | None:
    """Parse a positive bounded whole-toman USDT rate from Persian, Arabic, or Latin digits."""
    cleaned = raw.strip().translate(_ALL_DIGITS_TO_LATIN)
    if not cleaned:
        return None
    if len(cleaned) > 32 or not (
        _PLAIN_RATE_RE.fullmatch(cleaned) or _GROUPED_RATE_RE.fullmatch(cleaned)
    ):
        raise ValidationError(_("نرخ تتر را فقط با عدد صحیح وارد کنید، مانند ۹۵,۰۰۰ یا ۹۵۰۰۰."))
    digits = cleaned.replace(",", "").replace("٬", "")
    value = int(digits)
    if value < 1 or value > SupplierSnapshot.MAX_USDT_RATE_TOMAN:
        raise ValidationError(_("نرخ تتر باید بین ۱ تا ۱۰۰,۰۰۰,۰۰۰ تومان باشد."))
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


def enrich_item(item: dict[str, Any], *, rate_toman: int | None) -> dict[str, Any]:
    name = str(item.get("name", ""))
    description = str(item.get("description", ""))
    section_key = classify_section(name)
    warranty = extract_warranty(name, description)
    brand_key, brand_mono, brand_tone = resolve_brand(name, section_key)
    price_amount = str(item.get("price_amount", "0"))
    est = estimate_toman(price_amount, rate_toman)
    stock_status = str(item.get("stock_status", "unknown"))
    product_type = str(item.get("product_type", ""))
    return {
        **item,
        "section_key": section_key,
        "section_label": str(SECTION_LABELS.get(section_key, SECTION_LABELS["other"])),
        "warranty_bucket": warranty.bucket,
        "warranty_label": str(WARRANTY_LABELS[warranty.bucket]),
        "warranty_summary": warranty.summary,
        "warranty_min_days": warranty.min_days,
        "brand_key": brand_key,
        "brand_mono": brand_mono,
        "brand_tone": brand_tone,
        "product_type_label": str(PRODUCT_TYPE_LABELS.get(product_type, product_type)),
        "stock_label": str(STOCK_LABELS.get(stock_status, STOCK_LABELS["unknown"])),
        "estimated_toman": est,
        "estimated_toman_display": format_estimate_toman(est),
        "price_usd_display": format_usd_display(price_amount),
    }


def fold_for_match(text: str) -> str:
    """Shared Unicode normalization and folding matched verbatim by supplier-catalog.js."""
    return (
        unicodedata.normalize("NFC", text).lower().replace("\u00df", "ss").replace("\u1e9e", "ss")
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
    needle = fold_for_match(q.strip())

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

    if section and section != "all" and section in SECTION_LABELS:
        filtered = [item for item in pre_section if item["section_key"] == section]
    else:
        filtered = pre_section

    return sort_enriched_items(filtered, sort), section_counts
