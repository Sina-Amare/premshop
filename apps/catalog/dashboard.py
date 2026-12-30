"""The panel's first page: what is waiting now, what is left to set up, and where to go."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

from django.contrib import admin
from django.db.models import Count, Model, Q
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import plan_matching, supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    Product,
    SupplierAlert,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.catalog.supplier_offers_admin import RATE_IS_OLD_AFTER
from apps.catalog.supplier_watch_admin import linked_plan_rows
from apps.core.formatting import panel_moment, to_panel_digits
from apps.core.panel_links import with_return_to
from apps.notifications import status as messaging_status
from apps.notifications.models import Notification
from apps.orders.admin import queue_overview
from apps.orders.models import DiscountCode, Order, Review
from apps.orders.work import (
    Job,
    by_urgency,
    expiry_check,
    order_jobs,
    stopped_jobs,
    unmatched_job,
)

# Long enough to notice on a day off, short enough not to list every running offer.
ENDING_SOON = timedelta(hours=48)
# Where the Tether rate is typed, on the page of suppliers (_supply_rate.html).
RATE_BOX = "#supplier-usdt-rate"
# Cap inline lists on the home screen so a large draft catalogue never stretches the dashboard.
DASHBOARD_LIST_LIMIT = 8


@dataclass(frozen=True)
class SetupStep:
    """One step of getting the shop ready, with what is left of it."""

    key: str
    title: Any
    left: str
    action: Any
    url: str
    is_done: bool
    # Partly done is good enough to go on: one supplier that does not answer must not hold
    # back the plans every other supplier can already serve.
    can_wait: bool = False
    # The step to do now: the first unfinished one that cannot wait.
    is_next: bool = False
    # The one thing the link opens, named before it is pressed.
    following: Plan | None = None


def _opens(request: HttpRequest, model: type[Model]) -> bool:
    """Whether this account may open the model's list; a count is shown only beside its page.

    Each asks that page's own admin: change rights open most lists as view rights do, the
    reviews list view rights only.
    """
    return bool(admin.site.get_model_admin(model).has_view_permission(request))


def _records_payments(request: HttpRequest) -> bool:
    orders: Any = admin.site.get_model_admin(Order)
    return bool(orders.panel_rights(request).record_payment)


def _is_owner(request: HttpRequest) -> bool:
    return bool(request.user.is_active and request.user.is_superuser)


def _plans_url(rows: list[dict[str, Any]], watch_url: str, problem: str) -> str:
    """A single plan opens on its own page, where it is settled; several open their list."""
    return str(rows[0]["plan_url"]) if len(rows) == 1 else f"{watch_url}?filter={problem}"


def _owner_supply_overview() -> dict[str, Any] | None:
    """The linked plans' numbers, by the same rules as the page they open."""
    settings_row = SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)
    rows = linked_plan_rows(settings_row, timezone.now())
    unread_alerts = SupplierAlert.objects.filter(acknowledged_at__isnull=True).count()
    linked = len(rows)
    if linked == 0 and unread_alerts == 0:
        return None
    watch_url = reverse("admin:catalog_product_supplier_watch")
    found = {
        problem: [row for row in rows if problem in row["problems"]]
        for problem in ("stopped", "misfits", "waiting")
    }
    told = {row["plan"].pk for some in found.values() for row in some}
    return {
        "watch_url": watch_url,
        "linked": linked,
        "attention": sum(1 for row in rows if row["needs_attention"]),
        # What none of the lines above it says: a code sold at a loss, or a stock nobody knows.
        "other_attention": sum(
            1 for row in rows if row["needs_attention"] and row["plan"].pk not in told
        ),
        "unread_alerts": unread_alerts,
        **{problem: len(some) for problem, some in found.items()},
        "misfits_url": _plans_url(found["misfits"], watch_url, "misfits"),
        "waiting_url": _plans_url(found["waiting"], watch_url, "waiting"),
        "rate": settings_row.usdt_rate_toman,
        "rate_at": settings_row.usdt_rate_at,
    }


def _rate_job(supply: dict[str, Any]) -> Job | None:
    """The Tether rate nobody has typed for a day: every cost is counted with it."""
    rate, saved_at = supply["rate"], supply["rate_at"]
    is_old = saved_at is not None and timezone.now() - saved_at > RATE_IS_OLD_AFTER
    if not supply["linked"] or (rate and not is_old):
        return None
    if rate:
        text = gettext("نرخ تتر قدیمی است")
        note = gettext("آخرین ثبت: %(when)s") % {"when": panel_moment(saved_at)}
    else:
        text = gettext("نرخ تتر ثبت نشده است")
        note = gettext("بدون آن، قیمت تأمین پلن‌ها حساب نمی‌شود")
    return Job(
        key="rate",
        count=None,
        text=text,
        action=gettext("ثبت نرخ"),
        url=reverse("admin:catalog_product_supplier") + RATE_BOX,
        tone="attention",
        note=note,
    )


def _supply_jobs(supply: dict[str, Any]) -> list[Job]:
    watch_url = supply["watch_url"]
    lines = [
        (
            "stopped",
            supply["stopped"],
            ngettext(
                "پلن به‌خاطر ضرر یا تمام شدن موجودی فروخته نمی‌شود",
                "پلن به‌خاطر ضرر یا تمام شدن موجودی فروخته نمی‌شود",
                supply["stopped"],
            ),
            gettext("بررسی"),
            f"{watch_url}?filter=stopped",
            "problem",
        ),
        (
            "alerts",
            supply["unread_alerts"],
            ngettext(
                "هشدار بررسی‌نشده‌ی تأمین و قیمت",
                "هشدار بررسی‌نشده‌ی تأمین و قیمت",
                supply["unread_alerts"],
            ),
            gettext("بررسی"),
            f"{watch_url}?alerts=unread#watch-alerts-heading",
            "attention",
        ),
        (
            "misfits",
            supply["misfits"],
            ngettext(
                "پلن به پیشنهاد دیگری نیاز دارد",
                "پلن به پیشنهاد دیگری نیاز دارد",
                supply["misfits"],
            ),
            gettext("انتخاب پیشنهاد"),
            supply["misfits_url"],
            "problem",
        ),
        (
            "waiting",
            supply["waiting"],
            ngettext(
                "پلن با پیشنهادی که باید تأییدش کنید",
                "پلن با پیشنهادی که باید تأییدش کنید",
                supply["waiting"],
            ),
            gettext("مقایسه و تأیید"),
            supply["waiting_url"],
            "attention",
        ),
        (
            # The name and the number of the list it opens, and only while a plan in it has a
            # problem that no line above names.
            "attention",
            supply["attention"] if supply["other_attention"] else 0,
            ngettext("پلن با مشکل تأمین یا سود", "پلن با مشکل تأمین یا سود", supply["attention"]),
            gettext("بررسی"),
            f"{watch_url}?filter=attention",
            "attention",
        ),
    ]
    jobs = [
        Job(key=key, count=count, text=text, action=action, url=url, tone=tone)
        for key, count, text, action, url, tone in lines
        if count
    ]
    rate = _rate_job(supply)
    return [*jobs, rate] if rate else jobs


def _lists_job(suppliers: list[SupplierSnapshot]) -> Job | None:
    """The lists that grew old or failed to refresh. One that never came at all is a step of the
    setup, and while the program that reads them is off, the line about it says so for all."""
    lists = supplier_watch.count_list_freshness(suppliers)
    if lists.behind <= len(_unread(suppliers)) or supplier_feed.updates_are_off():
        return None
    return Job(
        key="lists",
        count=lists.behind,
        text=ngettext("فهرست تأمین‌کننده قدیمی است", "فهرست تأمین‌کننده قدیمی است", lists.behind),
        action=gettext("به‌روزرسانی"),
        url=lists.url,
        tone="attention",
    )


def _review_job() -> Job | None:
    pending = Review.objects.filter(status=Review.Status.PENDING).count()
    if not pending:
        return None
    return Job(
        key="reviews",
        count=pending,
        text=ngettext("نظر در انتظار بررسی", "نظر در انتظار بررسی", pending),
        action=gettext("بررسی"),
        url=reverse("admin:orders_review_changelist"),
        tone="attention",
    )


def _messages_job() -> Job | None:
    label, _days = messaging_status.PERIODS["7"]
    if not messaging_status.given_up(messaging_status.period_start("7", timezone.now())).exists():
        return None
    return Job(
        key="messages",
        # The list it opens also has the messages that had no need to go.
        count=None,
        text=gettext("شاید بعضی پیام‌های سفارش به مشتری نرسیده باشد"),
        action=gettext("بررسی"),
        url=reverse("admin:notifications_notification_changelist")
        + "?status__exact=failed&period=7",
        tone="attention",
        note=str(label),
    )


def _waiting_jobs(
    request: HttpRequest, supply: dict[str, Any] | None, suppliers: list[SupplierSnapshot]
) -> list[Job] | None:
    """Everything waiting that this account may open; None when it may open none of it."""
    can_open_orders, can_open_reviews = _opens(request, Order), _opens(request, Review)
    can_open_messages = _opens(request, Notification)
    if not (can_open_orders or can_open_reviews or can_open_messages or _is_owner(request)):
        return None
    orders = (
        [
            *stopped_jobs(
                request.user,
                expiry_check(timezone.now()),
                suppliers_off=_is_owner(request) and supplier_feed.updates_are_off(),
            ),
            *order_jobs(queue_overview(request.user)),
        ]
        if can_open_orders
        else []
    )
    # An unpaid order waits for its buyer and expires by itself: every other job comes first.
    paid = [job for job in orders if job.key != "unpaid"]
    unpaid = [job for job in orders if job.key == "unpaid"]
    supplied = _supply_jobs(supply) if supply else []
    others = [
        unmatched_job() if _records_payments(request) else None,
        _messages_job() if can_open_messages else None,
        _lists_job(suppliers),
        _review_job() if can_open_reviews else None,
    ]
    return by_urgency([*paid, *supplied, *(job for job in others if job), *unpaid])


def _connected(suppliers: list[SupplierSnapshot]) -> list[SupplierSnapshot]:
    """Those with a list to read: one entered by hand has none."""
    return [one for one in suppliers if supplier_watch.list_status(one) != "manual"]


def _unread(suppliers: list[SupplierSnapshot]) -> list[SupplierSnapshot]:
    return [one for one in _connected(suppliers) if one.fetched_at is None]


def _supplier_step(suppliers: list[SupplierSnapshot]) -> SetupStep | None:
    """Every supplier's list has to come once. One that grows old later is daily work: as a step
    it would open the setup again every few hours."""
    connected, unread = _connected(suppliers), _unread(suppliers)
    if not connected:
        return None
    return SetupStep(
        key="suppliers",
        title=_("دریافت فهرست تأمین‌کننده‌ها"),
        left=ngettext(
            "فهرست %(left)s تأمین‌کننده هنوز دریافت نشده است.",
            "فهرست %(left)s تأمین‌کننده هنوز دریافت نشده است.",
            len(unread),
        )
        % {"left": to_panel_digits(len(unread))},
        action=_("مشاهده‌ی تأمین‌کننده‌ها"),
        url=f"{reverse('admin:catalog_product_supplier')}?status=attention",
        is_done=not unread,
        can_wait=len(unread) < len(connected),
    )


def _left(left: int, total: int, some: str, every: str) -> str:
    """«از ۴۳۹ پلن، ۴۳۸ پلن هنوز …», and without the total while it is the same number."""
    return (some if left < total else every) % {
        "left": to_panel_digits(left),
        "total": to_panel_digits(total),
    }


def _setup_steps(
    drafts: int, unfinished_drafts: int, suppliers: list[SupplierSnapshot]
) -> list[SetupStep]:
    """What is left before the shop runs on real suppliers and prices, in the order it is done.

    Empty once nothing is left: a finished checklist is noise on a page opened all day.
    """
    steps: list[SetupStep] = []
    if lists := _supplier_step(suppliers):
        steps.append(lists)
    in_use = plan_matching.plans_in_use()
    # One that was published without a supplier is bought by hand: only what is still a draft waits.
    waiting = plan_matching.plans_without_supplier().filter(product__status=Product.Status.DRAFT)
    counts = in_use.aggregate(
        plans=Count("pk"), without=Count("pk", filter=Q(pk__in=waiting.values("pk")))
    )
    plans, without = counts["plans"], counts["without"]
    if plans:
        unsupplied = plan_matching.unsupplied_after(among=in_use & waiting) if without else None
        following = unsupplied.following if unsupplied else None
        offers_url = reverse("admin:catalog_product_supplier_offers")
        steps.append(
            SetupStep(
                key="offers",
                title=_("انتخاب تأمین‌کننده برای پلن‌ها"),
                left=_left(
                    without,
                    plans,
                    ngettext(
                        "از %(total)s پلن، %(left)s پلن هنوز تأمین‌کننده ندارد.",
                        "از %(total)s پلن، %(left)s پلن هنوز تأمین‌کننده ندارد.",
                        without,
                    ),
                    ngettext(
                        "%(left)s پلن هنوز تأمین‌کننده ندارد.",
                        "%(left)s پلن هنوز تأمین‌کننده ندارد.",
                        without,
                    ),
                ),
                action=_("انتخاب تأمین‌کننده"),
                # Finishing the plans leads back here, to the next step of this list.
                url=(
                    with_return_to(
                        f"{offers_url}?{urlencode({'plan': following.pk})}",
                        reverse("admin:index"),
                    )
                    if following
                    else offers_url
                ),
                # What no list has is bought by hand, and there is nothing to connect it to.
                is_done=not unsupplied
                or (not unsupplied.offered and any(one.fetched_at for one in suppliers)),
                following=following,
            )
        )
    if plans or unfinished_drafts:
        steps.append(
            SetupStep(
                key="drafts",
                title=_("تکمیل و انتشار پیش‌نویس‌ها"),
                left=ngettext(
                    "%(left)s محصول هنوز در فروشگاه نیست.",
                    "%(left)s محصول هنوز در فروشگاه نیست.",
                    drafts,
                )
                % {"left": to_panel_digits(drafts)},
                action=_("مشاهده‌ی پیش‌نویس‌ها"),
                url=f"{reverse('admin:catalog_product_changelist')}?status__exact=draft",
                is_done=unfinished_drafts == 0,
            )
        )
    unfinished = [step for step in steps if not step.is_done]
    if not unfinished:
        return []
    current = next((step for step in unfinished if not step.can_wait), unfinished[0])
    return [replace(step, is_next=step is current) for step in steps]


def panel_jobs(request: HttpRequest) -> list[dict[str, Any]]:
    """What this account can do in the panel, each line the address that does it.

    The first page lists the frequent ones, the search knows them all, and the guide puts each
    under the page of the menu it belongs to.
    """
    user = request.user
    orders = _opens(request, Order)
    is_owner = _is_owner(request)
    order_list = reverse("admin:orders_order_changelist")
    products = reverse("admin:catalog_product_changelist")
    plans = reverse("admin:catalog_plan_changelist")
    offers = reverse("admin:catalog_product_supplier_offers")
    watch = reverse("admin:catalog_product_supplier_watch")
    suppliers = reverse("admin:catalog_product_supplier")
    support = reverse("admin:orders_order_support_lookup")
    codes = reverse("admin:orders_discountcode_changelist")
    holiday = reverse("admin:orders_order_holiday")
    # Allowed, on the first page, key, name, address, page of the menu.
    jobs: Sequence[tuple[bool, bool, str, Any, str, str]] = (
        (
            bool(admin.site.get_model_admin(Product).has_add_permission(request)),
            True,
            "add_product",
            _("افزودن محصول جدید"),
            reverse("admin:catalog_product_add"),
            products,
        ),
        (
            bool(admin.site.get_model_admin(Product).has_change_permission(request)),
            False,
            "drafts",
            _("تکمیل و انتشار پیش‌نویس‌ها"),
            f"{products}?status__exact=draft",
            products,
        ),
        (
            is_owner,
            True,
            "unlinked",
            _("انتخاب تأمین‌کننده برای پلن‌ها"),
            f"{watch}?filter=missing",
            watch,
        ),
        (
            is_owner,
            True,
            "compare",
            _("مقایسه‌ی پیشنهادهای همه‌ی تأمین‌کننده‌ها"),
            offers,
            offers,
        ),
        (
            is_owner,
            False,
            "problems",
            _("پلن‌های نیازمند بررسی"),
            f"{watch}?filter=attention",
            watch,
        ),
        (is_owner, False, "rate", _("ثبت نرخ تتر"), f"{suppliers}{RATE_BOX}", suppliers),
        (
            bool(admin.site.get_model_admin(Plan).has_change_permission(request)),
            True,
            "price",
            _("تغییر قیمت یک پلن"),
            plans,
            plans,
        ),
        (orders, False, "deliver", _("سفارش‌های در صف تحویل"), order_list, order_list),
        (
            orders,
            False,
            "waiting",
            _("سفارش‌های منتظر اطلاعات مشتری"),
            f"{order_list}?tab=waiting",
            order_list,
        ),
        (
            orders,
            False,
            "claims",
            _("درخواست‌های تعویض"),
            f"{order_list}?tab=claims",
            order_list,
        ),
        (
            orders and user.has_perm("payments.view_refund"),
            False,
            "refunds",
            _("بازپرداخت‌های در انتظار واریز"),
            f"{order_list}?tab=refunds",
            order_list,
        ),
        (
            orders,
            True,
            "orders",
            _("پیدا کردن سفارش یا پیگیری پرداخت"),
            f"{order_list}?tab=all",
            order_list,
        ),
        (orders, True, "support", _("پیدا کردن سفارش با شناسه‌ی پشتیبانی"), support, support),
        (
            bool(admin.site.get_model_admin(DiscountCode).has_add_permission(request)),
            True,
            "add_code",
            _("افزودن کد تخفیف"),
            reverse("admin:orders_discountcode_add"),
            codes,
        ),
        (
            orders and user.has_perms(["payments.view_payment", "payments.view_refund"]),
            True,
            "reconciliation",
            _("مقایسه‌ی پرداخت‌های یک روز با حساب بانکی"),
            reverse("admin:orders_order_reconciliation"),
            reverse("admin:orders_order_report"),
        ),
        (
            _records_payments(request),
            False,
            "unmatched",
            _("ثبت و تعیین تکلیف پول‌های بلاتکلیف"),
            reverse("admin:orders_order_unmatched"),
            reverse("admin:orders_order_report"),
        ),
        (
            user.has_perm("orders.change_holiday"),
            True,
            "holiday",
            _("شروع یا پایان تعطیلی فروشگاه"),
            holiday,
            holiday,
        ),
        (True, False, "guide", _("راهنمای پنل"), reverse("admin:guide"), ""),
    )
    return [
        {"key": key, "label": label, "url": url, "page": page, "is_frequent": is_frequent}
        for allowed, is_frequent, key, label, url, page in jobs
        if allowed
    ]


def frequent_tasks(request: HttpRequest) -> list[dict[str, Any]]:
    """What an operator comes to the first page to do."""
    return [job for job in panel_jobs(request) if job["is_frequent"]]


def _catalogue_facts() -> dict[str, Any]:
    products = Product.objects.aggregate(
        published=Count("pk", filter=Q(status=Product.Status.ACTIVE)),
        drafts=Count("pk", filter=Q(status=Product.Status.DRAFT)),
        # One that was sold is never deleted, so a draft is also how it is retired.
        retired=Count("pk", filter=Q(plan_matching.was_sold(), status=Product.Status.DRAFT)),
    )
    # Every plan on sale, so only the columns the counts and the short lists read.
    plans = list(
        Plan.objects.filter(product__in=Product.objects.public())
        .select_related("product")
        .only(
            "title",
            "cost_price",
            "sale_price",
            "min_profit",
            "promo_price",
            "promo_starts_at",
            "promo_ends_at",
            "stock_quantity",
            "supplier_stock",
            "is_available",
            "product__name",
        )
    )
    soon = timezone.now() + ENDING_SOON
    on_sale = [plan for plan in plans if plan.promotion_is_active]
    sold_out_all = [plan for plan in plans if not plan.is_in_stock]
    ending_all = sorted(
        (plan for plan in on_sale if plan.promo_ends_at and plan.promo_ends_at <= soon),
        key=lambda plan: plan.promo_ends_at or soon,
    )
    drafts = Product.objects.filter(status=Product.Status.DRAFT).only("id", "name", "updated_at")
    return {
        "published": products["published"],
        "on_sale": len(on_sale),
        "sold_out": sold_out_all[:DASHBOARD_LIST_LIMIT],
        "sold_out_total": len(sold_out_all),
        "ending": ending_all[:DASHBOARD_LIST_LIMIT],
        "ending_total": len(ending_all),
        # The ones worked on last, to go on with; by name the same eight stood there for good.
        "drafts": list(drafts.order_by("-updated_at", "-pk")[:DASHBOARD_LIST_LIMIT]),
        "drafts_total": products["drafts"],
        "drafts_unfinished": products["drafts"] - products["retired"],
    }


def dashboard_callback(request: HttpRequest, context: dict[str, Any]) -> dict[str, Any]:
    is_owner = _is_owner(request)
    supply = _owner_supply_overview() if is_owner else None
    # Without the last raw answer and the logo of each, which a count never reads.
    suppliers = (
        list(SupplierSnapshot.objects.only("id", "key", "fetched_at", "last_error_code"))
        if is_owner
        else []
    )
    jobs = _waiting_jobs(request, supply, suppliers)
    # A section of its own even with nothing in it: «nothing is waiting» is the answer
    # the operator came for.
    context["work"] = None if jobs is None else {"jobs": jobs}
    context["supply_watch"] = supply
    context["attention"] = (
        _catalogue_facts() if _opens(request, Product) and _opens(request, Plan) else {}
    )
    context["setup_steps"] = (
        _setup_steps(
            context["attention"].get("drafts_total", 0),
            context["attention"].get("drafts_unfinished", 0),
            suppliers,
        )
        if is_owner
        else []
    )
    context["tasks"] = frequent_tasks(request)
    return context
