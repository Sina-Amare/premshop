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
    "video": "ویدیو|فیلم|Flow",
    "voice": "صوتی|صدا|موسیقی|Voice|Music",
    "calendar": "پروژه|زمان‌بندی|برنامه‌ریزی|تکراری",
    "agents": "ایجنت|دستیار|خودکار|امتحان",
    "storage": "فضای|میزبانی|گیگابایت|ترابایت",
    "code": "کد(?!ام)|برنامه|اپ|سایت|ابزار|Composer|Codex|Colab",
    "files": "فایل|جدول|گزارش|سند|PDF",
    "research": "تحقیق|پژوهش|جستجو|پیدا|Research|Notebook",
    "quota": "سهمیه|اعتبار|برابر|واحد پردازش",
    "chat": "چت|مکالمه|حافظه|پیام",
    "office": "Gmail|Docs|Sheets|ایمیل",
    "learn": "یادگیری|آموزش|درس|Study",
    "check": "بررسی|باگ|مشکل|امنیت",
    "model": "مدل|عمیق|استدلال|مسائل|مسئله",
    "bundle": "اشتراک|اکانت|سرویس|قالب|پلاگین|افزونه",
}
SAID = {scene: re.compile(rf"(?<!\w)(?:{words})") for scene, words in SCENES.items()}
# What a drawing can print large: «۴۰۰ گیگابایت», «۲ برابر».
FIGURE = re.compile(r"[۰-۹]+ (?:گیگابایت|ترابایت|برابر|واحد|اعتبار)")


def _scene(heading: str, used: set[str]) -> str:
    """The drawing for what the heading says first, and not the same one twice in a section."""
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
        feature = {"text": text, "picture": picture}
        if picture and picture["file"]:
            pictured.append(feature | {"look": "pictured"})
            continue
        heading = strip_tags(text.partition("</h3>")[0])
        figure = FIGURE.search(heading)
        scene = _scene(heading, used)
        used.add(scene)
        drawn.append(
            feature | {"look": "drawn", "scene": scene, "figure": figure[0] if figure else ""}
        )
    for row in batched(drawn, 2, strict=False):
        # The longer text of the two gets the wider tile, so that both end near one line.
        longer = max(row, key=lambda feature: len(strip_tags(feature["text"])))
        longer["look"] += " rich__block--wide" if len(row) == 2 else " rich__block--row"
    return {"opening": opening, "features": pictured + drawn, "loose": pictures[len(texts) :]}
