"""The five status tones: each one's words read on its own tint, on the site and in
the panel's light and dark themes, and the "with us" tone stays apart from cobalt,
which marks what can be pressed. Every value is read from the stylesheets."""

import colorsys
import hashlib
import re
from pathlib import Path

import pytest
import unfold
from django.contrib.messages import constants
from django.contrib.messages.storage.base import Message
from django.core.cache import cache
from django.template.loader import render_to_string
from django.urls import reverse
from playwright.sync_api import expect

from apps.catalog.tests.test_admin import catalogue as catalogue
from apps.catalog.tests.test_admin import change_url, form_of, plan_prefix
from apps.core.panel_links import with_return_to
from apps.core.tests.test_accessibility_browser import contrast
from apps.core.tests.test_panel_session import browser_cookies
from apps.orders.models import UnpaidExpirySweep
from apps.orders.services import OrderLine
from apps.orders.status import ICON
from apps.orders.tests.conftest import buyer as buyer
from apps.orders.tests.conftest import encryption_keys as encryption_keys
from apps.orders.tests.conftest import plan as plan
from apps.orders.tests.test_customer_browser import context_for
from apps.orders.tests.test_paid_cancellation import paid_order

CSS = Path(__file__).resolve().parents[3] / "static" / "css"
# Attention, with us, done, closed, problem: the site keeps the badge names it had.
SITE_TONES = ("time", "progress", "ok", "neutral", "danger")
PANEL_TONES = ("attention", "progress", "done", "closed", "problem")
PANEL_NOTICES = {
    "success": ("done", "check", "موفق", True),
    "info": ("progress", "info", "اطلاع", True),
    "warning": ("attention", "attention", "هشدار", False),
    "error": ("problem", "alert", "خطا", False),
}


def hex_tokens(text: str) -> dict[str, str]:
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\b", text))


def to_oklab(colour: str) -> tuple[float, float, float]:
    srgb = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in srgb)
    long_ = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    medium = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    short = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (
        0.2104542553 * long_ + 0.7936177850 * medium - 0.0040720468 * short,
        1.9779984951 * long_ - 2.4285922050 * medium + 0.4505937099 * short,
        0.0259040371 * long_ + 0.7827717662 * medium - 0.8086757660 * short,
    )


def from_oklab(lightness: float, a: float, b: float) -> str:
    long_ = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    medium = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    short = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    linear = (
        4.0767416621 * long_ - 3.3077115913 * medium + 0.2309699292 * short,
        -1.2684380046 * long_ + 2.6097574011 * medium - 0.3413193965 * short,
        -0.0041960863 * long_ - 0.7034186147 * medium + 1.7076147010 * short,
    )
    srgb = (12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in linear)
    return "#" + "".join(f"{round(max(0.0, min(1.0, c)) * 255):02x}" for c in srgb)


def mixed(colour: str, ground: str, share: float) -> str:
    """CSS `color-mix(in oklab, colour share%, ground)`."""
    one, two = to_oklab(colour), to_oklab(ground)
    return from_oklab(*(x * share + y * (1 - share) for x, y in zip(one, two, strict=True)))


def rgb(colour: str) -> str:
    return "rgb({}, {}, {})".format(*(int(colour[i : i + 2], 16) for i in (1, 3, 5)))


def hue(colour: str) -> float:
    return colorsys.rgb_to_hls(*(int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)))[0] * 360


def resolve(value: str, tokens: dict[str, str]) -> str:
    value = value.strip()
    mix = re.fullmatch(
        r"color-mix\(in oklab, var\((--[a-z0-9-]+)\) (\d+)%, var\((--[a-z0-9-]+)\)\)", value
    )
    if mix:
        return mixed(tokens[mix[1]], tokens[mix[3]], int(mix[2]) / 100)
    plain = re.fullmatch(r"var\((--[a-z0-9-]+)\)", value)
    assert plain, value
    return tokens[plain[1]]


def site_tokens() -> dict[str, str]:
    """input.css, then storefront.css's remapping, as every customer page loads them."""
    tokens = hex_tokens((CSS / "input.css").read_text(encoding="utf-8"))
    store = (CSS / "storefront.css").read_text(encoding="utf-8")
    tokens.update(hex_tokens(store))
    for name, ref in re.findall(r"(--color-[a-z0-9-]+)\s*:\s*var\((--[a-z0-9-]+)\)", store):
        if ref in tokens:
            tokens[name] = tokens[ref]
    return tokens


def site_badges() -> dict[str, tuple[str, str]]:
    source = (CSS / "input.css").read_text(encoding="utf-8")
    tokens = site_tokens()
    badges = {}
    for tone in SITE_TONES:
        rule = re.search(rf"\.badge--{tone}\s*\{{([^}}]*)\}}", source)
        assert rule, f".badge--{tone} is missing from input.css"
        fields = dict(
            (key.strip(), val)
            for key, val in (part.split(":", 1) for part in rule[1].split(";") if ":" in part)
        )
        badges[tone] = (resolve(fields["color"], tokens), resolve(fields["background"], tokens))
    return badges


def panel_tokens(theme: str) -> dict[str, str]:
    source = (CSS / "admin-experience.css").read_text(encoding="utf-8")
    block = re.search(r"html\.dark\{([^}]*)\}" if theme == "dark" else r":root\{([^}]*)\}", source)
    assert block, theme
    return hex_tokens(block[1])


def panel_tones(theme: str) -> dict[str, tuple[str, str]]:
    tokens = panel_tokens(theme)
    return {
        tone: (tokens[f"--panel-{tone}-text"], tokens[f"--panel-{tone}-bg"]) for tone in PANEL_TONES
    }


@pytest.mark.parametrize("tone", SITE_TONES)
def test_each_site_tone_reads_on_its_own_tint(tone):
    text, tint = site_badges()[tone]
    assert contrast(rgb(text), rgb(tint)) >= 4.5, (tone, text, tint)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("tone", PANEL_TONES)
def test_each_panel_tone_reads_on_its_own_tint(theme, tone):
    text, tint = panel_tones(theme)[tone]
    assert contrast(rgb(text), rgb(tint)) >= 4.5, (theme, tone, text, tint)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_words_and_links_read_on_the_ground_of_the_page(theme):
    tokens = panel_tokens(theme)
    ground = rgb(tokens["--panel-ground"])
    assert tokens["--panel-surface"] != tokens["--panel-ground"], "a section would not stand apart"
    for name in ("ink", "text", "accent", "danger", "time"):
        assert contrast(rgb(tokens[f"--panel-{name}"]), ground) >= 4.5, (theme, name)


@pytest.mark.parametrize(
    "tone,badge,icon,label,hidden",
    [
        ("success", "ok", "check", "موفق", True),
        ("info", "progress", "info", "اطلاع", True),
        ("warning", "time", "attention", "هشدار", False),
        ("error", "danger", "alert", "خطا", False),
    ],
)
def test_site_notices_share_accessible_status_tones(tone, badge, icon, label, hidden):
    markup = render_to_string("storefront/notice.html", {"tone": tone, "body": "A message"})
    assert f'data-notice="{tone}"' in markup
    assert f'href="#i-{icon}"' in markup
    assert markup.count(label) == 1 and markup.count("A message") == 1
    assert bool(re.search(r'class="[^"]*notice__label[^"]*sr-only', markup)) is hidden
    assert icon != ICON["closed"]
    assert f'id="i-{icon}"' in (
        CSS.parents[1] / "templates" / "storefront" / "icons.html"
    ).read_text(encoding="utf-8")
    source = (CSS / "input.css").read_text(encoding="utf-8")
    assert re.search(rf'\[data-notice="{tone}"\],\s*\.badge--{badge}\s*\{{', source)
    text, tint = site_badges()[badge]
    assert contrast(rgb(text), rgb(tint)) >= 4.5


@pytest.mark.parametrize("tone", PANEL_NOTICES)
def test_unfold_flashes_have_panel_cues(tone):
    _, icon, word, spoken_only = PANEL_NOTICES[tone]
    level = getattr(constants, tone.upper())
    markup = render_to_string(
        "unfold/helpers/messages.html",
        {
            "messages": [Message(level, "A message")],
            "DEFAULT_MESSAGE_LEVELS": constants.DEFAULT_LEVELS,
        },
    )
    assert f'data-panel-notice="{tone}"' in markup
    assert f'href="#i-{icon}"' in markup
    assert markup.count(word) == markup.count("A message") == 1
    assert bool(re.search(r'class="[^"]*panel-notice__label[^"]*sr-only', markup)) is spoken_only


def test_unfold_error_helper_keeps_its_validation_markup():
    markup = render_to_string(
        "unfold/helpers/messages/error.html", {"errors": ["First error", "Second error"]}
    )
    assert 'class="errornote ' in markup
    assert "First error" in markup and "Second error" in markup
    assert "panel-notice" not in markup


# templates/unfold/helpers/messages.html copies this version of Unfold's loop, so an
# upgrade that changes the original must be read into the copy before it ships.
UNFOLD_MESSAGE_LOOP_SHA256 = "8b9c5423166ee26bfa751e2e671ad210857fd09e49570bb877f7a383980e9089"


def test_unfold_message_loop_is_the_one_our_copy_follows():
    original = Path(unfold.__file__).parent / "templates/unfold/helpers/messages.html"
    digest = hashlib.sha256(original.read_bytes()).hexdigest()
    assert digest == UNFOLD_MESSAGE_LOOP_SHA256, (
        "Unfold changed its message loop: compare it with templates/unfold/helpers/"
        f"messages.html, then pin {digest}"
    )


def assert_panel_notice(notice, tone, *, icon=None):
    """Read the colours that survive the browser's cascade on each notice."""
    token, default_icon, word, spoken_only = PANEL_NOTICES[tone]
    expect(notice).to_have_attribute("data-panel-notice", tone)
    label = notice.locator(".panel-notice__label")
    expect(label).to_have_text(word)
    assert label.evaluate("el => el.classList.contains('sr-only')") is spoken_only
    if spoken_only:
        expect(label).to_have_css("position", "absolute")
        expect(label).to_have_css("clip-path", "inset(50%)")
    if icon == "pause_circle":
        expect(notice.locator('[aria-hidden="true"]')).to_have_text(icon)
    else:
        use = notice.locator("svg use")
        expect(use).to_have_attribute("href", f"#i-{default_icon}")
        assert use.evaluate(
            "el => document.getElementById(el.getAttribute('href').slice(1)) !== null"
        )
    body = notice.locator(".panel-notice__body")
    bg, tint = notice.evaluate(
        "(el, token) => {const css = getComputedStyle(el);"
        "return [css.backgroundColor, css.getPropertyValue(`--panel-${token}-bg`).trim()];}",
        token,
    )
    assert bg == rgb(tint)
    for words in [label, body, *body.locator("h2, p, a").all()]:
        colour = words.evaluate("el => getComputedStyle(el).color")
        assert contrast(colour, bg) >= 4.5, (tone, words.inner_text(), colour, bg)


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width,theme", [(390, "light"), (1440, "dark")])
def test_a_cost_warning_and_a_save_draw_their_own_tones(
    browser, live_server, admin_user, client, catalogue, width, theme
):
    client.force_login(admin_user)
    product = catalogue["live"]
    path = change_url(product)
    data = form_of(client, path)
    data[f"{plan_prefix(data, product.plans.get())}-cost_price"] = ["300000"]
    response = client.post(path, data)
    assert response.status_code == 302
    context = context_for(browser, live_server, admin_user, width)
    context.add_cookies(browser_cookies(client, live_server.url))
    page = context.new_page()
    try:
        page.emulate_media(color_scheme=theme)
        url = live_server.url + reverse("admin:catalog_product_changelist")
        page.goto(url)
        expect(page).to_have_url(url)
        expect(page.locator("#changelist")).to_be_visible()
        if theme == "dark":
            expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))
        warning = page.locator('[data-panel-notice="warning"]')
        expect(warning).to_contain_text("زیر قیمت تأمین")
        assert_panel_notice(warning, "warning")
        success = page.locator('[data-panel-notice="success"]')
        expect(success).to_contain_text("ذخیره شد")
        assert_panel_notice(success, "success")
    finally:
        context.close()


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width,theme", [(390, "dark"), (1440, "light")])
def test_reconciliation_and_a_stale_worker_draw_their_own_tones(
    browser, live_server, admin_user, buyer, plan, width, theme
):
    first, _ = paid_order(buyer, admin_user, [OrderLine(plan, 1)])
    second, _ = paid_order(buyer, admin_user, [OrderLine(plan, 1)])
    # The program that cancels unpaid orders is off: neither its check nor its trace is there.
    UnpaidExpirySweep.objects.all().delete()
    cache.clear()
    context = context_for(browser, live_server, admin_user, width)
    page = context.new_page()
    try:
        page.emulate_media(color_scheme=theme)
        url = live_server.url + reverse("admin:orders_order_reconciliation")
        page.goto(url)
        expect(page).to_have_url(url)
        expect(page.locator("#reconciliation-title")).to_be_visible()
        if theme == "dark":
            expect(page.locator("html")).to_have_class(re.compile(r"\bdark\b"))
        # The warning is said once and names both orders; each payment only carries the mark.
        notice = page.locator(".order-reference-warning")
        expect(notice).to_have_count(1)
        assert_panel_notice(notice, "warning")
        links = notice.locator("a").evaluate_all("els => els.map(el => el.getAttribute('href'))")
        # Each order opened from here leads back to this day.
        day = reverse("admin:orders_order_reconciliation")
        assert sorted(links) == sorted(
            with_return_to(reverse("admin:orders_order_change", args=[order.pk]), day)
            for order in (first, second)
        )
        expect(page.locator(".reconciliation-table .panel-pill", has_text="تکراری")).to_have_count(
            2
        )
        url = live_server.url + reverse("admin:orders_order_changelist") + "?tab=all"
        page.goto(url)
        expect(page).to_have_url(url)
        expect(page.locator(".order-queue-tabs")).to_be_visible()
        assert_panel_notice(page.locator("[data-expiry-notice]"), "error")
    finally:
        context.close()


def test_the_problem_triangle_still_marks_late_orders():
    assert ICON["problem"] == "alert"
    assert ICON["attention"] == "clock"


def test_the_with_us_tone_is_not_the_colour_of_what_can_be_pressed():
    cobalt = hex_tokens((CSS / "storefront.css").read_text(encoding="utf-8"))["--v-accent"]
    panel = (CSS / "admin-experience.css").read_text(encoding="utf-8")
    dark = re.search(r"html\.dark\{([^}]*)\}", panel)
    assert dark
    dark_accent = hex_tokens(dark[1])["--panel-accent"]
    site = hex_tokens((CSS / "input.css").read_text(encoding="utf-8"))
    light = re.search(r":root\{([^}]*)\}", panel)
    assert light
    cyans = [site["--color-progress"], site["--color-progress-text"]]
    cyans += [
        hex_tokens(theme[1])[f"--panel-progress-{part}"]
        for theme in (light, dark)
        for part in ("bg", "text")
    ]
    for colour in cyans:
        for accent in (cobalt, dark_accent):
            distance = abs(hue(colour) - hue(accent))
            assert min(distance, 360 - distance) >= 25, (colour, accent)
