import uuid

import pytest
from django.urls import reverse

from apps.accounts.models import User
from apps.cart.models import Cart, CartItem
from apps.catalog.models import Plan, Product
from apps.cms.models import Page
from apps.core import sms
from apps.core.support import details
from apps.orders import holiday
from apps.orders.models import DiscountCode, Order
from apps.orders.tests.test_input_clock import operator as operator
from apps.payments.services import quote_checkout

pytestmark = pytest.mark.django_db


@pytest.fixture
def cart(buyer, plan):
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    return cart


@pytest.mark.parametrize("state", ["published", "private", "missing"])
def test_checkout_terms_link_follows_publication_without_consent(client, buyer, cart, state):
    Page.objects.filter(slug="terms").delete()
    if state != "missing":
        Page.objects.create(
            slug="terms",
            title="قوانین خرید",
            body="توضیحات هر محصول را پیش از خرید بخوانید.",
            description="شرایط خرید از PremShop",
            is_published=state == "published",
        )
    client.force_login(buyer)
    response = client.get(reverse("checkout"))
    body = response.content.decode()
    summary = body.split('<aside class="cart-summary"', 1)[1].split("</aside>", 1)[0]
    assert (f'href="{reverse("cms:terms")}"' in summary) == (state == "published")
    assert 'type="checkbox"' not in summary
    assert "activation_consent" not in response.context["form"].fields


def test_checkout_does_not_display_an_activation_acknowledgement(client, buyer, cart):
    client.force_login(buyer)
    response = client.get(reverse("checkout"))
    assert "activation_consent" not in response.context["form"].fields
    assert "درخواست می‌کنم فعال‌سازی" not in response.content.decode()
    assert 'type="checkbox"' not in response.content.decode()


@pytest.mark.parametrize("obsolete_field", [False, True])
def test_checkout_without_consent_never_records_acceptance(client, buyer, cart, obsolete_field):
    client.force_login(buyer)
    quote = quote_checkout(user=buyer)
    data = {"action": "checkout", "quote": quote.token, "checkout_id": uuid.uuid4()}
    if obsolete_field:
        data["activation_consent"] = "on"
    response = client.post(reverse("checkout"), data)
    assert response.status_code == 302
    order = Order.objects.get()
    assert order.consent_text == ""
    assert order.consent_version == ""
    assert order.consent_accepted_at is None
    assert not cart.items.exists()


def test_review_anchors_each_product_with_its_logo_total_and_facts(client, buyer, plan, cart):
    Plan.objects.filter(pk=plan.pk).update(max_quantity=3)
    cart.items.update(quantity=2)
    client.force_login(buyer)
    body = client.get(reverse("checkout")).content.decode()
    item = body.split('class="checkout-item"', 1)[1].split("</article>", 1)[0]
    assert "checkout-preview__art" in item
    assert "۴۰۰,۰۰۰" in item and "هرکدام" in item and "تعداد: ۲" in item
    assert 'class="checkout-item__facts"' in item and "v-icon" in item
    assert "قیمت واحد" not in item


def test_guest_checkout_has_inline_code_and_html_fallback(client):
    response = client.get(reverse("checkout"))
    assert response.status_code == 200
    body = response.content.decode()
    assert reverse("login-code") in body and reverse("login-code-verify") in body
    assert "برای ثبت سفارش وارد شوید" in body
    assert 'name="next" value="/checkout/"' in body
    assert "no-store" in response.headers["Cache-Control"]
    assert client.post(reverse("checkout"), {"action": "checkout"}).status_code == 302


@pytest.mark.parametrize("signed_in", [False, True])
def test_holiday_checkout_explains_the_hold_before_showing_any_form(
    client, buyer, operator, signed_in
):
    if signed_in:
        client.force_login(buyer)
    holiday.start(actor=operator, expected_latest=None)
    response = client.get(reverse("checkout"))
    assert response.status_code == 200
    body = response.content.decode()
    assert "تا پایان تعطیلی سفارش جدید نمی‌گیریم" in body
    assert "در سبد خریدتان می‌مانند" not in body
    assert 'href="/cart/">بازگشت به سبد خرید</a>' in body
    assert "checkout-form" not in body and "data-checkout-login" not in body


def test_checkout_opened_before_a_holiday_keeps_its_cart_and_can_be_retried(
    client, buyer, plan, cart, operator
):
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=1)
    client.force_login(buyer)
    url = reverse("checkout")
    quote = client.get(url).context["quote"]
    submission = {"action": "checkout", "quote": quote.token, "checkout_id": uuid.uuid4()}
    holiday_record = holiday.start(actor=operator, expected_latest=None)
    response = client.post(url, submission)
    assert response.status_code == 409
    assert (
        "تا پایان تعطیلی سفارش جدید نمی‌گیریم و سبد خریدتان تا آن زمان حفظ می‌شود."
        in response.content.decode()
    )
    assert cart.items.filter(plan=plan, quantity=1).exists() and not Order.objects.exists()
    assert Plan.objects.get(pk=plan.pk).stock_quantity == 1

    holiday.end(actor=operator, expected_open=holiday_record.pk)
    placed = client.post(url, submission)
    assert placed.status_code == 302
    holiday.start(actor=operator, expected_latest=holiday_record.pk)
    retry = client.post(url, submission)
    assert retry.status_code == 302 and retry.url == placed.url
    assert Order.objects.count() == 1
    assert Plan.objects.get(pk=plan.pk).stock_quantity == 0
    closed = client.get(url).content.decode()
    assert placed.url in closed and "در سبد خریدتان می‌مانند" not in closed


@pytest.mark.parametrize(
    ("code", "label"),
    [
        ("none", "ندارد"),
        ("days_7", "تا ۷ روز پس از تحویل"),
        ("days_25", "تا ۲۵ روز پس از تحویل"),
        ("full_period", "تا پایان دوره"),
    ],
)
def test_checkout_shows_persian_warranty_labels_and_preserves_snapshot_code(
    client, buyer, plan, cart, code, label
):
    Product.objects.filter(pk=plan.product_id).update(warranty=code)
    client.force_login(buyer)
    response = client.get(reverse("checkout"))
    body = response.content.decode()
    assert f"گارانتی: {label}" in body
    assert f"ضمانت: {code}" not in body
    assert response.context["quote"].purchase.lines[0].snapshot["warranty"] == code


def test_inline_code_request_preserves_safe_next_and_returns_json(client):
    response = client.post(
        reverse("login-code"),
        {
            "phone": "09123334455",
            "next": "/checkout/",
        },
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 200 and response.json()["ok"] is True
    assert response.json()["expires_in"] > 0
    assert client.session["accounts.pending_next"] == reverse("checkout")
    assert len(sms.outbox) == 1
    bad = client.post(reverse("login-code"), {"phone": "wrong"}, HTTP_ACCEPT="application/json")
    assert bad.status_code == 400 and bad.json()["ok"] is False
    verify = client.post(
        reverse("login-code-verify"), {"code": "000000"}, HTTP_ACCEPT="application/json"
    )
    assert verify.json()["ok"] is False


def test_review_and_confirmation_use_server_totals_without_consent(client, buyer, plan, cart):
    client.force_login(buyer)
    response = client.get(reverse("checkout"))
    assert response.status_code == 200
    assert "۲۰۰,۰۰۰" in response.content.decode()
    assert "activation_consent" not in response.context["form"].fields
    quote = response.context["quote"]
    response = client.post(
        reverse("checkout"),
        {
            "action": "checkout",
            "quote": quote.token,
            "checkout_id": uuid.uuid4(),
            "total_amount": "1",
        },
    )
    order = Order.objects.get()
    assert response.status_code == 302
    assert response.url == reverse("order-detail", args=[order.order_number])
    assert order.total_amount == 200000 and not cart.items.exists()
    detail = client.get(response.url)
    assert detail.status_code == 200 and "در انتظار پرداخت" in detail.content.decode()
    client.force_login(User.objects.create_user("outsider@example.test"))
    assert client.get(response.url).status_code == 404


def test_stale_summary_requires_new_explicit_submission(client, buyer, plan, cart):
    client.force_login(buyer)
    accepted = quote_checkout(user=buyer)
    Plan.objects.filter(pk=plan.pk).update(sale_price=250000)
    response = client.post(
        reverse("checkout"),
        {
            "action": "checkout",
            "quote": accepted.token,
            "checkout_id": uuid.uuid4(),
        },
    )
    assert response.status_code == 409
    assert "۲۵۰,۰۰۰" in response.content.decode()
    assert "activation_consent" not in response.context["form"].fields
    assert response.context["quote"].token != accepted.token
    assert cart.items.exists() and not Order.objects.exists()


def test_invalid_discount_is_visible_and_does_not_enable_undiscounted_purchase(client, buyer, cart):
    client.force_login(buyer)
    response = client.post(
        reverse("checkout"), {"action": "review", "discount_code": "WRONG"}, follow=True
    )
    assert response.redirect_chain == [(reverse("checkout"), 302)]
    assert "این کد تخفیف درست نیست" in response.content.decode()
    assert "هنوز ثبت نشده" not in response.content.decode()
    assert response.context["quote"] is None
    assert 'name="action" value="checkout"' not in response.content.decode()
    assert cart.items.exists() and not Order.objects.exists()


def test_signed_in_checkout_carries_no_recheck_filler(client, buyer, cart):
    client.force_login(buyer)
    assert "قیمت و موجودی" not in client.get(reverse("checkout")).content.decode()


@pytest.mark.parametrize("kind,word", [("email", "ایمیل"), ("username", "نام کاربری")])
def test_activation_input_warns_it_cannot_change_after_the_order(
    client, buyer, plan, cart, kind, word
):
    Plan.objects.filter(pk=plan.pk).update(
        input_type=kind, requires_customer_input=True, max_quantity=1
    )
    client.force_login(buyer)
    body = client.get(reverse("checkout")).content.decode()
    hint = f"id_customer_input_{plan.pk}_helptext"
    assert (
        f'<p class="field__hint" id="{hint}">امکان تغییر {word} پس از ثبت سفارش وجود ندارد' in body
    )
    assert f'aria-describedby="customer_input_{plan.pk}_product {hint}"' in body


def test_input_errors_preserve_cart_without_echoing_input_in_errors(client, buyer, plan, cart):
    Plan.objects.filter(pk=plan.pk).update(
        input_type="email", requires_customer_input=True, max_quantity=1
    )
    client.force_login(buyer)
    accepted = quote_checkout(user=buyer)
    response = client.post(
        reverse("checkout"),
        {
            "action": "checkout",
            "quote": accepted.token,
            "checkout_id": uuid.uuid4(),
            f"customer_input_{plan.pk}": "invalid-private-input",
        },
    )
    assert response.status_code == 400
    assert "ایمیل اکانت را کامل و به شکل name@example.com وارد کنید" in response.content.decode()
    assert "invalid-private-input" not in str(response.context["error"])
    assert cart.items.exists() and not Order.objects.exists()


def test_input_errors_identify_only_the_invalid_product_and_email(client, buyer, plan, cart):
    Plan.objects.filter(pk=plan.pk).update(
        input_type="email", requires_customer_input=True, max_quantity=1
    )
    other = Plan.objects.create(
        product=plan.product,
        title="پلن دوم",
        sale_price=100000,
        cost_price=50000,
        input_type="email",
        telegram_required=False,
    )
    CartItem.objects.create(cart=cart, plan=other)
    client.force_login(buyer)
    accepted = quote_checkout(user=buyer)
    response = client.post(
        reverse("checkout"),
        {
            "action": "checkout",
            "quote": accepted.token,
            "checkout_id": uuid.uuid4(),
            "email": "not-an-address",
            f"customer_input_{plan.pk}": "valid@example.test",
            f"customer_input_{other.pk}": "invalid-private-input",
        },
    )
    assert response.status_code == 400
    form = response.context["form"]
    valid = form[f"customer_input_{plan.pk}"]
    invalid = form[f"customer_input_{other.pk}"]
    assert not valid.errors and 'aria-invalid="true"' not in str(valid)
    assert invalid.errors and 'aria-invalid="true"' in str(invalid)
    assert f"{invalid.auto_id}_error" in str(invalid)
    assert form["email"].errors and 'aria-invalid="true"' in str(form["email"])
    assert valid.value() == "valid@example.test" and "activation_consent" not in form.fields
    assert "invalid-private-input" not in str(invalid.errors)
    assert not Order.objects.exists() and cart.items.count() == 2


def test_discount_actions_say_apply_or_remove_and_show_the_result(client, buyer, cart):
    DiscountCode.objects.create(code="SAVE", kind="fixed", value=10000)
    client.force_login(buyer)
    body = client.get(reverse("checkout")).content.decode()
    assert "اعمال کد تخفیف" in body
    assert "به‌روزرسانی خلاصه" not in body
    response = client.post(
        reverse("checkout"), {"action": "apply_discount", "discount_code": "SAVE"}, follow=True
    )
    assert response.status_code == 200 and response.context["quote"].purchase.total == 190000
    assert "حذف کد تخفیف" in response.content.decode()
    assert "کد تخفیف اعمال شد. مبلغ نهایی سفارش ۱۹۰,۰۰۰ تومان است." in response.content.decode()
    # Enter in a field asks for the page again; it does not place the order.
    response = client.post(
        reverse("checkout"), {"action": "review", "email": "typed@gmail.com"}, follow=True
    )
    assert "سفارشتان هنوز ثبت نشده است." in response.content.decode()
    response = client.post(
        reverse("checkout"), {"action": "remove_discount", "discount_code": "SAVE"}, follow=True
    )
    assert "کد تخفیف حذف شد. مبلغ نهایی سفارش ۲۰۰,۰۰۰ تومان است." in response.content.decode()
    assert response.status_code == 200 and response.context["quote"].purchase.total == 200000
    assert response.context["form"]["discount_code"].value() == ""
    assert "activation_consent" not in response.context["form"].fields
    assert cart.items.exists() and not Order.objects.exists()


def test_correct_code_for_deactivated_account_preserves_guest_cart_and_does_not_sign_in(
    client, buyer, plan, cart, monkeypatch
):
    monkeypatch.setattr("apps.accounts.otp.secrets.randbelow", lambda limit: 123456)
    User.objects.filter(pk=buyer.pk).update(phone="09123334466")
    client.post(reverse("cart-add"), {"plan": plan.pk})
    guest = Cart.objects.get(user__isnull=True)
    response = client.post(
        reverse("login-code"),
        {
            "phone": "09123334466",
            "next": reverse("checkout"),
        },
        HTTP_ACCEPT="application/json",
    )
    assert response.json()["ok"] is True
    User.objects.filter(pk=buyer.pk).update(is_active=False)
    for _ in range(2):
        refused = client.post(
            reverse("login-code-verify"), {"code": "123456"}, HTTP_ACCEPT="application/json"
        )
        assert refused.json()["ok"] is False
        assert "_auth_user_id" not in client.session
    assert Cart.objects.filter(pk=guest.pk, user__isnull=True).exists()
    assert guest.items.get().quantity == cart.items.get().quantity == 1
    assert User.objects.count() == 1 and len(sms.outbox) == 1


def test_invalid_discount_keeps_activation_fields_visible_without_an_accepted_quote(
    client, buyer, plan, cart
):
    Plan.objects.filter(pk=plan.pk).update(
        input_type="email", requires_customer_input=True, max_quantity=1
    )
    client.force_login(buyer)
    name = f"customer_input_{plan.pk}"
    response = client.post(
        reverse("checkout"),
        {
            "action": "apply_discount",
            "discount_code": "WRONG",
            name: "target@example.test",
        },
    )
    assert response.status_code == 400 and response.context["quote"] is None
    assert response.context["form"][name].value() == "target@example.test"
    assert 'name="action" value="checkout"' not in response.content.decode()
    assert cart.items.exists() and not Order.objects.exists()


def test_checkout_prints_custom_delivery_once_and_hides_inapplicable_notes(
    client, buyer, plan, cart
):
    note = "تحویل پس از هماهنگی با مشتری"
    Product.objects.filter(pk=plan.product_id).update(
        delivery_note=note, usage_notes="موضوعیت ندارد."
    )
    client.force_login(buyer)
    response = client.get(reverse("checkout"))
    body = response.content.decode()
    assert body.count(note) == 1
    assert "موضوعیت ندارد" not in body and "<summary>نکات استفاده</summary>" not in body
    snapshot = response.context["quote"].purchase.lines[0].snapshot
    # Kept as shown: the order's own page and its email print the note that was kept.
    assert snapshot["delivery_note"] == note and snapshot["usage_notes"] == ""


def test_unpaid_order_message_explains_the_block_without_a_false_action(client, buyer, plan, cart):
    from apps.orders.services import OrderLine, UnpaidOrderExists, place_order

    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    client.force_login(buyer)
    response = client.get(reverse("checkout"))
    explanation = "اول سفارش فعلی را پرداخت یا لغو کنید."
    assert explanation in response.content.decode()
    assert "منتظر تأیید پرداخت بمانید." in response.content.decode()
    assert reverse("order-detail", args=[order.order_number]) in response.content.decode()
    kept = "سبد خریدتان تا آن زمان حفظ می‌شود."
    assert kept in response.content.decode()
    # Placing an order empties the cart: there is nothing left to keep.
    cart.items.all().delete()
    emptied = client.get(reverse("checkout")).content.decode()
    assert explanation in emptied and kept not in emptied
    with pytest.raises(UnpaidOrderExists) as caught:
        quote_checkout(user=buyer)
    assert explanation in caught.value.messages[0]


def test_checkout_explains_that_payment_is_not_taken_at_order_creation(client, buyer, plan, cart):
    client.force_login(buyer)
    response = client.get(reverse("checkout"))
    assert "در این مرحله چیزی پرداخت نمی‌کنید." in response.content.decode()
    assert "۲۴ ساعت" in response.content.decode()
    assert f"{details()['hours_range']} تحویل می‌دهیم." in response.content.decode()


def test_a_placed_order_is_greeted_on_its_own_page(client, buyer, cart):
    client.force_login(buyer)
    quote = quote_checkout(user=buyer)
    data = {"action": "checkout", "quote": quote.token, "checkout_id": uuid.uuid4()}
    page = client.post(reverse("checkout"), data, follow=True).content.decode()
    assert 'data-notice="success" role="status"' in page
    assert "<span data-notice-body>سفارشتان ثبت شد.</span>" in page


def test_applying_a_code_redirects_so_back_lands_on_a_page_and_placing_still_works(
    client, buyer, cart
):
    DiscountCode.objects.create(code="SAVE", kind="fixed", value=10000)
    client.force_login(buyer)
    response = client.post(
        reverse("checkout"), {"action": "apply_discount", "discount_code": "save"}
    )
    assert response.status_code == 302 and response.url == reverse("checkout")
    page = client.get(response.url)
    quote = page.context["quote"]
    assert quote.purchase.total == 190000
    assert page.context["form"]["discount_code"].value() == "save"
    response = client.post(
        reverse("checkout"),
        {
            "action": "checkout",
            "quote": quote.token,
            "checkout_id": page.context["form"]["checkout_id"].value(),
            "discount_code": "save",
        },
    )
    order = Order.objects.get()
    assert response.status_code == 302 and order.total_amount == 190000
    assert order.discount_code.code == "SAVE"
    # Removing redirects too, and the code is gone from the next page.
    response = client.post(reverse("checkout"), {"action": "remove_discount"})
    assert response.status_code == 302
    assert client.get(reverse("checkout")).context["form"]["discount_code"].value() == ""


@pytest.mark.parametrize("typed", ["\u200fSAVE1", "save۱ "])
def test_a_code_the_page_accepted_places_the_order_as_it_was_typed(client, buyer, cart, typed):
    DiscountCode.objects.create(code="SAVE1", kind="fixed", value=10000)
    client.force_login(buyer)
    client.post(reverse("checkout"), {"action": "apply_discount", "discount_code": typed})
    page = client.get(reverse("checkout"))
    data = {
        "action": "checkout",
        "quote": page.context["quote"].token,
        "checkout_id": page.context["form"]["checkout_id"].value(),
        "discount_code": typed,
    }
    assert client.post(reverse("checkout"), data).status_code == 302
    assert Order.objects.get().discount_code.code == "SAVE1"


def test_a_typed_but_unapplied_code_is_named_not_blamed_on_the_cart(client, buyer, cart):
    DiscountCode.objects.create(code="SAVE", kind="percent", value=10)
    client.force_login(buyer)
    quote = client.get(reverse("checkout")).context["quote"]
    data = {"action": "checkout", "quote": quote.token, "checkout_id": uuid.uuid4()}
    response = client.post(reverse("checkout"), {**data, "discount_code": "SAVE"})
    body = response.content.decode()
    assert response.status_code == 409 and not Order.objects.exists()
    assert "با تغییر کد تخفیف، مبلغ نهایی عوض شد." in body
    assert "اطلاعات سبد خرید تغییر کرده است" not in body
    assert response.context["quote"].purchase.total == 180000
    response = client.post(reverse("checkout"), {**data, "discount_code": "WRONG99"})
    body = response.content.decode()
    assert response.status_code == 400 and not Order.objects.exists()
    assert "این کد تخفیف درست نیست." in body
    assert "اطلاعات سبد خرید تغییر کرده است" not in body and "هنوز ثبت نشده" not in body


def test_blank_activation_fields_are_named_beside_each_field_not_above(client, buyer, plan, cart):
    Plan.objects.filter(pk=plan.pk).update(
        input_type="email", requires_customer_input=True, max_quantity=1
    )
    client.force_login(buyer)
    accepted = quote_checkout(user=buyer)
    response = client.post(
        reverse("checkout"),
        {
            "action": "checkout",
            "quote": accepted.token,
            "checkout_id": uuid.uuid4(),
            f"customer_input_{plan.pk}": "",
        },
    )
    assert response.status_code == 400
    assert response.context["form"][f"customer_input_{plan.pk}"].errors
    assert response.context["error"] == ""
    assert not Order.objects.exists()


def test_a_sold_out_line_is_to_be_removed_not_reduced(client, buyer, plan, cart):
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=0)
    client.force_login(buyer)
    body = client.get(reverse("checkout")).content.decode()
    assert "فعلاً موجود نیست. برای ادامه‌ی خرید، آن را از سبد خرید حذف کنید." in body
    assert f"«{plan.title}، \u2068{plan.product}\u2069»" in body
    assert "کمتر کنید" not in body


def test_a_signed_in_empty_cart_offers_the_products_not_a_retry(client, buyer):
    client.force_login(buyer)
    body = client.get(reverse("checkout")).content.decode()
    assert "سبد خرید شما خالی است" in body and "دیدن سرویس‌ها" in body
    assert "تلاش دوباره" not in body and "سبد خرید را بررسی کنید" not in body


@pytest.mark.parametrize("kind,hint", [("email", True), ("username", False)])
def test_only_an_email_activation_field_asks_for_the_email_keyboard(
    client, buyer, plan, cart, kind, hint
):
    Plan.objects.filter(pk=plan.pk).update(
        input_type=kind, requires_customer_input=True, max_quantity=1
    )
    client.force_login(buyer)
    field = str(client.get(reverse("checkout")).context["form"][f"customer_input_{plan.pk}"])
    assert ('data-format="email"' in field) is hint
