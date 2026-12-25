"""What the app does when its infrastructure is not there.

Login codes and every rate-limit counter live in Redis, so a Redis outage really
does break authentication — there is no failing open, because failing open means
unlimited guesses at a six-digit code. What must never happen is what happened
before these guards existed: a customer clicked "send me a code" and got a Django
traceback listing the settings, the database URL and the whole environment.
"""

from __future__ import annotations

import re
import socket
import time
from unittest import mock

import pytest
from django.core.cache.backends.redis import RedisCache
from django.db import OperationalError, close_old_connections, connection
from django.urls import reverse
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

pytestmark = pytest.mark.django_db


def test_healthz_reports_the_cache(client):
    response = client.get(reverse("healthz"))

    assert response.status_code == 200
    assert response.json()["checks"]["cache"] == "ok"


def test_healthz_goes_degraded_when_the_cache_is_unreachable(client):
    """Regression: healthz reported 'ok' while Redis was down and nobody could log
    in. A monitor that stays green through an auth outage is worse than none."""
    with mock.patch("django.core.cache.cache.set", side_effect=RedisConnectionError("refused")):
        response = client.get(reverse("healthz"))

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["cache"].startswith("error:")
    assert body["checks"]["database"] == "ok", "the database is fine and must still say so"


def test_a_cache_outage_renders_a_persian_page_not_a_traceback(client):
    """Reintroduce the bug and watch the guard fire — a guard that has never gone
    red is a guard nobody has tested."""
    with mock.patch("apps.core.ratelimit.cache.add", side_effect=RedisConnectionError("refused")):
        response = client.post(reverse("login-code"), {"phone": "09125550010"})

    assert response.status_code == 503
    body = response.content.decode()
    assert "این صفحه فعلاً باز نمی‌شود" in body
    assert "Traceback" not in body
    assert "DATABASE_URL" not in body, "a debug page would print the whole environment"


def test_the_outage_page_offers_a_way_back(client):
    with mock.patch("apps.core.ratelimit.cache.add", side_effect=RedisConnectionError("refused")):
        body = client.post(reverse("login-code"), {"phone": "09125550011"}).content.decode()

    assert reverse("login-code") in body, "a dead end is not an error page"


@pytest.mark.django_db(transaction=True)
def test_the_first_visitor_after_the_database_restarts_gets_a_page(client):
    """A web process keeps its connection for a minute, and a restart ends it unseen."""
    connection.ensure_connection()
    kept = connection.connection.info.backend_pid
    other = connection.copy()
    try:
        with other.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [kept])
    finally:
        other.close()

    # Django does this as each request starts; its test client leaves it out.
    close_old_connections()
    assert client.get(reverse("home")).status_code == 200


@pytest.fixture
def silent_port():
    """A server that takes the connection and never says a word, as a frozen one does."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def test_a_cache_that_never_answers_is_given_up_in_seconds(reload_base, silent_port):
    """Each request waited until gunicorn killed its process, and a few closed the shop."""
    params = reload_base().CACHES["default"]
    cache = RedisCache(f"redis://127.0.0.1:{silent_port}", {"OPTIONS": params.get("OPTIONS", {})})
    assert params["OPTIONS"]["socket_connect_timeout"] <= 3
    began = time.monotonic()
    with pytest.raises(RedisTimeoutError):
        cache.get("anything")
    assert time.monotonic() - began < 5


def test_the_queues_keep_their_long_wait_on_redis(reload_base):
    base = reload_base()
    for queue in (base.HUEY, base.SUPPLIER_HUEY):
        assert queue["connection"] == {"url": base.REDIS_URL}


def test_a_database_that_never_answers_is_given_up_in_seconds(reload_base, silent_port):
    options = reload_base().DATABASES["default"]["OPTIONS"]
    assert "word_similarity_threshold" in options["options"]
    assert "jit=off" in options["options"]
    assert options["connect_timeout"] <= 5
    frozen = connection.copy()
    frozen.settings_dict.update(HOST="127.0.0.1", PORT=str(silent_port), OPTIONS=options)
    began = time.monotonic()
    with pytest.raises(OperationalError):
        frozen.ensure_connection()
    assert time.monotonic() - began < 8


# --- Compression safety ------------------------------------------------------


def test_the_csrf_token_differs_on_every_render(client):
    """GZipMiddleware is only safe here because of this.

    Compressing a response makes BREACH structurally possible wherever a
    secret and attacker-controlled text share one response — and that shape
    exists on /search/?q=…, whose header carries the logout form's token.
    What defuses it is that Django masks the token with a fresh random salt
    per request, so two renders never produce the same bytes and no
    compressed size correlates with a guess. If that ever stops being true,
    the compression decision (ADR-0026) stops being safe, silently — so it is
    checked rather than assumed.
    """
    pattern = re.compile(r'name="csrfmiddlewaretoken" value="([^"]+)"')

    first = pattern.search(client.get(reverse("login-code")).content.decode())
    second = pattern.search(client.get(reverse("login-code")).content.decode())

    assert first and second, "no CSRF token rendered — the premise changed"
    assert first.group(1) != second.group(1), "CSRF masking is off; see ADR-0026"


def test_responses_are_compressed(client):
    """The other half: that the saving is actually happening. 27 KB of HTML
    at 4.9 KB is the single biggest byte change available on a filtered link,
    and a middleware silently dropped from the list would cost it with no
    other symptom."""
    response = client.get(reverse("home"), headers={"accept-encoding": "gzip"})

    assert response["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in response["Vary"]
