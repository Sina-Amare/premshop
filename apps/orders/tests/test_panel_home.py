import re
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.core.formatting import panel_moment, to_persian_digits
from apps.orders.models import UnpaidExpirySweep
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_order_detail import order_for_state
from apps.orders.work import Job, by_urgency

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def expiry_check_runs() -> None:
    """The scheduler works. A shop where it never ran has one more line, tested on its own."""
    UnpaidExpirySweep.objects.create(
        last_success_at=timezone.now(), processed_count=0, overdue_count=0
    )


def lines(body: str) -> dict[str, dict[str, str]]:
    """Each line of the waiting work in reading order: its count, words, tone, remark and link."""
    work = body.split('id="panel-work-title"', 1)[1].split("</section>", 1)[0]
    found = {}
    for href, key, inside in re.findall(
        r'<a class="work-line" href="([^"]+)" data-job="([a-z_]+)">(.*?)</a>', work, re.S
    ):
        count = re.search(r'work-line__count" data-tone="([a-z]+)">([^<]+)<', inside)
        remark = re.search(r'(?:panel-pill" data-tone="problem"|work-line__note")>([^<]+)<', inside)
        assert count is not None
        found[key] = {
            "url": href.replace("&amp;", "&"),
            "tone": count[1],
            "count": count[2],
            "text": re.search(r'work-line__text">([^<]+)<', inside)[1],  # type: ignore[index]
            "remark": remark[1] if remark else "",
        }
    return found


def test_the_first_page_has_one_line_for_each_order_job_that_waits(client, buyer, plan, operator):
    late = order_for_state(buyer, plan, operator, "queued")
    late.items.update(due_at=timezone.now() - timedelta(minutes=5))
    order_for_state(buyer, plan, operator, "owed")
    client.force_login(operator)
    found = lines(client.get(reverse("admin:index")).content.decode())
    one = to_persian_digits(1)
    queue = reverse("admin:orders_order_changelist")
    # A late order is still an order to deliver: it is a remark on that line, never counted twice.
    assert found["queued"] == {
        "url": f"{queue}?tab=queued",
        "tone": "progress",
        "count": one,
        "text": "سفارش در صف تحویل",
        "remark": f"{one} سفارش دیر شده",
    }
    assert found["refunds"]["count"] == one and found["refunds"]["tone"] == "attention"
    # A queue with nothing in it takes no line at all.
    assert set(found) == {"queued", "refunds"}


def test_a_line_opens_exactly_the_orders_it_counted(client, buyer, plan, operator):
    order_for_state(buyer, plan, operator, "queued")
    order_for_state(buyer, plan, operator, "owed")
    order_for_state(buyer, plan, operator, "delivered")
    client.force_login(operator)
    found = lines(client.get(reverse("admin:index")).content.decode())
    assert found
    for line in found.values():
        listed = client.get(line["url"]).context["cl"].result_count
        assert to_persian_digits(listed) == line["count"]


def test_the_delivery_line_names_the_nearest_deadline_until_one_is_missed(
    client, buyer, plan, operator
):
    first = order_for_state(buyer, plan, operator, "queued")
    deadline = timezone.now() + timedelta(hours=3)
    first.items.update(due_at=deadline)
    client.force_login(operator)
    home = reverse("admin:index")
    remark = lines(client.get(home).content.decode())["queued"]["remark"]
    assert remark == f"نزدیک‌ترین مهلت تحویل: {panel_moment(deadline)}"
    first.items.update(due_at=timezone.now() - timedelta(minutes=1))
    assert "دیر شده" in lines(client.get(home).content.decode())["queued"]["remark"]


def test_missed_work_reads_first_and_unpaid_orders_last() -> None:
    def job(key: str, tone: str, alarm: str = "") -> Job:
        return Job(key=key, count=1, text=key, action="", url="", tone=tone, alarm=alarm)

    ordered = by_urgency(
        [
            job("claims", "progress"),
            job("waiting", "attention", alarm="stale"),
            job("below_cost", "problem"),
            job("unpaid", "attention"),
        ]
    )
    assert [line.key for line in ordered] == ["waiting", "below_cost", "claims", "unpaid"]


def test_a_quiet_shop_says_so_in_one_line(client, operator):
    client.force_login(operator)
    body = client.get(reverse("admin:index")).content.decode()
    assert lines(body) == {}
    assert body.count("فعلاً کاری منتظر رسیدگی نیست.") == 1


def test_the_order_report_shows_the_same_work_as_the_first_page(client, buyer, plan, operator):
    order_for_state(buyer, plan, operator, "queued")
    order_for_state(buyer, plan, operator, "owed")
    client.force_login(operator)
    home = client.get(reverse("admin:index")).context["work"]["jobs"]
    report = client.get(reverse("admin:orders_order_report")).context["jobs"]
    assert [job.key for job in report] == [job.key for job in home] == ["queued", "refunds"]


def test_the_queue_raises_the_expiry_check_only_when_something_is_wrong(
    client, buyer, plan, operator
):
    client.force_login(operator)
    queue = reverse("admin:orders_order_changelist")
    healthy = client.get(queue).content.decode()
    assert 'class="order-expiry"' not in healthy
    # The healthy check is one quiet line under the list, never above the work.
    quiet = healthy.split('<p class="order-expiry-ok">', 1)[1][:200]
    assert "آخرین بررسی مهلت پرداخت" in quiet
    UnpaidExpirySweep.objects.update(last_success_at=timezone.now() - timedelta(hours=1))
    stale = client.get(queue).content.decode()
    # Above the tabs and the orders, one line that opens: a held stock is not found by scrolling.
    notice = '<details class="order-expiry" data-panel-notice="error">'
    assert stale.index(notice) < stale.index('class="order-queue-tabs"')
    assert "لغو خودکار سفارش‌های پرداخت‌نشده کار نمی‌کند</span></summary>" in stale
    assert "لغو خودکار سفارش‌های پرداخت‌نشده بیش از ۳ دقیقه است که اجرا نشده" in stale
    assert "order-expiry-ok" not in stale
    # The first page and the report say it too, before all other work, and lead to the orders held.
    for page in ("admin:index", "admin:orders_order_report"):
        body = client.get(reverse(page)).content.decode()
        line = re.search(r'<a class="work-line" href="([^"]+)" data-job="([a-z_]+)">', body)
        assert line is not None and line.groups() == (f"{queue}?tab=unpaid", "expiry")
        assert "لغو خودکار سفارش‌های پرداخت‌نشده کار نمی‌کند" in body


def test_a_search_looks_through_every_order_whatever_the_tab(client, buyer, plan, operator):
    owed = order_for_state(buyer, plan, operator, "owed")
    client.force_login(operator)
    queue = reverse("admin:orders_order_changelist")
    body = client.get(queue, {"tab": "queued", "q": str(owed.order_number)}).content.decode()
    assert reverse("admin:orders_order_change", args=[owed.pk]) in body
