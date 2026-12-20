"""Reclassify existing SupplierItem and SupplierItemChange rows into expanded sections."""

from __future__ import annotations

import re
from typing import Any

from django.db import migrations

_BATCH_SIZE = 500

# Pre-0058 classification rules used only when rolling back from 0058 to 0057.
_PRE_0058_SECTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("chatgpt", re.compile(r"\b(chatgpt|openai|sora|codex|gpt\s*business)\b", re.I)),
    ("claude", re.compile(r"\b(claude|anthropic)\b", re.I)),
    (
        "google_ai",
        re.compile(
            r"\b(gemini|google\s*(?:ai|one|ultra|workspace|flow)|antigravity|veo\s*3?"
            r"|ultra\s*(?:random|slot|family)|flow\s*veo|notebooklm|google\s*drive)\b",
            re.I,
        ),
    ),
    ("grok", re.compile(r"\b(grok|supergrok|xai)\b", re.I)),
    (
        "ai_video_image",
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
        re.compile(
            r"\b(gmail|googlemail|hotmail|outlook|apple\s*id|rent\s+(?:[\w/]+\s+)*otp"
            r"|receive\s+[\w/]+\s+otp)\b",
            re.I,
        ),
    ),
    (
        "vpn_security",
        re.compile(
            r"\b(vpn|nord(?:vpn)?|express(?:vpn)?|surfshark|purevpn|hma|pia|cyberghost"
            r"|proton|mullvad|windscribe|adguard|1password|bitwarden|dashlane|lastpass"
            r"|kaspersky|malwarebytes|eset|norton|mcafee|proxy|warp\+)\b",
            re.I,
        ),
    ),
)

_NEW_ONLY_SECTIONS = {
    "design_editing",
    "streaming_media",
    "ai_api_credits",
    "gaming_giftcards",
    "verification_student",
}


def _classify_pre_0058(name: str, upstream_category: str = "") -> str:
    for text in (name, upstream_category):
        if not text:
            continue
        for key, pattern in _PRE_0058_SECTIONS:
            if pattern.search(text):
                return key
    return "other"


def _flush(model: Any, buf: list[Any]) -> None:
    if buf:
        model.objects.bulk_update(buf, ["section_key"], batch_size=_BATCH_SIZE)
        buf.clear()


def _reclassify_forward(apps: Any, schema_editor: Any) -> None:
    from apps.catalog import supplier_feed

    SupplierItem = apps.get_model("catalog", "SupplierItem")
    SupplierItemChange = apps.get_model("catalog", "SupplierItemChange")

    upstream_by_item: dict[tuple[int, str], str] = {}
    pending_items: list[Any] = []
    for item in SupplierItem.objects.only(
        "id", "supplier_id", "product_id", "name", "upstream_category", "section_key"
    ).iterator(chunk_size=_BATCH_SIZE):
        if item.upstream_category:
            upstream_by_item[(item.supplier_id, item.product_id)] = item.upstream_category
        new_section = supplier_feed.classify_item_section(item.name, item.upstream_category)
        if new_section != item.section_key:
            item.section_key = new_section
            pending_items.append(item)
            if len(pending_items) >= _BATCH_SIZE:
                _flush(SupplierItem, pending_items)
    _flush(SupplierItem, pending_items)

    pending_changes: list[Any] = []
    for chg in SupplierItemChange.objects.only(
        "id", "supplier_id", "product_id", "item_name", "section_key"
    ).iterator(chunk_size=_BATCH_SIZE):
        up_cat = upstream_by_item.get((chg.supplier_id, chg.product_id), "")
        new_section = supplier_feed.classify_item_section(chg.item_name, up_cat)
        if new_section != chg.section_key:
            chg.section_key = new_section
            pending_changes.append(chg)
            if len(pending_changes) >= _BATCH_SIZE:
                _flush(SupplierItemChange, pending_changes)
    _flush(SupplierItemChange, pending_changes)


def _reclassify_reverse(apps: Any, schema_editor: Any) -> None:
    SupplierItem = apps.get_model("catalog", "SupplierItem")
    SupplierItemChange = apps.get_model("catalog", "SupplierItemChange")

    upstream_by_item: dict[tuple[int, str], str] = {}
    pending_items: list[Any] = []
    for item in (
        SupplierItem.objects.filter(section_key__in=_NEW_ONLY_SECTIONS)
        .only("id", "supplier_id", "product_id", "name", "upstream_category", "section_key")
        .iterator(chunk_size=_BATCH_SIZE)
    ):
        if item.upstream_category:
            upstream_by_item[(item.supplier_id, item.product_id)] = item.upstream_category
        if item.section_key in {"design_editing", "streaming_media"}:
            reverted = "editing_media"
        else:
            reverted = _classify_pre_0058(item.name, item.upstream_category)
        if reverted != item.section_key:
            item.section_key = reverted
            pending_items.append(item)
            if len(pending_items) >= _BATCH_SIZE:
                _flush(SupplierItem, pending_items)
    _flush(SupplierItem, pending_items)

    pending_changes: list[Any] = []
    for chg in (
        SupplierItemChange.objects.filter(section_key__in=_NEW_ONLY_SECTIONS)
        .only("id", "supplier_id", "product_id", "item_name", "section_key")
        .iterator(chunk_size=_BATCH_SIZE)
    ):
        if chg.section_key in {"design_editing", "streaming_media"}:
            reverted = "editing_media"
        else:
            up_cat = upstream_by_item.get((chg.supplier_id, chg.product_id), "")
            reverted = _classify_pre_0058(chg.item_name, up_cat)
        if reverted != chg.section_key:
            chg.section_key = reverted
            pending_changes.append(chg)
            if len(pending_changes) >= _BATCH_SIZE:
                _flush(SupplierItemChange, pending_changes)
    _flush(SupplierItemChange, pending_changes)


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0057_backfill_supplier_items_and_rate"),
    ]

    operations = [
        migrations.RunPython(_reclassify_forward, _reclassify_reverse),
    ]
