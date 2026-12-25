import re
from datetime import timedelta

import pytest
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.tests.test_supplier_worker import _configure_primary
from apps.core import workers
from apps.core.formatting import panel_moment, to_persian_digits
from apps.notifications.models import Notification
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
    """Each line of the waiting work in reading order: its count, words, tone, remark, action and
    link. What the server has stopped doing has a sign where the others have their count."""
    work = body.split('id="panel-work-title"', 1)[1].split("</section>", 1)[0]
    found = {}
    for href, key, inside in re.findall(
        r'<a class="work-line" href="([^"]+)" data-job="([a-z_]+)">(.*?)</a>', work, re.S
    ):
        count = re.search(r'work-line__count" data-tone="([a-z]+)">([^<]*)<', inside)
        remark = re.search(r'(?:panel-pill" data-tone="problem"|work-line__note")>([^<]+)<', inside)
        assert count is not None
        found[key] = {
            "url": href.replace("&amp;", "&"),
            "tone": count[1],
            "count": count[2],
            "text": re.search(r'work-line__text">([^<]+)<', inside)[1],  # type: ignore[index]
            "remark": remark[1] if remark else "",
            "action": re.search(r'work-line__go">([^<]+)<', inside)[1],  # type: ignore[index]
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
        "action": "تحویل",
    }
    assert found["refunds"]["count"] == one and found["refunds"]["tone"] == "attention"
    # A queue with nothing in it takes no line at all.
    assert set(found) == {"queued", "refunds"}


def test_the_first_page_says_when_a_customer_message_was_given_up(client, buyer, plan, operator):
    order = order_for_state(buyer, plan, operator, "delivered")
    Notification.objects.all().delete()

    def message(channel, status, **values):
        return Notification.objects.create(
            order=order,
            dedupe_key=f"delivery_completed:7:user:{buyer.pk}:{channel}",
            template_name="delivery_completed",
            channel=channel,
            chat_id=555 if channel == "telegram" else None,
            recipient="buyer@example.test",
            status=status,
            last_attempt_at=timezone.now(),
            **values,
        )

    def line():
        return lines(client.get(reverse("admin:index")).content.decode()).get("messages")

    client.force_login(operator)
    bot = message("telegram", "failed", created_at=timezone.now() - timedelta(days=10))
    assert line() == {
        "url": reverse("admin:notifications_notification_changelist")
        + "?status__exact=failed&period=7",
        "tone": "attention",
        "count": "",
        "text": "شاید بعضی پیام‌های سفارش به مشتری نرسیده باشد",
        "remark": "۷ روز اخیر",
        "action": "بررسی",
    }
    # The same news by email reached the customer, or still may.
    mail = message("email", "sent")
    assert line() is None
    Notification.objects.filter(pk=mail.pk).update(status="failed")
    assert line() is not None
    # News that was no longer true, an alert to the shop itself, and what is long past.
    rows = Notification.objects.filter(pk__in=[bot.pk, mail.pk])
    rows.update(last_error_class="superseded")
    assert line() is None
    rows.update(last_error_class="", template_name="customer_claim")
    assert line() is None
    long_ago = timezone.now() - timedelta(days=8)
    rows.update(template_name="delivery_completed", created_at=long_ago, last_attempt_at=long_ago)
    assert line() is None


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
    assert body.count("فعلاً کاری نمانده است.") == 1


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
    assert "data-expiry-notice" not in healthy
    # The healthy check is one quiet line under the list, never above the work.
    quiet = healthy.split('<p class="order-expiry-ok">', 1)[1][:200]
    assert "آخرین بررسی سفارش‌های پرداخت‌نشده" in quiet
    UnpaidExpirySweep.objects.update(last_success_at=timezone.now() - timedelta(hours=1))
    order_for_state(buyer, plan, operator, "overdue")
    cause = "لغو خودکار سفارش‌های پرداخت‌نشده از کار افتاده است."
    # Above the lists that hold the order, before their tabs: a held stock is not found by
    # scrolling.
    notice = (
        '<section role="status" class="site-notice" data-panel-notice="error" data-expiry-notice>'
    )
    for tab in ("unpaid", "all"):
        stale = client.get(queue, {"tab": tab}).content.decode()
        assert stale.index(notice) < stale.index('class="order-queue-tabs"'), tab
        assert f"<strong>{cause}</strong>" in stale, tab
        assert "order-expiry-ok" not in stale and "order-expiry-off" not in stale, tab
    # Whoever delivers can do nothing about it, and has it as the quiet line under the list.
    delivery = client.get(queue).content.decode()
    assert "data-expiry-notice" not in delivery and "order-expiry-ok" not in delivery
    assert cause in delivery.split('<p class="order-expiry-off">', 1)[1].split("</p>", 1)[0]
    # The first page and the report say it too, before all other work, and lead to the orders held.
    # The program runs, so none of them sends anyone to start it.
    for page in ("admin:index", "admin:orders_order_report"):
        body = client.get(reverse(page)).content.decode()
        line = re.search(r'<a class="work-line" href="([^"]+)" data-job="([a-z_]+)">', body)
        assert line is not None and line.groups() == (f"{queue}?tab=unpaid", "expiry")
        assert "لغو خودکار سفارش‌های پرداخت‌نشده از کار افتاده است" in body
        assert 'data-job="stopped"' not in body


def start_address() -> str:
    return f"{reverse('admin:notifications_messaging_status')}#background"


@pytest.mark.parametrize(
    "off,text,remark",
    [
        (
            {workers.ORDERS},
            "کارهای خودکار فروشگاه انجام نمی‌شود",
            "پیام‌های سفارش و لغو سفارش‌های پرداخت‌نشده",
        ),
        (
            {workers.SUPPLIERS},
            "به‌روزرسانی تأمین‌کننده‌ها کار نمی‌کند",
            "قیمت و موجودی پیشنهادها به‌روز نمی‌شود",
        ),
        (
            {workers.ORDERS, workers.SUPPLIERS},
            "کارهای خودکار فروشگاه انجام نمی‌شود",
            "پیام‌های سفارش، لغو سفارش‌های پرداخت‌نشده و به‌روزرسانی تأمین‌کننده‌ها",
        ),
    ],
)
def test_programs_that_are_off_are_one_line_that_leads_to_where_they_are_started(
    client, buyer, plan, operator, settings, off, text, remark
):
    _configure_primary(settings)
    order_for_state(buyer, plan, operator, "owed")
    cache.clear()
    for program in {workers.ORDERS, workers.SUPPLIERS} - off:
        workers.mark_seen(program)
    if workers.ORDERS in off:
        UnpaidExpirySweep.objects.update(last_success_at=timezone.now() - timedelta(hours=1))
    client.force_login(operator)
    home = reverse("admin:index")
    found = lines(client.get(home).content.decode())
    # One line, whatever is off, before the work that waits for the operator.
    assert list(found) == ["stopped", "refunds"]
    assert found["stopped"] == {
        "url": start_address(),
        "tone": "problem",
        "count": "",
        "text": text,
        "remark": remark,
        "action": "راهنمای روشن کردن",
    }
    # Started again, it is not blamed for what it had no time to do yet.
    for program in off:
        workers.mark_started(program)
    assert list(lines(client.get(home).content.decode())) == ["refunds"]


def test_the_orders_list_says_what_waits_for_the_program_and_who_can_start_it(
    client, buyer, plan, operator, settings
):
    """No message about an order goes out either, and nothing else on the list says so."""
    _configure_primary(settings)
    order_for_state(buyer, plan, operator, "overdue")
    UnpaidExpirySweep.objects.all().delete()
    cache.clear()
    queue = reverse("admin:orders_order_changelist")
    held = f"{queue}?tab=unpaid"

    def part(url: str, pattern: str) -> str:
        found = re.search(pattern, client.get(url).content.decode(), re.S)
        assert found is not None, url
        return found[1]

    def notice() -> str:
        return part(held, r"<section[^>]* data-expiry-notice>(.*?)</section>")

    def quiet_line() -> str:
        return part(queue, r'<p class="order-expiry-off">(.*?)</p>')

    client.force_login(operator)
    shown = notice()
    for words in (
        "<strong>کارهای خودکار فروشگاه انجام نمی‌شود.</strong>",
        "سفارش‌های پرداخت‌نشده لغو نمی‌شود و موجودی‌شان آزاد نمی‌شود. پیام‌های سفارش "
        "هم فرستاده نمی‌شود.",
        "مهلت پرداخت ۱ سفارش گذشته، ولی هنوز لغو نشده است.",
        "آخرین بررسی سفارش‌های پرداخت‌نشده: هنوز انجام نشده است.",
        f'<a class="site-notice__go" href="{start_address()}">راهنمای روشن کردن</a>',
    ):
        assert words in shown, words
    assert "به مدیر فروشگاه خبر بدهید." not in shown
    stopped = "کارهای خودکار فروشگاه انجام نمی‌شود."
    assert quiet_line() == f'{stopped} <a href="{start_address()}">راهنمای روشن کردن</a>'

    # Whoever may not open the page where it is started is not sent there. The suppliers are the
    # owner's business, so the line on the first page names only what waits among the orders.
    staff = User.objects.create_user("staff@example.test", is_staff=True)
    staff.user_permissions.set(Permission.objects.filter(codename="view_order"))
    client.force_login(staff)
    shown = notice()
    assert "به مدیر فروشگاه خبر بدهید." in shown and "<a " not in shown
    assert quiet_line() == stopped
    line = lines(client.get(reverse("admin:index")).content.decode())["stopped"]
    assert (line["url"], line["action"]) == (held, "بررسی")
    assert line["remark"] == "پیام‌های سفارش و لغو سفارش‌های پرداخت‌نشده"


def test_a_search_looks_through_every_order_whatever_the_tab(client, buyer, plan, operator):
    owed = order_for_state(buyer, plan, operator, "owed")
    client.force_login(operator)
    queue = reverse("admin:orders_order_changelist")
    body = client.get(queue, {"tab": "queued", "q": str(owed.order_number)}).content.decode()
    assert reverse("admin:orders_order_change", args=[owed.pk]) in body
