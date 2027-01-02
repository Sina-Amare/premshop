"""What base.html prints twice in <head>: once for the browser, once for a link preview."""

from __future__ import annotations

import re
import unicodedata
from html import unescape

from django import template
from django.conf import settings
from django.template.base import NodeList, Parser, Token
from django.template.context import Context
from django.utils.crypto import salted_hmac
from django.utils.html import json_script
from django.utils.safestring import SafeString, mark_safe

register = template.Library()

SHOP = "PremShop"


@register.simple_tag
def json_ld(value: object) -> SafeString:
    """Reuse Django's script-safe JSON escaping, changing only its MIME type."""
    return mark_safe(  # noqa: S308  # nosec B308, B703
        json_script(value).replace('type="application/json"', 'type="application/ld+json"', 1)
    )


def _ends_left_to_right(text: str) -> bool:
    """Whether the last strongly directional character is left-to-right.

    Digits, Persian ones included, and punctuation take the direction of the
    letter before them, so they are passed over.
    """
    for char in reversed(text):
        kind = unicodedata.bidirectional(char)
        if kind in ("R", "AL"):
            return False
        if kind == "L":
            return True
    return False


@register.filter(is_safe=True)
def shop_title(part: str) -> str:
    """The page's own title, then « | PremShop».

    A right-to-left mark follows a Latin run that ends the page's part: without
    it the bar and the brand join that run, and the tab reads «PremShop» before
    the name it should follow.
    """
    part = part.strip()
    if not part:
        return SHOP
    mark = "\N{RIGHT-TO-LEFT MARK}" if _ends_left_to_right(unescape(part)) else ""
    return f"{part}{mark} | {SHOP}"


# New at every request, counting down, or said once: none is a change of the page.
_PASSING = re.compile(
    r'name="csrfmiddlewaretoken" value="[^"]*"|data-wait="\d*"|<!--said-->.*?<!--/said-->',
    re.DOTALL,
)


@register.filter
def stamp(part: object) -> str:
    """A short mark that changes when what it stands for does (static/js/tabs.js).

    Keyed, so the mark of an account does not give its number away.
    """
    return salted_hmac("stamp", _PASSING.sub("", str(part))).hexdigest()[:16]


@register.simple_tag
def release() -> str:
    """Which release printed this page. One that stays open through an update has the old styles
    and scripts, so static/js/in-place.js never puts the next release's <main> into it."""
    return str(settings.GIT_COMMIT)[:12]


class CaptureNode(template.Node):
    def __init__(self, nodelist: NodeList, name: str) -> None:
        self.nodelist, self.name = nodelist, name

    def render(self, context: Context) -> str:
        context[self.name] = self.nodelist.render(context)
        return ""


@register.tag
def capture(parser: Parser, token: Token) -> CaptureNode:
    """`{% capture name %}…{% endcapture %}` renders once into `name` and prints nothing.

    A block can appear once in a template, and the title and the description are
    each printed twice.
    """
    try:
        _, name = token.split_contents()
    except ValueError:
        raise template.TemplateSyntaxError("{% capture %} takes one name") from None
    nodelist = parser.parse(("endcapture",))
    parser.delete_first_token()
    return CaptureNode(nodelist, name)
