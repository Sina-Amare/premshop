"""A review is read and decided in the list, and the operator stays in the list."""

import re

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from apps.accounts.models import User
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_review_moderation import (
    HIDDEN,
    HIDE,
    PENDING,
    PUBLISH,
    PUBLISHED,
    panel_url,
    review_for,
)

pytestmark = pytest.mark.django_db


def test_the_list_shows_the_text_and_both_decisions(client, buyer, plan, operator):
    client.force_login(operator)
    review = review_for(buyer, plan, text="تحویل سریع بود <script>alert(1)</script>")
    review_for(buyer, plan, text="")
    body = client.get(panel_url()).content.decode()
    assert "تحویل سریع بود" in body and "<script>alert(1)" not in body
    assert "مشتری فقط امتیاز داده و متنی ننوشته است." in body
    row = body.split(f'<li id="review-{review.pk}">', 1)[1].split("</li>", 1)[0]
    assert ">انتشار نظر</button>" in row and ">پنهان کردن نظر</button>" in row
    # Hiding is final, so its form is closed until asked for and needs a reason.
    assert "<details" in row and "<details open" not in row
    assert "نظری را که پنهان کنید، دیگر نمی‌توانید منتشر کنید." in row and "required" in row
    assert row.count("csrfmiddlewaretoken") == 2


@pytest.mark.parametrize(
    "decision, after, message",
    [(PUBLISH, PUBLISHED, "نظر منتشر شد."), (HIDE, HIDDEN, "نظر پنهان شد.")],
)
def test_a_decision_returns_to_the_same_filter_and_page(
    client, buyer, plan, operator, decision, after, message
):
    client.force_login(operator)
    review = review_for(buyer, plan)
    here = f"{panel_url()}?status=pending&page=1"
    response = client.post(panel_url("moderate", review), {**decision, "return_to": here})
    assert response.status_code == 302 and response.url == here
    review.refresh_from_db()
    assert review.status == after
    assert message in client.get(here).content.decode()


def test_a_decision_halfway_down_the_list_returns_to_the_next_review(client, buyer, plan, operator):
    client.force_login(operator)
    first, second, third = (review_for(buyer, plan) for _ in range(3))
    here = f"{panel_url()}?status=pending"
    body = client.get(here).content.decode()

    def returns_to(review):
        row = body.split(f'<li id="review-{review.pk}">', 1)[1].split("</li>", 1)[0]
        assert f"%23review-{review.pk}" in row  # opened and left again, it is still here
        (back,) = set(re.findall(r'name="return_to" value="([^"]+)"', row))
        return back

    assert returns_to(first) == here
    assert returns_to(second) == f"{here}#review-{third.pk}"
    assert returns_to(third) == f"{here}#review-{second.pk}"
    decision = {**PUBLISH, "return_to": returns_to(second)}
    assert client.post(panel_url("moderate", second), decision).url == returns_to(second)
    opened = {**PUBLISH, "return_to": f"{here}#review-{third.pk}"}
    assert client.post(panel_url("moderate", third), opened).url == here


def test_a_decision_never_redirects_out_of_the_panel(client, buyer, plan, operator):
    client.force_login(operator)
    review = review_for(buyer, plan)
    response = client.post(
        panel_url("moderate", review), {**PUBLISH, "return_to": "https://evil.example/"}
    )
    assert response.url == panel_url("change", review)


def test_the_list_offers_no_decision_without_the_right_or_the_token(client, buyer, plan, operator):
    review = review_for(buyer, plan)
    staff = User.objects.create_user("reader@example.test", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_review"))
    client.force_login(staff)
    body = client.get(panel_url()).content.decode()
    assert review.text in body and "انتشار نظر" not in body and "review-actions" not in body
    strict = Client(enforce_csrf_checks=True)
    strict.force_login(operator)
    assert strict.post(panel_url("moderate", review), PUBLISH).status_code == 403
    review.refresh_from_db()
    assert review.status == PENDING


def test_a_hidden_review_offers_nothing_and_says_so(client, buyer, plan, operator):
    client.force_login(operator)
    review_for(buyer, plan, status=HIDDEN)
    body = client.get(panel_url(), {"status": "hidden"}).content.decode()
    assert "دیده نمی‌شود و دیگر نمی‌توانید منتشرشان کنید." in body and "review-actions" not in body


def test_an_empty_list_says_what_will_come_here(client, operator):
    client.force_login(operator)
    texts = {
        status: re.sub(r"<[^>]+>", " ", client.get(panel_url(), {"status": status}).text)
        for status in ("pending", "published", "hidden")
    }
    assert "پیش از انتشار اینجا می‌آید" in texts["pending"]
    assert "می‌توانید پنهانشان کنید" in texts["published"]
    assert "نظرهایی که پنهان کنید اینجا می‌آید" in texts["hidden"]


@pytest.mark.usefixtures("many_orders")
def test_more_reviews_cost_no_more_queries(client, buyer, plan, operator):
    client.force_login(operator)
    counts = []
    for more in (3, 9):
        for _ in range(more):
            review_for(buyer, plan)
        with CaptureQueriesContext(connection) as queries:
            assert client.get(panel_url()).status_code == 200
        counts.append(len(queries))
    assert counts[0] == counts[1]
