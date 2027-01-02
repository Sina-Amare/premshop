"""Every shop page and error page under the policy, with and without JavaScript: its
assets load, its forms post here, and the browser reports no violation."""

import re
from pathlib import Path
from uuid import uuid4

import pytest
from django.conf import settings
from django.urls import reverse
from playwright.sync_api import Page

from apps.cart.models import Cart, CartItem
from apps.core.tests.test_content_security_policy import POLICY
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.conftest import buyer as buyer
from apps.orders.tests.conftest import encryption_keys as encryption_keys
from apps.orders.tests.conftest import plan as plan
from apps.orders.tests.test_customer_browser import context_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

UNLOADED = """device => [
  ...[...document.styleSheets]
    .filter(s => { try { return !s.cssRules.length } catch { return true } })
    .map(s => `stylesheet ${s.href}`),
  ...[...document.images].filter(i => i.getAttribute('src') && i.complete && !i.naturalWidth)
    .map(i => `image ${i.src}`),
  ...[...document.fonts].filter(f => f.status === 'error' && !device.includes(f.family))
    .map(f => `font ${f.family}`),
  ...[...document.forms].map(f => f.action)
    .filter(a => new URL(a).origin !== location.origin).map(a => `form to ${a}`),
]"""


def add_style(page: Page, css: str) -> None:
    """A test's own style, from the page's host: the shop's policy refuses an inline one."""
    url = f"/test-style-{uuid4().hex}.css"
    page.route(f"**{url}", lambda route: route.fulfill(body=css, content_type="text/css"))
    page.add_style_tag(url=url)


def device_fonts() -> list[str]:
    """Families whose faces name only a font on the visitor's device (`local()`): where it is
    missing, as Tahoma is on CI's Linux, the browser moves to the next family and no download
    failed."""
    css = "".join(
        path.read_text(encoding="utf-8")
        for path in Path(settings.BASE_DIR, "static", "css").glob("*.css")
    )
    faces = re.findall(r"@font-face\s*\{([^}]*)\}", css)
    return sorted(
        {re.findall(r'font-family:\s*"?([^";]+)', face)[0] for face in faces if "url(" not in face}
    )


def watch(page, problems):
    page.on(
        "console",
        lambda message: "Content Security Policy" in message.text and problems.append(message.text),
    )
    page.on("pageerror", lambda error: problems.append(str(error)))
    page.on("requestfailed", lambda request: problems.append(f"{request.url} {request.failure}"))
    page.on(
        "response",
        lambda response: response.status >= 400
        and response.request.resource_type != "document"
        and problems.append(f"{response.status} {response.url}"),
    )


def visit(page, url, status, problems):
    response = page.goto(url)
    assert response.status == status, url
    assert response.headers["content-security-policy"] == POLICY, url
    page.wait_for_load_state("networkidle")
    problems += [f"{url}: {problem}" for problem in page.evaluate(UNLOADED, device_fonts())]


@pytest.mark.parametrize("javascript", [True, False], ids=["javascript", "no-javascript"])
def test_every_shop_page_works_under_the_policy(
    browser, live_server, buyer, plan, javascript, monkeypatch
):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    CartItem.objects.create(cart=Cart.objects.create(user=buyer), plan=plan)
    product = plan.product
    problems: list[str] = []
    visitor = browser.new_context(java_script_enabled=javascript)
    customer = context_for(browser, live_server, buyer, 1440, javascript=javascript)
    try:
        page = visitor.new_page()
        watch(page, problems)
        for path in (
            reverse("home"),
            reverse("category", args=[product.category.slug]),
            reverse("product", args=[product.slug]),
            reverse("search") + f"?q={product.name}",
            reverse("faq"),
            reverse("login-code"),
            reverse("order-tracking", args=[order.tracking_token]),
        ):
            visit(page, live_server.url + path, 200, problems)
        visit(page, live_server.url + "/no-such-page/", 404, problems)
        page = customer.new_page()
        watch(page, problems)
        for path in (
            reverse("cart"),
            reverse("checkout"),
            reverse("account"),
            reverse("order-list"),
            reverse("order-invoice", args=[order.order_number]),
            reverse("order-detail", args=[order.order_number]),
        ):
            visit(page, live_server.url + path, 200, problems)
        if not javascript:
            # The browser posts the form itself; a form without its cookie is refused.
            cancel = page.locator("#order-cancel")
            cancel.locator("summary").click()
            customer.clear_cookies()
            with page.expect_navigation() as refused:
                cancel.get_by_role("button", name="لغو سفارش").click()
            assert refused.value.status == 403
            assert refused.value.headers["content-security-policy"] == POLICY
            problems += page.evaluate(UNLOADED, device_fonts())

        def fails(*args, **kwargs):
            raise RuntimeError("forced")

        monkeypatch.setattr("apps.catalog.views.render", fails)
        visit(page, live_server.url + reverse("faq"), 500, problems)
    finally:
        visitor.close()
        customer.close()
    assert not problems, "\n".join(problems)
