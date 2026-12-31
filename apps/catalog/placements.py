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
        "پیش‌نویس: فقط در پنل دیده می‌شود. منتشرشده: مشتری آن را در سایت می‌بیند. "
        "ناموجود: در فهرست‌ها نیست و مشتری نمی‌تواند بخرد، ولی اگر صفحه‌اش کامل "
        "باشد، لینکش باز می‌شود."
    )


def field_placements(model: str) -> dict[str, tuple[str, str, bool]]:
    """Per field: its place in the preview, the words for it, and whether the form shows them."""
    groups = {
        "product": [
            (
                "category",
                "card",
                _("مسیر بالای صفحه‌ی محصول و رنگ آن صفحه از دسته‌بندی اصلی می‌آید."),
            ),
            ("additional_categories", "", _("محصول در فهرست این دسته‌بندی‌ها هم دیده می‌شود.")),
            ("brand_colour", "card", _("این رنگ در پس‌زمینه‌ی کارت محصول دیده می‌شود.")),
            ("card_tags", "card", _("روی کارت محصول، زیر نام آن دیده می‌شود.")),
            ("name,image", "header", _("بالای صفحه‌ی محصول و کارت محصول")),
            ("slug", "", _("اگر «نام در لینک» را عوض کنید، لینک قبلی محصول دیگر باز نمی‌شود.")),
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
                    "مشتری این متن را در بخش «پیش از خرید» می‌بیند. اگر نکته‌ای "
                    "ندارد، «موضوعیت ندارد» بنویسید تا چیزی نشان داده نشود."
                ),
            ),
            ("important_note", "important-note", _("بالای دکمه‌ی خرید در صفحه‌ی محصول")),
            ("official_price_image", "official-price", _("کنار قیمت رسمی، بالای دکمه‌ی خرید")),
            ("time_sensitive", "", _("مشتری این را در سایت نمی‌بیند.")),
            (
                "facts_checked_on",
                "",
                _("فقط در پنل دیده می‌شود و هنگام انتشار محصول به کار می‌آید."),
            ),
            (
                "aliases",
                "",
                _("مشتری با این نام‌ها هم محصول را پیدا می‌کند، ولی آن‌ها را در صفحه نمی‌بیند."),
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
                    "مشتری این را هنگام انتخاب پلن می‌بیند. قیمت تخفیفی فقط در زمان "
                    "تخفیف نشان داده می‌شود."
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
                _(
                    "قیمت ماهانه در سایت و تاریخ پایان اشتراک هنگام تحویل از روی این عدد "
                    "حساب می‌شود."
                ),
            ),
            (
                "price_confirmed_at",
                "",
                _("فقط در پنل دیده می‌شود و زمان آخرین بررسی قیمت را نشان می‌دهد."),
            ),
            (
                "delivery_type,delivery_hours,warranty,renewable",
                "facts",
                _("خلاصه‌ی شرایط و توضیح تحویل در صفحه‌ی محصول"),
            ),
            ("delivery_note", "questions", _("خلاصه‌ی شرایط و توضیح تحویل در صفحه‌ی محصول")),
            ("refund_note,usage_notes", "before-buying", _("بخش «پیش از خرید» در صفحه‌ی محصول")),
            ("important_note", "important-note", _("بالای دکمه‌ی خرید در صفحه‌ی محصول")),
            ("official_price_usd", "official-price", _("کنار قیمت ما، بالای دکمه‌ی خرید")),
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
                "kind,title,body,image,image_alt,image_2,image_2_alt,image_3,image_3_alt,sort_order",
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
                _("اگر «نام در لینک» را عوض کنید، لینک قبلی دسته‌بندی دیگر باز نمی‌شود."),
            ),
            (
                "sort_order",
                "navigation",
                _("دسته‌بندی وقتی در منو می‌آید که محصول منتشرشده داشته باشد."),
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
