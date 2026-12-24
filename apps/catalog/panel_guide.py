"""The panel's guide: the main jobs step by step, what each page of the menu is for, its words.

The pages and their sentences are the menu's own (UNFOLD["SIDEBAR"]) and the links are the jobs
the first page and the search know (dashboard.panel_jobs), so the guide names no page that moved
and none this account cannot open.
"""

from __future__ import annotations

from typing import Any

from django.contrib import admin
from django.http import HttpRequest
from django.template.response import TemplateResponse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from apps.catalog.dashboard import panel_jobs

ORDER_WORK = ("orders.change_order", "orders.change_orderitem")
# A way, the rights its work needs, and its steps: what to do, and the job that opens the page for
# it. A step whose job this account may not do is left out, and so is a way that begins with one.
# What a step quotes in «» is a label on the page it speaks of (test_panel_guide.py).
WAYS: tuple[tuple[Any, tuple[str, ...], tuple[tuple[Any, str], ...]], ...] = (
    (
        _("محصول جدید، از ساخت تا فروش"),
        (),
        (
            (
                _("محصول را اضافه کنید. تا منتشر نشود، مشتری آن را نمی‌بیند."),
                "add_product",
            ),
            (
                _(
                    "در همان صفحه، در بخش «پلن‌ها و قیمت»، برای هر مدت یا نسخه یک پلن با قیمت فروش"
                    " خودش بسازید."
                ),
                "",
            ),
            (
                _(
                    "محصول را ذخیره کنید و زیر هر پلن «انتخاب تأمین‌کننده» را بزنید. پیشنهادی را که"
                    " وصل کنید، قیمت تأمین و موجودی پلن را هم تعیین می‌کند. اگر مدت یا نوع تحویلش با"
                    " پلن فرق داشته باشد، یک بار از شما تأیید می‌خواهد."
                ),
                "unlinked",
            ),
            (
                _(
                    "در صفحه‌ی محصول نوشته شده برای انتشار چه چیزی کم است. کامل که شد، وضعیت را"
                    " «منتشرشده» کنید و ذخیره را بزنید."
                ),
                "drafts",
            ),
        ),
    ),
    (
        _("سفارش، از پرداخت تا تحویل"),
        ORDER_WORK,
        (
            (
                _("سفارش پرداخت‌شده به صف تحویل می‌آید. هر چه مهلتش نزدیک‌تر باشد، بالاتر است."),
                "deliver",
            ),
            (
                _("سفارش را باز کنید. قدم بعدی و دکمه‌ی آن بالای صفحه است."),
                "",
            ),
            (
                _(
                    "محصول را تهیه کنید، «تحویل» را بزنید و اطلاعات تحویل را بنویسید. پیش از ثبت،"
                    " متنی را که مشتری می‌بیند مرور می‌کنید."
                ),
                "",
            ),
            (
                _(
                    "اگر اطلاعات مشتری کم یا اشتباه است، از «کارهای دیگر این محصول»، «درخواست"
                    " اطلاعات از مشتری» را بزنید. تا رسیدن اطلاعات، مهلت تحویل متوقف می‌ماند."
                ),
                "waiting",
            ),
        ),
    ),
    (
        _("تعویض یا بازپرداخت"),
        ORDER_WORK,
        (
            (
                _("شناسه‌ی پشتیبانی را از مشتری بگیرید و سفارشش را پیدا کنید."),
                "support",
            ),
            (
                _(
                    "در صفحه‌ی سفارش، کنار همان محصول «درخواست تعویض» را بزنید و آن را با دلیلش"
                    " ثبت کنید."
                ),
                "",
            ),
            (
                _("محصول جدید بدهید، یا درخواست را با نوشتن دلیل رد کنید."),
                "claims",
            ),
            (
                _(
                    "اگر پول باید برگردد، از «کارهای دیگر این محصول»، «لغو و بازپرداخت» را بزنید."
                    " بعد از واریز، شماره‌ی پیگیری بانک را ثبت کنید."
                ),
                "refunds",
            ),
        ),
    ),
    (
        _("وقتی قیمت یا موجودی تأمین‌کننده عوض می‌شود"),
        (),
        (
            (
                _(
                    "قیمت تأمین هر پلن متصل، با قیمت امروز تأمین‌کننده و نرخ تتر، خودش به‌روز می‌شود."
                    " فقط نرخ تتر را هر روز خودتان ثبت کنید."
                ),
                "rate",
            ),
            (
                _(
                    "اگر تأمین‌کننده‌ی اصلی تمام کند، پلن از جایگزین بعدی و با قیمت او تأمین می‌شود."
                    " اصلی که دوباره موجود شد، پلن باز از خودش تأمین می‌شود."
                ),
                "",
            ),
            (
                _(
                    "اگر هیچ تأمین‌کننده‌ای موجود نداشته باشد، یا قیمت تأمین از قیمت فروش بیشتر شود،"
                    " فروش پلن خودش متوقف می‌شود. این پلن‌ها در «نیازمند بررسی» هستند و با رفع مشکل،"
                    " فروششان خودش دوباره شروع می‌شود."
                ),
                "problems",
            ),
            (
                _(
                    "قیمت فروش سایت خودش عوض نمی‌شود. اگر پلن ضرر می‌دهد، بازش کنید و قیمت فروش را"
                    " بیشتر کنید، یا فروش با ضرر را همان‌جا تأیید کنید."
                ),
                "",
            ),
            (
                _("برای پیدا کردن قیمت بهتر، پیشنهادهای همه‌ی تأمین‌کننده‌ها را کنار هم ببینید."),
                "compare",
            ),
        ),
    ),
)
# Whether only the owner meets the word, the word, what it means here.
WORDS: tuple[tuple[bool, Any, Any], ...] = (
    (False, _("محصول"), _("چیزی که مشتری در فروشگاه می‌بیند و صفحه‌ی خودش را دارد.")),
    (
        False,
        _("پلن"),
        _("هر مدت یا نسخه از یک محصول که قیمت خودش را دارد، مثل «۱ ماهه» و «۳ ماهه»."),
    ),
    (False, _("پیش‌نویس"), _("محصولی که هنوز منتشر نشده است و مشتری آن را نمی‌بیند.")),
    (
        False,
        _("مهلت تحویل"),
        _(
            "تا این زمان باید محصول را تحویل بدهید. در تعطیلی فروشگاه و تا وقتی منتظر اطلاعات مشتری"
            " هستید، متوقف می‌ماند."
        ),
    ),
    (
        False,
        _("شناسه‌ی پشتیبانی"),
        _(
            "کدی از ۱۲ حرف و عدد که هر سفارش دارد. مشتری آن را در صفحه‌ی سفارشش می‌بیند و برای شما می‌فرستد."
        ),
    ),
    (True, _("تأمین‌کننده"), _("فروشنده‌ای که محصول را از او می‌خرید.")),
    (True, _("پیشنهاد"), _("یک ردیف از فهرست قیمت تأمین‌کننده، با قیمت و موجودی خودش.")),
    (
        True,
        _("اتصال"),
        _(
            "وصل بودن یک پیشنهاد به یک پلن. هر پلن می‌تواند یک تأمین‌کننده‌ی اصلی و چند جایگزین"
            " داشته باشد."
        ),
    ),
    (
        True,
        _("برآورد"),
        _(
            "سود پیشنهادی که با پلن فرق دارد و هنوز منتظر تأیید شماست. تا تأییدش نکنید، پلن از آن"
            " فروخته نمی‌شود."
        ),
    ),
    (
        True,
        # The label of the plan's own field adds «(تومان)» to the bare word.
        pgettext_lazy("word", "قیمت تأمین"),
        _(
            "پولی که برای خرید هر عدد از پلن می‌دهید. در پلن متصل، از قیمت تأمین‌کننده می‌آید و"
            " خودش به‌روز می‌شود. در بقیه‌ی پلن‌ها خودتان آن را در فرم پلن می‌نویسید."
        ),
    ),
    (
        True,
        _("فهرست قدیمی"),
        _("فهرست قیمتی که بیشتر از ۶ ساعت از دریافتش گذشته است و باید به‌روز شود."),
    ),
)


def panel_guide_view(request: HttpRequest) -> TemplateResponse:
    context = admin.site.each_context(request)
    jobs = panel_jobs(request)
    by_key = {job["key"]: job for job in jobs}
    ways = [
        {
            "title": title,
            "steps": [
                {"text": text, "job": by_key.get(key)}
                for text, key in steps
                if not key or key in by_key
            ],
        }
        for title, rights, steps in WAYS
        if steps[0][1] in by_key and request.user.has_perms(rights)
    ]
    groups = [
        {
            "title": group["title"],
            "pages": [
                {
                    "title": item["title"],
                    "about": item["about"],
                    "link": str(item["link"]),
                    "jobs": [
                        job
                        for job in jobs
                        if job["page"] == str(item["link"]) and job["url"] != job["page"]
                    ],
                }
                for item in group["items"]
                if item["has_permission"]
            ],
        }
        for group in context["sidebar_navigation"]
    ]
    return TemplateResponse(
        request,
        "admin/guide.html",
        {
            **context,
            "title": _("راهنمای پنل"),
            "ways": ways,
            "groups": [group for group in groups if group["pages"]],
            "words": [
                (word, meaning)
                for owner_only, word, meaning in WORDS
                if not owner_only or request.user.is_superuser
            ],
        },
    )
