import ipaddress
import ssl
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.core.tests.test_accessibility_browser import RUN_AXE, SERIOUS, STYLED, add_axe
from apps.orders import models
from apps.orders.tests.test_customer_delivery import code_from_mail, delivered, verified
from apps.orders.tests.test_input_clock import operator as operator

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.fixture
def https_server(live_server, settings, tmp_path):
    """TLS in front of Django, including its secure-origin CSRF check."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    upstream = urlsplit(live_server.url)

    class Proxy(BaseHTTPRequestHandler):
        def forward(self):
            transport = HTTPConnection(upstream.hostname, upstream.port, timeout=20)
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            headers = {**dict(self.headers), "X-Forwarded-Proto": "https"}
            try:
                transport.request(self.command, self.path, body=body, headers=headers)
                response = transport.getresponse()
                content = response.read()
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in ("content-length", "connection", "transfer-encoding"):
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            finally:
                transport.close()

        do_GET = do_POST = forward

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    settings.SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def customer_context(browser, url, buyer, width):
    client = Client()
    client.force_login(buyer)
    context = browser.new_context(
        viewport={"width": width, "height": 1000}, ignore_https_errors=True
    )
    context.add_cookies(
        [{"name": settings.SESSION_COOKIE_NAME, "value": client.session.session_key, "url": url}]
    )
    return context, client.session.session_key


def capture(page, url, landmark, name, width, tmp_path):
    assert page.url == url
    expect(page.locator(landmark)).to_be_visible()
    # A page reached by a form's POST still loads its stylesheets after the response.
    page.wait_for_load_state("load")
    page.evaluate("document.fonts.ready")
    assert page.evaluate(STYLED), "A page with missing styles cannot prove its layout."
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.screenshot(path=str(tmp_path / f"{name}-{width}.png"), full_page=True)


def scan(page):
    add_axe(page)
    failures = [row for row in page.evaluate(RUN_AXE)["violations"] if row["impact"] in SERIOUS]
    assert not failures, [
        (row["id"], [node["target"] for node in row["nodes"]]) for row in failures
    ]


@pytest.mark.parametrize("width", [390, 1440])
def test_https_code_and_keyboard_reveal_is_private_and_accessible(
    browser, https_server, buyer, plan, operator, width, tmp_path, mailoutbox
):
    order, item = delivered(buyer, plan, operator)
    type(buyer).objects.filter(pk=buyer.pk).update(phone="09123456789")
    models.Order.objects.filter(pk=order.pk).update(placement_phone="09123456789")
    context, _ = customer_context(browser, https_server, buyer, width)
    page = context.new_page()
    detail = https_server + reverse("order-detail", args=[order.order_number])
    reveal = https_server + reverse("order-delivery-reveal", args=[order.order_number, item.pk])
    try:
        page.goto(detail)
        capture(page, detail, "#order-delivery", "masked", width, tmp_path)
        expect(page.locator("[data-delivery-recovery]")).to_have_count(0)
        expect(page.get_by_role("button", name="فرستادن کد با پیامک")).to_contain_text(
            "۰۹۱۲•••۶۷۸۹"
        )
        scan(page)
        assert "delivered-secret" not in page.content()
        # A reload would drop this, so its survival proves each step happened in place.
        page.evaluate("window.stayed = true")
        page.get_by_role("button", name="فرستادن کد به ایمیل").focus()
        page.keyboard.press("Enter")
        # The code's boxes come with its sending; the sent notice says it is out.
        sent = page.locator("#delivery-step [data-notice=success]")
        expect(sent).to_contain_text("کد را به ایمیل")
        expect(sent).to_contain_text("•••@")
        cells = page.locator("#order-delivery .otp__cell")
        for narrow in (width, 320):
            page.set_viewport_size({"width": narrow, "height": 900})
            frame, first, last = (
                part.bounding_box()
                for part in (page.locator("#order-delivery .order-code"), cells.first, cells.last)
            )
            left = min(first["x"], last["x"])
            right = max(first["x"] + first["width"], last["x"] + last["width"])
            assert frame["x"] < left and right < frame["x"] + frame["width"]
        page.set_viewport_size({"width": width, "height": 900})
        # The customer types the code next, and hears the notice with the box.
        expect(cells.first).to_be_focused()
        assert sent.get_attribute("id") in cells.first.get_attribute("aria-describedby")
        card = detail
        assert page.url == card
        assert page.evaluate("window.stayed") is True
        code = code_from_mail()
        page.keyboard.type("000000" if code != "000000" else "111111")
        expect(page.locator("#delivery-code-error")).to_contain_text("کد اشتباه است")
        capture(page, card, "#order-delivery", "code-error", width, tmp_path)
        expect(cells.first).to_be_enabled()
        expect(cells.first).to_have_value("")
        # The section is replaced right after the row turns green, so the green is recorded as it happens.
        page.evaluate(
            """() => new MutationObserver(() => {
                 if (document.querySelectorAll('#code-cells .is-ok').length === 6) sessionStorage.green = '1';
               }).observe(document.getElementById('code-cells'), {subtree: true, attributes: true})"""
        )
        cells.first.focus()
        # One thing was asked for, so the right code opens it with no second button to press.
        with page.expect_response(lambda response: response.url == reveal) as seen:
            page.keyboard.type(code)
        response = seen.value
        assert page.evaluate("sessionStorage.green") == "1"
        assert page.evaluate("window.stayed") is True
        assert "no-store" in response.headers["cache-control"]
        assert response.headers["content-encoding"] == "identity"
        assert response.headers["referrer-policy"] == "same-origin"
        expect(page.locator("[data-customer-delivery]")).to_contain_text("delivered-secret")
        capture(page, card, "[data-customer-delivery]", "revealed", width, tmp_path)
        scan(page)
        assert models.CredentialAccessLog.objects.filter(source="customer").count() == 1
        # Opened in this one answer: a reload shows it shut, and the code still holds.
        page.reload()
        expect(page.locator("[data-delivery-masked]")).to_be_visible()
        expect(page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True)).to_be_visible()
        assert "delivered-secret" not in page.content()
        denied = context.request.post(reveal, data={})
        assert denied.status == 403
        assert "no-store" in denied.headers["cache-control"]
        assert denied.headers["content-encoding"] == "identity"
    finally:
        context.close()


def still_confirmed(monkeypatch):
    """The ten minutes after a right code."""
    monkeypatch.setattr("apps.orders.proof.is_confirmed", lambda **_: True)
    until = timezone.now() + timedelta(minutes=10)
    monkeypatch.setattr("apps.orders.proof.confirmed_until", lambda **_: until)


def test_the_page_that_shows_a_delivery_still_signs_the_customer_out(
    browser, https_server, buyer, plan, operator, monkeypatch
):
    """Under no-referrer every form on the page posted Origin: null, and got a 403."""
    order, _ = delivered(buyer, plan, operator)
    still_confirmed(monkeypatch)
    context, _ = customer_context(browser, https_server, buyer, 1440)
    page = context.new_page()
    try:
        page.goto(https_server + reverse("order-detail", args=[order.order_number]))
        page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True).click()
        expect(page.locator("[data-customer-delivery]")).to_contain_text("delivered-secret")
        page.get_by_role("button", name="خروج از حساب", exact=True).click()
        with page.expect_navigation() as left:
            page.get_by_role("button", name="بله، خروج از حساب").click()
        assert left.value.status == 200
        page.goto(https_server + reverse("account"))
        assert reverse("login") in page.url
    finally:
        context.close()


def test_a_lost_answer_to_the_code_is_never_posted_again(
    browser, https_server, buyer, plan, operator, mailoutbox
):
    """The server used the code, then the connection dropped: the page asks what it now holds."""
    order, _ = delivered(buyer, plan, operator)
    context, _ = customer_context(browser, https_server, buyer, 390)
    page = context.new_page()
    detail = https_server + reverse("order-detail", args=[order.order_number])
    confirm = reverse("order-delivery-confirm", args=[order.order_number])
    posts = []
    page.on(
        "request",
        lambda request: (
            posts.append(request.url)
            if request.method == "POST" and confirm in request.url
            else None
        ),
    )

    def answer_lost(route):
        route.fetch()
        route.abort()

    try:
        page.goto(detail)
        page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        # The waiting line is a status too; the code is out once the button can be pressed again.
        expect(page.locator("#delivery-step [data-notice=success]")).to_be_visible()
        page.route(f"**{confirm}*", answer_lost)
        page.locator("#order-delivery .otp__cell").first.focus()
        page.keyboard.type(code_from_mail())
        expect(page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True)).to_be_visible()
        assert len(posts) == 1, posts
    finally:
        context.close()


def test_without_javascript_the_code_still_posts_and_the_page_loads(
    browser, https_server, buyer, plan, operator, mailoutbox
):
    order, _ = delivered(buyer, plan, operator)
    client = Client()
    client.force_login(buyer)
    context = browser.new_context(java_script_enabled=False, ignore_https_errors=True)
    context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.session.session_key,
                "url": https_server,
            }
        ]
    )
    page = context.new_page()
    detail = https_server + reverse("order-detail", args=[order.order_number])
    try:
        page.goto(detail)
        with page.expect_navigation():
            page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        assert page.url == detail + "#order-delivery"
        expect(page.locator("#order-delivery [role=status]")).to_contain_text("کد را به ایمیل")
        assert len(mailoutbox) == 1
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
def test_code_email_preview_uses_the_rtl_template(browser, https_server, width, tmp_path, settings):
    settings.DEBUG = True
    context = browser.new_context(
        viewport={"width": width, "height": 1000}, ignore_https_errors=True
    )
    page = context.new_page()
    url = https_server + "/dev/emails/delivery_code/"
    try:
        page.goto(url)
        expect(
            page.get_by_role("heading", name="کد نمایش اطلاعات تحویل", exact=True)
        ).to_be_visible()
        expect(page.locator("body")).to_contain_text("539271")
        assert page.locator("html").get_attribute("dir") == "rtl"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.screenshot(path=str(tmp_path / f"email-{width}.png"), full_page=True)
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("state", ["unavailable", "deleted", "unreadable", "recovery", "long"])
def test_customer_delivery_states_fit_and_do_not_leak(
    browser, https_server, buyer, plan, operator, width, state, tmp_path, settings, mailoutbox
):
    order, item = delivered(buyer, plan, operator)
    context, session = customer_context(browser, https_server, buyer, width)
    page = context.new_page()
    detail = https_server + reverse("order-detail", args=[order.order_number])
    if state == "recovery":
        models.Order.objects.filter(pk=order.pk).update(placement_email="")
    else:
        verified(order, buyer, session)
    if state == "unavailable":
        models.OrderItem.objects.filter(pk=item.pk).update(
            status="CANCELLED", cancel_reason="warranty_refund"
        )
    elif state == "deleted":
        models.Delivery.objects.filter(order_item=item).delete()
    elif state == "unreadable":
        settings.FIELD_ENCRYPTION_KEY = ""
    elif state == "long":
        field = models.DeliveryField.objects.get(delivery__order_item=item)
        field.title = "عنوان بسیار طولانی برای اطلاعات حساب تحویل‌شده " * 2
        field.value = "long-secret-" * 100
        field.save()
    try:
        page.goto(detail)
        if state in ("unreadable", "long"):
            page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True).click()
            landmark = (
                "[data-customer-delivery]" if state == "long" else "[data-delivery-unreadable]"
            )
        else:
            landmark = f"[data-delivery-{state}]"
        expect(page.locator(landmark)).to_be_visible()
        capture(page, page.url, landmark, state, width, tmp_path)
        assert page.url.split("#")[0] == detail
        scan(page)
        assert "delivered-secret" not in page.content()
        if state == "unavailable":
            expect(
                page.get_by_role("button", name="نمایش اطلاعات تحویل", exact=True)
            ).to_have_count(0)
    finally:
        context.close()


def test_the_emailed_button_fills_the_code_in_and_leaves_it_out_of_the_address(
    browser, https_server, buyer, plan, operator, mailoutbox
):
    """The code rides after '#', which the browser never sends; the page fills it in once."""
    order, _ = delivered(buyer, plan, operator)
    context, _ = customer_context(browser, https_server, buyer, 390)
    page = context.new_page()
    detail = https_server + reverse("order-detail", args=[order.order_number])
    seen = []
    page.on("request", lambda request: seen.append(request.url))
    try:
        page.goto(detail)
        page.get_by_role("button", name="فرستادن کد به ایمیل").click()
        # The waiting line is a status too; the code is out once the button can be pressed again.
        expect(page.locator("#delivery-step [data-notice=success]")).to_be_visible()
        code = code_from_mail()
        # The email's button opens a fresh page, as a tap in the mail app does.
        opened = context.new_page()
        opened.on("request", lambda request: seen.append(request.url))
        opened.goto(detail + "#code=" + code)
        expect(opened.locator("[data-customer-delivery]")).to_contain_text("delivered-secret")
        assert "#code=" not in opened.url
        assert not [url for url in seen if code in url]
    finally:
        context.close()
