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

from apps.catalog.dashboard import panel_jobs
from apps.core.admin_site import guide_anchor

# What to do, and the job that opens the page for it. A step this account may not do is left
# out, and so is a way whose first step it may not do.
WAYS: tuple[tuple[Any, tuple[tuple[Any, str], ...]], ...] = (
    (
        _("محصول جدید، از ساخت تا فروش"),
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
                _("برای هر پلن تأمین‌کننده انتخاب کنید تا سود آن حساب شود."),
                "offers",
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
                    "اگر اطلاعاتی از مشتری لازم است و نرسیده، سفارش در این فهرست می‌ماند و مهلت تحویل آن"
                    " نمی‌گذرد."
                ),
                "waiting",
            ),
        ),
    ),
    (
        _("تعویض یا بازپرداخت"),
        (
            (
                _("شناسه‌ی پشتیبانی را از مشتری بگیرید و سفارشش را پیدا کنید."),
                "support",
            ),
            (
                _(
                    "در صفحه‌ی سفارش، «کارهای دیگر این محصول» را باز کنید و درخواست تعویض را با"
                    " دلیلش ثبت کنید."
                ),
                "",
            ),
            (
                _("محصول جدید بدهید، یا درخواست را با نوشتن دلیل رد کنید."),
                "claims",
            ),
            (
                _(
                    "اگر پول باید برگردد، خرید همان محصول را لغو کنید. بعد از واریز، شماره‌ی"
                    " پیگیری بانک را ثبت کنید."
                ),
                "refunds",
            ),
        ),
    ),
    (
        _("وقتی قیمت تأمین‌کننده عوض می‌شود"),
        (
            (
                _("پلن‌هایی را ببینید که سود یا موجودی‌شان مشکل پیدا کرده است."),
                "problems",
            ),
            (
                _("پلن را باز کنید و قیمت امروز تأمین‌کننده را با قیمت فروش خودتان مقایسه کنید."),
                "",
            ),
            (
                _(
                    "قیمت جدید را در بخش «ثبت قیمت پلن» ثبت کنید. قیمت فروش سایت هیچ‌وقت خودکار"
                    " عوض نمی‌شود."
                ),
                "",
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
            "زمانی که محصول باید تا آن تحویل شود. در تعطیلی فروشگاه و تا وقتی منتظر اطلاعات مشتری"
            " هستید، نمی‌گذرد."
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
            "وصل بودن یک پیشنهاد به یک پلن. هر پلن یک تأمین‌کننده‌ی اصلی دارد و می‌تواند جایگزین هم"
            " داشته باشد."
        ),
    ),
    (
        True,
        _("برآورد"),
        _("قیمت امروز یک پیشنهاد به تومان. با تغییر نرخ تتر یا قیمت تأمین‌کننده عوض می‌شود."),
    ),
    (
        True,
        _("قیمت تأمین"),
        _("هزینه‌ی خرید پلن که خودتان ثبت کرده‌اید. تا دوباره ثبت نکنید، عوض نمی‌شود."),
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
        for title, steps in WAYS
        if steps[0][1] in by_key
    ]
    groups = [
        {
            "title": group["title"],
            "pages": [
                {
                    "title": item["title"],
                    "about": item["about"],
                    "link": str(item["link"]),
                    "anchor": guide_anchor(item["link"]),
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
