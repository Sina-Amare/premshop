"""Where each editable catalog value appears or changes behavior."""

from django.utils.translation import gettext as _

# Explanations that say what a value does, not only where it shows: they stay on the form,
# where the plain places are said by the preview itself.
EFFECTS = {
    "product.usage_notes",
    "plans.sale_price",
    "plan.sale_price",
    "category.name",
    "category.description",
    "category.sort_order",
}


def status_meaning() -> str:
    return _(
        "پیش‌نویس فقط در پنل دیده می‌شود. منتشرشده روی سایت و در فهرست‌هاست. "
        "ناموجود در فهرست‌ها نمی‌آید؛ صفحه‌اش باز می‌ماند، ولی خریدش ممکن نیست."
    )


def field_placements(model: str) -> dict[str, tuple[str, str, bool]]:
    """Per field: its place in the preview, the words for it, and whether the form shows them."""
    groups = {
        "product": [
            ("category", "card", _("دسته‌بندی اصلی، مسیر بالای صفحه و رنگ آن را مشخص می‌کند.")),
            ("additional_categories", "", _("محصول در فهرست این دسته‌بندی‌ها هم دیده می‌شود.")),
            ("brand_colour", "card", _("این رنگ در پس‌زمینه‌ی کارت محصول دیده می‌شود.")),
            ("card_tags", "card", _("روی کارت محصول، زیر نام آن دیده می‌شود.")),
            ("name,image", "header", _("بالای صفحه‌ی محصول و کارت محصول")),
            ("slug", "", _("با تغییر نام در لینک، لینک قبلی محصول از کار می‌افتد.")),
            (
                "status",
                "",
                status_meaning(),
            ),
            (
                "delivery_type,warranty,renewable,delivery_hours",
                "facts",
                _("خلاصه‌ی شرایط و توضیح تحویل در صفحه‌ی محصول"),
            ),
            ("delivery_note", "questions", _("خلاصه‌ی شرایط و توضیح تحویل در صفحه‌ی محصول")),
            (
                "short_description",
                "introduction",
                _("معرفی کوتاه زیر نام محصول، که توضیح پیش‌فرض در نتایج جستجو هم هست."),
            ),
            (
                "usage_notes,refund_note",
                "before-buying",
                _(
                    "این متن در بخش «پیش از خرید» صفحه‌ی محصول دیده می‌شود. اگر خالی باشد یا "
                    "«موضوعیت ندارد» باشد، نمایش داده نمی‌شود."
                ),
            ),
            ("time_sensitive", "", _("هنگام انتشار اثر دارد و روی سایت چیزی نشان نمی‌دهد.")),
            (
                "facts_checked_on",
                "",
                _("فقط در پنل دیده می‌شود و هنگام انتشار محصول به کار می‌آید."),
            ),
            (
                "aliases",
                "",
                _(
                    "با این نام‌ها هم محصول در جستجوی سایت پیدا می‌شود. روی صفحه نمایش داده "
                    "نمی‌شود."
                ),
            ),
            (
                "seo_title,seo_description",
                "seo",
                _("پیش‌نمایش نتیجه‌ی جستجو. متن نهایی را موتور جستجو انتخاب می‌کند."),
            ),
        ],
        "plan": [
            ("product", "header", _("این پلن زیر همین محصول می‌آید.")),
            (
                "title,sale_price,promo_price,promo_starts_at,promo_ends_at,is_available,stock_quantity",
                "plans",
                _(
                    "در بخش انتخاب پلن صفحه‌ی محصول دیده می‌شود. قیمت تخفیفی فقط در بازه‌ی خودش "
                    "نشان داده می‌شود."
                ),
            ),
            (
                "max_quantity",
                "quantity",
                _("حداکثر تعداد و اطلاعات لازم برای پلن انتخاب‌شده"),
            ),
            (
                "input_type,telegram_required,customer_input_label",
                "customer-input",
                _("حداکثر تعداد و اطلاعات لازم برای پلن انتخاب‌شده"),
            ),
            (
                "duration_days",
                "",
                _("مدت واقعی اشتراک در محاسبه‌ی قیمت ماهانه و ثبت سفارش استفاده می‌شود."),
            ),
            (
                "price_confirmed_at",
                "",
                _("فقط در پنل دیده می‌شود و زمان آخرین بررسی قیمت را نشان می‌دهد."),
            ),
            ("sort_order", "plans", _("ترتیب پلن‌ها در صفحه‌ی محصول")),
        ],
        "specs": [
            (
                "title,value",
                "specs",
                _("این ردیف‌ها در جدول مشخصات صفحه‌ی محصول دیده می‌شود."),
            ),
            (
                "is_key",
                "header",
                _("مشخصه‌ای که «نمایش بالای صفحه» دارد، کنار نام محصول هم دیده می‌شود."),
            ),
            ("sort_order", "specs", _("ترتیب ردیف‌های جدول مشخصات")),
        ],
        "sections": [
            (
                "kind,title,body,image,image_alt,sort_order",
                "sections",
                _(
                    "همین بخش در توضیحات محصول. «پیش از خرید» جای ثابت دارد و بقیه به ترتیب شما نمایش داده می‌شود."
                ),
            ),
            ("video,poster", "", _("ویدیو و تصویر روی آن بعد از ذخیره در همین بخش دیده می‌شود.")),
        ],
        "questions": [
            (
                "question,answer,sort_order",
                "questions",
                _("همین سؤال و جواب در سؤال‌های پرتکرار محصول"),
            ),
        ],
        "category": [
            (
                "icon,tone,art",
                "category",
                _("آیکون، رنگ و طرح دسته‌بندی در سایت."),
            ),
            (
                "name,intro",
                "category",
                _("بالای صفحه‌ی دسته‌بندی دیده می‌شود. نام در منوی سایت هم می‌آید."),
            ),
            (
                "description",
                "category",
                _(
                    "اگر «متن معرفی» یا «توضیح در نتایج جستجو» خالی باشد، همین متن جای آن را "
                    "می‌گیرد."
                ),
            ),
            (
                "slug",
                "",
                _("با تغییر نام در لینک، لینک قبلی دسته‌بندی از کار می‌افتد."),
            ),
            (
                "sort_order",
                "navigation",
                _("دسته فقط وقتی در منو می‌آید که محصول منتشرشده داشته باشد."),
            ),
            (
                "seo_title,seo_description",
                "seo",
                _("پیش‌نمایش نتیجه‌ی جستجو. متن نهایی را موتور جستجو انتخاب می‌کند."),
            ),
        ],
    }
    result: dict[str, tuple[str, str, bool]] = {}
    for group_name in (
        model,
        *(("plan", "specs", "sections", "questions") if model == "product" else ()),
    ):
        prefix = "plans" if group_name == "plan" and model == "product" else group_name
        for names, target, description in groups[group_name]:
            for name in names.split(","):
                field = f"{prefix}.{name}"
                result[field] = (target, description, not target or field in EFFECTS)
    return result
