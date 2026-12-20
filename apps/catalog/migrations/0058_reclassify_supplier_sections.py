"""Reclassify existing SupplierItem and SupplierItemChange rows into expanded sections.

Both pre-0058 and 0058 classification rules are frozen inside this migration so
forward and reverse runs stay deterministic regardless of future runtime rule
changes. `SupplierItemChange` rows are rewritten only when `item_name` alone
maps cleanly into a 0058-only section so historical categories that differ from
the current `SupplierItem` are preserved across forward and reverse runs.
"""

from __future__ import annotations

import re
from typing import Any

from django.db import migrations

_BATCH_SIZE = 500

# Frozen pre-0058 classification rules (matching 0057).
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

# Frozen 0058 classification rules.
_POST_0058_SECTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "chatgpt",
        re.compile(
            r"\b(chatgpt|openai|sora|codex|gpt\s*(?:plus|pro|team|go|business|4o?|5))\b",
            re.I,
        ),
    ),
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
        "ai_api_credits",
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
        re.compile(
            r"\b(kling(?:ai)?|pixverse|runway|heygen|suno|midjourney|eleven\s*labs?"
            r"|elevanlabs|elevenslabs|hailuo|minimax|higgsfield|luma|pika|udio|ideogram"
            r"|leonardo|magnific|muse|morphic|tryclico|pollo|vidu|seaart|krea"
            r"|recraft|flux|hedra|d-id|invideo|vidiq|opus\s*clip|descript|synthesia"
            r"|lovart|open\s*art|dreamina|jimeng|seedance|akool|viggle|topaz|gamma"
            r"|napkin|lartai|elser|domo|flora\.ai|pippit|drama\s*plus|kling\s*ai)\b",
            re.I,
        ),
    ),
    (
        "ai_coding_writing",
        re.compile(
            r"\b(cursor|copilot|github|windsurf|codeium|trae|augment|perplexity|poe"
            r"|character\.?ai|quillbot|grammarly|turnitin|scispace|consensus|elicit|jenni"
            r"|chatpdf|notion|linear|raycast|miro|beautiful\.?ai|tome|zapier|v0\.?dev"
            r"|n8n|replit|bolt|lovable|vercel|manus|genspark|kimi|deepseek|qwen|abacus"
            r"|monica|sider|merlin|harpa|blackbox|tabnine|jetbrain(?:s)?|kiro|wispr|ilovepdf"
            r"|kahoot|quizlet|brainfm|duolingo|elsa|cambly|busuu|babbel|coursera|udemy"
            r"|datacamp|codecademy|skillshare|masterclass|scribd|everand|blinkist|headway"
            r"|coding|developer|programming|education|productivity)\b",
            re.I,
        ),
    ),
    (
        "design_editing",
        re.compile(
            r"\b(capcut|adobe|photoshop|premiere|after\s*effects|illustrator|creative\s*cloud"
            r"|canva|figma|meitu|xingtu|wink|lightroom|picsart|remini|photoroom|remove\.?bg"
            r"|alight\s*motion|locket|filmora|davinci|coreldraw|sketch|framer|spline"
            r"|envato|freepik|shutterstock|vecteezy|artlist|motion\s*array|epidemic\s*sound"
            r"|procreate|affinity|clip\s*studio|autodesk|autocad|3ds\s*max|cinema\s*4d"
            r"|solidworks|sketchup|design|video\s*edit(?:ing|or)?|photo\s*edit(?:ing|or)?)\b",
            re.I,
        ),
    ),
    (
        "streaming_media",
        re.compile(
            r"\b(youtube|netflix|spotify|apple\s*(?:music|tv|one|arcade)|tidal|qobuz|disney"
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
        re.compile(
            r"\b(telegram|tiktok|linkedin|x\s*premium|account\s*x\b|twitter|instagram"
            r"|facebook|discord|nitro|whatsapp|zoom|google\s*meet|microsoft|office|365"
            r"|windows|onedrive|icloud|dropbox|mega\.nz|terabox|pcloud|tradingview|investing"
            r"|bloomberg|wsj|economist|nytimes|medium|substack|similarweb|semrush|ahrefs"
            r"|helium\s*10|shopify|social\s*media)\b",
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

_POST_0058_PRECEDENCE: tuple[str, ...] = ("ai_api_credits",)
_POST_0058_BY_KEY: dict[str, re.Pattern[str]] = dict(_POST_0058_SECTIONS)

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


def _classify_post_0058_single(text: str) -> str:
    for key in _POST_0058_PRECEDENCE:
        if _POST_0058_BY_KEY[key].search(text):
            return key
    for key, pattern in _POST_0058_SECTIONS:
        if key in _POST_0058_PRECEDENCE:
            continue
        if pattern.search(text):
            return key
    return "other"


def _classify_post_0058(name: str, upstream_category: str = "") -> str:
    section_key = _classify_post_0058_single(str(name or ""))
    if section_key == "other" and upstream_category:
        section_key = _classify_post_0058_single(str(upstream_category))
    return section_key


def _flush(model: Any, buf: list[Any]) -> None:
    if buf:
        model.objects.bulk_update(buf, ["section_key"], batch_size=_BATCH_SIZE)
        buf.clear()


def _reclassify_forward(apps: Any, schema_editor: Any) -> None:
    SupplierItem = apps.get_model("catalog", "SupplierItem")
    SupplierItemChange = apps.get_model("catalog", "SupplierItemChange")

    pending_items: list[Any] = []
    for item in SupplierItem.objects.only(
        "id", "name", "upstream_category", "section_key"
    ).iterator(chunk_size=_BATCH_SIZE):
        pre = _classify_pre_0058(item.name, item.upstream_category)
        post = _classify_post_0058(item.name, item.upstream_category)
        if pre != post and item.section_key == pre:
            item.section_key = post
            pending_items.append(item)
            if len(pending_items) >= _BATCH_SIZE:
                _flush(SupplierItem, pending_items)
    _flush(SupplierItem, pending_items)

    pending_changes: list[Any] = []
    for chg in SupplierItemChange.objects.only("id", "item_name", "section_key").iterator(
        chunk_size=_BATCH_SIZE
    ):
        pre = _classify_pre_0058(chg.item_name)
        post = _classify_post_0058(chg.item_name)
        if post in _NEW_ONLY_SECTIONS and chg.section_key == pre:
            chg.section_key = post
            pending_changes.append(chg)
            if len(pending_changes) >= _BATCH_SIZE:
                _flush(SupplierItemChange, pending_changes)
    _flush(SupplierItemChange, pending_changes)


def _reclassify_reverse(apps: Any, schema_editor: Any) -> None:
    SupplierItem = apps.get_model("catalog", "SupplierItem")
    SupplierItemChange = apps.get_model("catalog", "SupplierItemChange")

    pending_items: list[Any] = []
    for item in SupplierItem.objects.only(
        "id", "name", "upstream_category", "section_key"
    ).iterator(chunk_size=_BATCH_SIZE):
        pre = _classify_pre_0058(item.name, item.upstream_category)
        post = _classify_post_0058(item.name, item.upstream_category)
        if (pre != post and item.section_key == post) or item.section_key in _NEW_ONLY_SECTIONS:
            reverted = pre
            if reverted != item.section_key:
                item.section_key = reverted
                pending_items.append(item)
                if len(pending_items) >= _BATCH_SIZE:
                    _flush(SupplierItem, pending_items)
    _flush(SupplierItem, pending_items)

    pending_changes: list[Any] = []
    for chg in (
        SupplierItemChange.objects.filter(section_key__in=_NEW_ONLY_SECTIONS)
        .only("id", "item_name", "section_key")
        .iterator(chunk_size=_BATCH_SIZE)
    ):
        pre = _classify_pre_0058(chg.item_name)
        post = _classify_post_0058(chg.item_name)
        if chg.section_key == post:
            reverted = pre
        elif chg.section_key in {"design_editing", "streaming_media"}:
            reverted = "editing_media"
        else:
            reverted = pre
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
