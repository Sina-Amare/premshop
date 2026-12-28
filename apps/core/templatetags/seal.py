"""Enamad's seal for the footer. A tag, since the 400 and the 500 run no context processor."""

from __future__ import annotations

from django import template
from django.conf import settings

register = template.Library()


@register.simple_tag
def enamad_query() -> str:
    """What the seal's link and its picture are asked with; blank without a seal.
    The form is from general knowledge, not checked against Enamad's live panel."""
    return f"id={settings.ENAMAD_ID}&Code={settings.ENAMAD_CODE}" if settings.ENAMAD_ID else ""
