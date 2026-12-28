"""Enamad's seal for the footer. A tag, since the 400 and the 500 run no context processor."""

from __future__ import annotations

from django import template
from django.conf import settings

register = template.Library()


@register.simple_tag
def enamad() -> dict[str, str]:
    """The seal's id and code, both blank without a seal."""
    return {"id": settings.ENAMAD_ID, "code": settings.ENAMAD_CODE}
