"""What is said back to a customer: the answer to a rejected request, and what was wrong with
the details they gave."""

from datetime import timedelta

import pytest
import time_machine
from django.core.exceptions import ValidationError
from django.db import connection
from django.utils import timezone

from apps.orders import services
from apps.orders.models import ClaimDetail, OrderItem
from apps.orders.tests.test_input_clock import MONDAY, act, event_id, purchase
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_replacement import ANSWER, claim, delivered, reject, replace

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("many_orders")]
WORDS = "رمز را که می‌زنم وارد نمی‌شود."


def ask(item, buyer, **changes):
    return services.open_customer_claim(
        order_id=item.order_id,
        item_id=item.pk,
        actor=buyer,
        expected_event_id=changes.pop("expected", event_id(item)),
        reason=changes.pop("reason", "other"),
        detail=changes.pop("detail", WORDS),
        telegram=changes.pop("telegram", "buyer_tg"),
    )


@pytest.mark.parametrize("filed_by", ["customer", "operator"])
def test_the_answer_is_kept_encrypted_on_its_own_request(buyer, plan, operator, filed_by):
    _, item = delivered(buyer, plan, operator)
    first = ask(item, buyer) if filed_by == "customer" else claim(item, operator)
    opened = first.events.latest("pk")
    reject(item, operator)
    kept = ClaimDetail.objects.get()
    assert kept.event_id == opened.pk and kept.answer == ANSWER
    assert (kept.text, kept.telegram) == (
        (WORDS, "buyer_tg") if filed_by == "customer" else (None, "")
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT answer FROM orders_claimdetail")
        assert ANSWER not in cursor.fetchone()[0]


def test_a_rejection_without_a_private_note_is_never_read_as_a_replacement(buyer, plan, operator):
    _, item = delivered(buyer, plan, operator)
    claim(item, operator)
    reject(item, operator, note="  ")
    assert item.events.latest("pk").note == services.NO_PRIVATE_NOTE
    # The refund reads an answer with no note as a new account handed over.
    claim(item, operator)
    item.refresh_from_db()
    assert services.refund_amount(item, "warranty_refund") == item.paid_amount
    # And the other way round: an answer with a new account carries none.
    replace(item, operator)
    assert item.events.latest("pk").note == ""


def test_the_words_of_one_request_are_never_opened_as_anothers(buyer, plan, operator):
    _, item = delivered(buyer, plan, operator)
    first = ask(item, buyer, detail="اولی").events.latest("pk").pk
    reject(item, operator)
    second = ask(item, buyer, detail="دومی").events.latest("pk").pk

    def words(claim_id, item_id=item.pk):
        return services.reveal_claim_detail(
            order_id=item.order_id, item_id=item_id, actor=operator, ip=None, claim_id=claim_id
        )

    assert (words(first), words(second)) == ("اولی", "دومی")
    assert words(second + 1) == "" and words(first, item.pk + 1) == ""


@pytest.mark.parametrize(
    "changed", [{"detail": "چیز دیگری"}, {"telegram": "someone"}, {"reason": "details_failed"}]
)
def test_other_words_for_an_open_request_are_refused_not_lost(buyer, plan, operator, changed):
    _, item = delivered(buyer, plan, operator)
    page = event_id(item)
    ask(item, buyer, expected=page)
    ask(item, buyer, expected=page, detail=f" {WORDS}\r\n", telegram="@buyer_tg")
    with pytest.raises(ValidationError) as refused:
        ask(item, buyer, expected=page, **changed)
    assert refused.value.code == "already_open"
    assert item.events.filter(to_status="REPLACEMENT_REQUESTED").count() == 1


def test_retention_forgets_the_answer_and_names_it(buyer, plan, operator):
    _, item = delivered(buyer, plan, operator)
    claim(item, operator)
    reject(item, operator)
    services.delete_expired_details(today=timezone.localdate() + timedelta(days=120))
    assert not ClaimDetail.objects.exists()
    assert "پاسخ درخواست تعویض" in item.events.latest("pk").note


QUESTION = "این جیمیل پیدا نشد."


def test_the_question_lives_as_long_as_the_wait(buyer, plan, operator):
    _, item = purchase(buyer, plan, operator, telegram=False, kind="email", at=MONDAY)
    page = event_id(item)
    act(services.request_input, item, operator, question=f" {QUESTION} ", expected_event_id=page)
    item.refresh_from_db()
    assert item.input_question == QUESTION
    # The same press twice is one question; another text is not quietly dropped.
    act(services.request_input, item, operator, question=QUESTION, expected_event_id=page)
    with pytest.raises(ValidationError):
        act(services.request_input, item, operator, question="دیگر", expected_event_id=page)
    act(services.submit_customer_input, item, buyer, customer_input="new@example.test")
    item.refresh_from_db()
    assert item.input_question == "" and item.customer_input == "new@example.test"
    with pytest.raises(ValidationError):
        act(services.request_input, item, operator, question="ا" * 301)


def test_the_operator_saves_the_email_a_chat_brought(buyer, plan, operator):
    _, item = purchase(buyer, plan, operator, telegram=False, kind="email", at=MONDAY)
    act(services.request_input, item, operator, question=QUESTION)
    page = event_id(item)
    with pytest.raises(ValidationError) as refused:
        act(services.resume_input, item, operator, corrected="not an email")
    assert refused.value.code == "corrected"
    item.refresh_from_db()
    assert item.status == OrderItem.Status.AWAITING_INPUT
    act(services.resume_input, item, operator, corrected=" New@Example.TEST ")
    item.refresh_from_db()
    assert item.status == OrderItem.Status.QUEUED and item.input_question == ""
    assert item.customer_input == "New@example.test"
    # Nothing typed leaves what the customer gave.
    act(services.request_input, item, operator)
    act(services.resume_input, item, operator)
    item.refresh_from_db()
    assert item.customer_input == "New@example.test" and page != event_id(item)


def test_a_product_settled_in_the_chat_never_stores_what_is_typed(buyer, plan, operator):
    """Telegram-only details may be a password, which the panel never stores."""
    _, item = purchase(buyer, plan, operator, telegram=True, at=MONDAY)
    act(services.receive_input, item, operator)
    act(services.request_input, item, operator)
    with pytest.raises(ValidationError) as refused:
        act(services.resume_input, item, operator, corrected="hunter2")
    assert refused.value.code == "corrected"
    item.refresh_from_db()
    assert item.customer_input == "" and item.status == OrderItem.Status.AWAITING_INPUT


def test_details_sent_from_a_second_tab_are_said_to_be_dropped(buyer, plan, operator):
    _, item = purchase(buyer, plan, operator, telegram=False, kind="email", at=MONDAY)
    act(services.request_input, item, operator, question="این جیمیل پیدا نشد.")
    asked = event_id(item)

    def send(value):
        return services.submit_customer_input(
            order_id=item.order_id,
            item_id=item.pk,
            actor=buyer,
            expected_event_id=asked,
            customer_input=value,
        )

    send("first@gmail.com")
    send(" first@GMAIL.com ")
    with pytest.raises(ValidationError, match="متن جدید ذخیره نشد"):
        send("second@gmail.com")
    item.refresh_from_db()
    assert item.customer_input.lower() == "first@gmail.com"


def test_a_second_correction_by_the_operator_is_said_to_be_dropped(buyer, plan, operator):
    _, item = purchase(buyer, plan, operator, telegram=False, kind="email", at=MONDAY)
    act(services.request_input, item, operator, question="این جیمیل پیدا نشد.")
    asked = event_id(item)

    def save(value):
        return services.resume_input(
            order_id=item.order_id,
            item_id=item.pk,
            actor=operator,
            expected_event_id=asked,
            corrected=value,
        )

    save("one@gmail.com")
    save("one@gmail.com")
    with pytest.raises(ValidationError, match="مقدار جدید ذخیره نشد"):
        save("two@gmail.com")
    item.refresh_from_db()
    assert item.customer_input == "one@gmail.com"


def test_retention_finds_a_question_on_an_item_that_never_held_details(buyer, plan, operator):
    _, item = purchase(buyer, plan, operator, telegram=True, at=MONDAY)
    act(services.receive_input, item, operator)
    act(services.request_input, item, operator, question="ایمیل x@gmail.com وارد نشد.")
    act(
        services.cancel_paid_item,
        item,
        operator,
        reason="supply_failure",
        note="ناموجود",
    )
    services.delete_expired_details(timezone.localdate() + timedelta(days=29))
    assert OrderItem.objects.get(pk=item.pk).input_question
    services.delete_expired_details(timezone.localdate() + timedelta(days=30))
    assert OrderItem.objects.get(pk=item.pk).input_question == ""


def test_an_answer_given_after_the_details_are_gone_has_thirty_days_of_its_own(
    buyer, plan, operator
):
    _, item = delivered(buyer, plan, operator)
    due = services.details_deadline(item)
    services.delete_expired_details(due)
    with time_machine.travel(timezone.now() + (due - timezone.localdate())):
        claim(item, operator)
        reject(item, operator)
        services.delete_expired_details(due + timedelta(days=29))
        assert ClaimDetail.objects.get().answer == ANSWER
        services.delete_expired_details(due + timedelta(days=30))
        assert not ClaimDetail.objects.exists()
