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
                _("محصول را اضافه کنید. مشتری آن را فقط بعد از انتشار می‌بیند."),
                "add_product",
            ),
            (
                _(
                    "در همان صفحه، در بخش «پلن‌ها و قیمت»، برای هر مدت یا نسخه یک پلن با قیمت فروش"
                    " خودش بسازید. اگر گارانتی یا تحویل یک پلن فرق دارد، در «شرایط این پلن» بنویسید."
                ),
                "",
            ),
            (
                _(
                    "محصول را ذخیره کنید و زیر هر پلن «انتخاب تأمین‌کننده» را بزنید. "
                    "قیمت تأمین و موجودی پلن از پیشنهادی می‌آید که وصل می‌کنید. اگر "
                    "مدت یا نوع تحویل آن پیشنهاد با پلن فرق داشته باشد، باید یک بار "
                    "تأییدش کنید. اگر پلنی را خودتان از جای دیگری می‌خرید، تأمین‌کننده "
                    "لازم نیست. لینک صفحه‌ی خرید و قیمت تأمینش را در فرم پلن بنویسید."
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
                _("سفارش را باز کنید. اطلاعاتی که مشتری داده و فرم همان کار در همان صفحه است."),
                "",
            ),
            (
                _(
                    "محصول را تهیه کنید و اطلاعات تحویل را بنویسید. پیش از ثبت، متنی را که مشتری"
                    " می‌بیند مرور می‌کنید."
                ),
                "",
            ),
            (
                _(
                    "اگر جیمیل یا نام کاربری کم یا اشتباه است، زیر فرم تحویل «اطلاعات فعال‌سازی"
                    " کم یا اشتباه است» را باز کنید و برای مشتری بنویسید چه چیزی را درست کند."
                    " مهلت تحویل وقتی ادامه پیدا می‌کند که اطلاعات برسد."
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
                    "درخواستی که خود مشتری ثبت کرده، در صفحه‌ی سفارش باز است. اگر مشکل را در"
                    " تلگرام گفته، کنار همان محصول «ثبت مشکل مشتری یا اصلاح اطلاعات تحویل» را باز"
                    " کنید و آن را با دلیلش ثبت کنید."
                ),
                "",
            ),
            (
                _("یا محصول جدید بدهید، یا درخواست را رد کنید و دلیلش را برای مشتری بنویسید."),
                "claims",
            ),
            (
                _(
                    "اگر پول باید برگردد، «لغو و بازپرداخت» را انتخاب کنید."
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
                    "قیمت تأمین پلن را خود پنل از قیمت تأمین‌کننده و نرخ تتر حساب "
                    "می‌کند. شما فقط نرخ تتر را هر روز ثبت کنید."
                ),
                "rate",
            ),
            (
                _(
                    "اگر تأمین‌کننده‌ی اصلی موجودی نداشته باشد، پلن از جایگزین بعدی "
                    "و با قیمت او تأمین می‌شود. هر وقت اصلی دوباره موجود شد، پلن به "
                    "او برمی‌گردد. اگر گارانتی یا شرایط آن‌ها یکی نیست، در صفحه‌ی تأمین پلن "
                    "برای هر کدام جدا بنویسید تا سایت همان را به مشتری بگوید."
                ),
                "",
            ),
            (
                _(
                    "اگر هیچ تأمین‌کننده‌ای موجودی نداشته باشد یا فروش پلن ضرر بدهد، "
                    "فروشش خودکار متوقف می‌شود و پلن به «نیازمند بررسی» می‌رود. بعد "
                    "از رفع مشکل، فروش خودکار شروع می‌شود. پلنی که حداقل سود دارد "
                    "به‌خاطر قیمت متوقف نمی‌شود."
                ),
                "problems",
            ),
            (
                _(
                    "قیمت فروش پلنی که حداقل سود دارد، اگر لازم باشد خودش بالا می‌رود "
                    "و به شما خبر می‌دهیم. پایین آوردنش با شماست. قیمت بقیه‌ی پلن‌ها را "
                    "فقط خودتان عوض می‌کنید. اگر یکی از آن‌ها ضرر می‌دهد، قیمتش را بالا "
                    "ببرید یا فروش با ضرر را تأیید کنید."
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
    (
        False,
        _("محصول"),
        _("چیزی که می‌فروشید، مثل ChatGPT Plus. هر محصول در سایت صفحه‌ی خودش را دارد."),
    ),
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
            "محصول را باید تا این زمان تحویل بدهید. روزهای تعطیلی و زمانی که منتظر "
            "اطلاعات مشتری هستید، حساب نمی‌شود."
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
            "یعنی پلن را با این پیشنهاد تأمین می‌کنید. هر پلن یک تأمین‌کننده‌ی اصلی "
            "دارد و می‌تواند چند جایگزین هم داشته باشد."
        ),
    ),
    (
        True,
        _("برآورد"),
        _(
            "سودی که با یک پیشنهاد تأییدنشده حساب شده است. آن پیشنهاد کمی با پلن فرق "
            "دارد و اول باید تأییدش کنید."
        ),
    ),
    (
        True,
        # The label of the plan's own field adds «(تومان)» to the bare word.
        pgettext_lazy("word", "قیمت تأمین"),
        _(
            "پولی که خودتان برای خرید هر عدد می‌دهید. اگر پلن تأمین‌کننده دارد، این "
            "مبلغ از او می‌آید و خودکار به‌روز می‌شود. اگر ندارد، خودتان در فرم پلن "
            "بنویسید."
        ),
    ),
    (
        True,
        pgettext_lazy("word", "حداقل سود"),
        _(
            "کمترین سودی که از هر فروش می‌خواهید. اگر قیمت تأمین بالا برود و سود از این "
            "کمتر شود، قیمت فروش خودش بالا می‌رود و به شما خبر می‌دهیم. با ارزان شدن تأمین، "
            "قیمت خودش پایین نمی‌آید و خودتان می‌توانید کمش کنید."
        ),
    ),
    (
        True,
        _("فهرست قدیمی"),
        _("فهرستی که بیشتر از ۶ ساعت است به‌روز نشده."),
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
