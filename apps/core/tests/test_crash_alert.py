"""A crash reaches the operator, and nothing a customer typed goes with it."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest
from django.test import Client
from django.urls import path

from apps.core import crash_alert, tasks
from apps.core.telegram import TelegramError
from config import urls as shop

TYPED = "hunter2-9f3a"
AT = datetime(2027, 1, 1, 19, 30, tzinfo=UTC)


def broken(request: HttpRequest, token: str) -> None:
    raise ValueError(f"cannot read {TYPED}")


urlpatterns = [
    path("broken/<str:token>/", broken, name="broken-page"),
    path("broken-too/<str:token>/", broken, name="broken-too"),
    *shop.urlpatterns,
]
handler500 = shop.handler500


@pytest.fixture(autouse=True)
def fresh_limits():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def told(monkeypatch):
    """What would be queued."""
    calls: list[dict] = []
    monkeypatch.setattr(tasks, "tell_of_crash", lambda **said: calls.append(said))
    return calls


@pytest.fixture
def listening():
    """As config/settings/prod.py sets it: on both loggers, which pass nothing on."""
    handler = crash_alert.TellOperator(level=logging.ERROR)
    loggers = [logging.getLogger(name) for name in ("django.request", "huey")]
    for logger in loggers:
        logger.addHandler(handler)
    yield
    for logger in loggers:
        logger.removeHandler(handler)


def crash(kind: type[Exception] = ValueError) -> None:
    try:
        raise kind(TYPED)
    except kind:
        logging.getLogger("huey").exception("Unhandled exception in task %s.", "1234")


@pytest.mark.django_db
@pytest.mark.urls(__name__)
def test_a_broken_page_is_told_once_by_its_name_and_line(told, listening):
    client = Client(raise_request_exception=False)
    for _ in range(3):
        assert client.get(f"/broken/{TYPED}/?q={TYPED}").status_code == 500
    (said,) = told
    assert said["page"] == "broken-page"
    assert not said["in_background"]
    assert said["kind"] == "ValueError"
    assert said["where"].startswith("apps/core/tests/test_crash_alert.py:")
    assert TYPED not in repr(said)
    assert TYPED not in crash_alert.message(**said)


@pytest.mark.django_db
def test_a_page_that_is_missing_or_refused_is_no_crash(told, listening):
    assert Client().get("/no-such-page/").status_code == 404
    logging.getLogger("django.request").error("Service Unavailable: /cart/")
    assert told == []


def test_a_job_that_crashed_is_told_too(told, listening):
    crash()
    assert told[0]["in_background"]
    assert told[0]["page"] == ""
    assert "کار خودکار" in crash_alert.message(**told[0])


def test_an_outage_sends_five_messages_an_hour_and_the_rest_may_speak_later(told, listening):
    kinds = [type(f"Error{number}", (Exception,), {}) for number in range(8)]
    for kind in kinds:
        crash(kind)
    assert len(told) == 5
    crash_alert.ratelimit.reset(crash_alert.ALL_PLACES, "shop")
    crash(kinds[-1])
    assert len(told) == 6


def test_a_cache_that_is_gone_leaves_the_page_its_own_answer(monkeypatch, listening):
    def gone(*_args: object) -> bool:
        raise ConnectionError

    monkeypatch.setattr(crash_alert.ratelimit, "hit", gone)
    crash()


def test_a_message_that_could_not_leave_is_tried_again(monkeypatch, settings):
    settings.TELEGRAM_BOT_TOKEN, settings.OPERATOR_TELEGRAM_CHAT_ID = "1:a", -100
    sent: list[str] = []

    def send(_chat: int, text: str, **_more: object) -> None:
        if not sent:
            sent.append("refused")
            raise TelegramError(None)
        sent.append(text)

    monkeypatch.setattr("apps.core.telegram.send_message", send)
    from huey.contrib.djhuey import HUEY

    tasks.tell_of_crash(
        page="cart", in_background=False, kind="KeyError", where="apps/cart/views.py:9", at=AT
    )
    HUEY.execute(HUEY.dequeue())
    assert sent == ["refused"]
    (waiting,) = HUEY.scheduled()
    assert waiting.retries == 95
    waiting.eta = None  # a quarter of an hour later
    HUEY.execute(waiting)
    assert "apps/cart/views.py:9" in sent[1]
    assert "۱۱ دی ۱۴۰۵، ساعت ۲۳:۰۰" in sent[1]


def test_a_message_that_may_have_arrived_is_not_sent_again(monkeypatch, settings):
    settings.TELEGRAM_BOT_TOKEN, settings.OPERATOR_TELEGRAM_CHAT_ID = "1:a", -100

    def lost(*_args: object, **_more: object) -> None:
        raise TelegramError(504, uncertain=True)

    monkeypatch.setattr("apps.core.telegram.send_message", lost)
    from huey.contrib.djhuey import HUEY

    HUEY.flush()
    tasks.tell_of_crash(page="", in_background=True, kind="KeyError", where="", at=AT)
    HUEY.execute(HUEY.dequeue())
    assert HUEY.scheduled() == [] and HUEY.pending() == []


@pytest.mark.django_db
@pytest.mark.urls(__name__)
def test_two_pages_that_break_on_one_shared_line_are_both_told(told, listening):
    client = Client(raise_request_exception=False)
    client.get("/broken/1/")
    client.get("/broken-too/1/")
    assert [said["page"] for said in told] == ["broken-page", "broken-too"]


def test_a_crash_waits_for_no_other_crash(monkeypatch, told):
    handler = crash_alert.TellOperator()
    record = logging.LogRecord("huey", logging.ERROR, "", 0, "", (), (None, KeyError("x"), None))
    with ThreadPoolExecutor(1) as another, handler.lock:
        another.submit(handler.handle, record).result(timeout=5)
    assert len(told) == 1


def test_the_live_shop_listens_and_this_one_does_not(reload_base):
    from apps.core.tests.test_email_settings import PRODUCTION

    assert "operator" not in settings.LOGGING["handlers"]
    reload_base(**PRODUCTION, SITE_URL="https://premshop.ir")
    import config.settings.prod as prod

    for name in ("django.request", "huey"):
        assert prod.LOGGING["loggers"][name]["handlers"] == ["console", "operator"]
    handler = prod.LOGGING["handlers"]["operator"]
    assert handler == {"class": "apps.core.crash_alert.TellOperator", "level": "ERROR"}
