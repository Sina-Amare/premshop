"""The links of a panel list's column heads."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

from django import template
from django.contrib.admin.views.main import ORDER_VAR, ChangeList

register = template.Library()


@register.simple_tag
def sort_address(cl: ChangeList, header: dict[str, Any]) -> str:
    """The list sorted by this column alone, and turned round on the next press.

    Django keeps every column pressed before as a further sort, so a few presses left
    arrows on several columns and an order nobody asked for.
    """
    order = parse_qs(urlsplit(header["url_primary"]).query)[ORDER_VAR][0]
    return cl.get_query_string({ORDER_VAR: order.split(".")[0]})
