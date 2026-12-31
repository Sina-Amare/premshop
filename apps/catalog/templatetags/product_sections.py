"""A selling section's «###» headings as features, each beside its picture."""

from __future__ import annotations

from itertools import zip_longest
from typing import Any

from django import template

from apps.catalog.models import ProductSection
from apps.core.richtext import render_features

register = template.Library()


@register.simple_tag
def features_of(section: ProductSection) -> dict[str, Any]:
    """The first picture belongs to the first heading, and so on. One without a heading is `loose`."""
    opening, texts = render_features(section.body)
    pictures = section.pictures
    features: list[dict[str, Any]] = [
        {"text": text, "picture": picture}
        for text, picture in zip_longest(texts, pictures[: len(texts)])
    ]
    # A feature with a picture fills its row: between two without one it would leave a hole.
    features.sort(key=lambda feature: not (feature["picture"] and feature["picture"]["file"]))
    return {"opening": opening, "features": features, "loose": pictures[len(texts) :]}
