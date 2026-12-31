"""A selling section's «###» headings as features, each beside its picture or a drawing of it."""

from __future__ import annotations

import re
from itertools import batched, zip_longest
from typing import Any

from django import template
from django.utils.html import strip_tags

from apps.catalog.models import ProductSection
from apps.core.richtext import render_features

register = template.Library()

# The drawings of _scene.html, by the words a heading says it with. A word counts from its
# beginning, so «کد» finds «کدنویسی» and not «کدام».
SCENES = {
    "photo": "عکس|تصویر|Nano Banana|Imagine",
    "video": "ویدیو|ویدئو|فیلم|Flow(?! Music)",
    "voice": "صوتی|صدا|موسیقی|آهنگ|پادکست|پلی‌لیست|Voice|Flow Music|Music",
    "calendar": "پروژه|زمان‌بندی|برنامه‌ریزی|تکراری",
    "agents": "ایجنت|دستیار|خودکار|امتحان",
    "storage": "فضای(?! کاری)|میزبانی|گیگابایت|ترابایت",
    "code": "کد(?!ام| گیفت| تخفیف)|برنامه|اپ(?!ل(?!یک)|راتور)|سایت|ابزار|Composer|Codex|Colab",
    "files": "فایل|جدول|گزارش|سند|PDF",
    "research": "تحقیق|پژوهش|جستجو|پیدا|Research|Notebook",
    "quota": "سهمیه|اعتبار|(?<!در )برابر|واحد پردازش",
    "chat": "چت|مکالمه|حافظه|پیام",
    "office": "Gmail|Docs|Sheets|ایمیل",
    "learn": "یادگیری|آموزش|درس(?!ت)|Study",
    "check": "بررسی|باگ|مشکل|امنیت",
    "model": "مدل|عمیق|استدلال|مسائل|مسئله",
    "bundle": "اشتراک|اکانت|سرویس|قالب|پلاگین|افزونه",
}
SAID = {scene: re.compile(rf"(?<!\w)(?:{words})") for scene, words in SCENES.items()}
# What a drawing can print large: «۴۰۰ گیگابایت», «۲ برابر».
NUMBER = r"(?<![۰-۹.,٫٬/])(?<!تا )"  # Not the end of «۱.۵» or of «۵ تا ۲۰».
FIGURE = re.compile(NUMBER + r"[۰-۹]+(?:[.,٫٬/][۰-۹]+)* (?:گیگابایت|ترابایت|برابر|واحد|اعتبار)")
# «۴ برابر» of what: the first plan named after it, in the heading or in the text.
TIMES = re.compile(
    NUMBER + r"([۲-۹]) برابر.{0,30}?(نسخه‌ی رایگان|رایگان|Plus|Pro|Go|Premium)\b", re.DOTALL
)
BARS = 140  # The width _scene.html has for the longer bar.


def _times(text: str) -> dict[str, Any]:
    """Blocks to scale for «۴ برابر سهمیه‌ی Plus»: one for Plus, four for this plan."""
    said = TIMES.search(text)
    if not said:
        return {}
    count, gap = int(said[1]), 4
    width = (BARS - gap * (count - 1)) // count
    return {"of": said[2], "width": width, "blocks": [(width + gap) * n for n in range(count)]}


def _scene(heading: str, used: set[str]) -> str:
    """The drawing for what the heading says first, each once in a section.

    shortcut: a heading with none of these words gets the star, and several get several stars;
    add drawings when music or gift cards come to the shop.
    """
    found = {
        scene: match.start() for scene, said in SAID.items() if (match := said.search(heading))
    }
    free = {scene: at for scene, at in found.items() if scene not in used}
    return min(free, key=lambda scene: free[scene], default="spark")


@register.simple_tag
def features_of(section: ProductSection) -> dict[str, Any]:
    """The first picture belongs to the first heading, and so on. One without a heading is `loose`."""
    opening, texts = render_features(section.body)
    pictures = section.pictures
    pictured: list[dict[str, Any]] = []
    drawn: list[dict[str, Any]] = []
    used: set[str] = set()
    for text, picture in zip_longest(texts, pictures[: len(texts)]):
        feature: dict[str, Any] = {"text": text, "picture": picture}
        if picture and picture["file"]:
            pictured.append(feature | {"look": "pictured"})
            continue
        heading = strip_tags(text.partition("</h3>")[0])
        figure = FIGURE.search(heading)
        scene = _scene(heading, used)
        used.add(scene)
        feature |= {"look": "drawn", "scene": scene, "figure": figure[0] if figure else ""}
        if figure and figure[0].endswith("برابر"):
            feature["times"] = _times(strip_tags(text))
        drawn.append(feature)
    for row in batched(drawn, 2, strict=False):
        # The longer text of the two gets the wider tile, so that both end near one line.
        longer = max(row, key=lambda feature: len(strip_tags(feature["text"])))
        longer["look"] += " rich__block--wide" if len(row) == 2 else " rich__block--row"
    return {"opening": opening, "features": pictured + drawn, "loose": pictures[len(texts) :]}
