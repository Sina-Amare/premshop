"""Assign the existing catalogue by use while keeping the four category URLs."""

from django.db import migrations

from apps.catalog.search import normalize_for_search

CATEGORIES = [
    ("media", "فیلم، سریال و ویدئو", "play", "berry", "cinema"),
    ("music", "موسیقی", "music", "plum", "headphones"),
    ("content-creation", "تولید محتوا", "frame", "teal", "studio"),
    ("ai", "هوش مصنوعی", "ai", "cobalt", "robot"),
    ("dev", "برنامه‌نویسی", "code", "graphite", "terminal"),
    ("gaming", "بازی", "game", "olive", "controller"),
    ("gift", "گیفت کارت", "gift", "forest", "present"),
]

# Only these products move to another main category. Uncategorized additions
# in a shop's own catalogue keep whatever was assigned to them before.
MAIN = {
    "spotify-premium": ("media", "music"),
    "apple-music": ("media", "music"),
    "adobe-cc": ("dev", "content-creation"),
    "midjourney": ("ai", "content-creation"),
    "runway": ("ai", "content-creation"),
    "playstation-gift-card": ("gift", "gaming"),
    "steam-gift-card": ("gift", "gaming"),
    "xbox-gift-card": ("gift", "gaming"),
}
ADDITIONAL = {
    "youtube-premium": ("music",),
    "chatgpt-plus": ("dev",),
    "claude-pro": ("dev",),
    "gemini-advanced": ("content-creation", "dev"),
    "github-copilot": ("ai",),
    "midjourney": ("ai",),
    "runway": ("ai",),
    "playstation-gift-card": ("gift",),
    "steam-gift-card": ("gift",),
    "xbox-gift-card": ("gift",),
}
LEGACY = {"media", "ai", "dev", "gift"}
OLD_MEDIA_DESCRIPTION = "موسیقی و فیلم، روی اکانت خودتان یا اکانت آماده."
MEDIA_DESCRIPTION = "اشتراک سرویس‌های تماشای فیلم، سریال و ویدئو."


def refresh_search(products, categories):
    changed = []
    for product in products.filter(category_id__in=categories).select_related("category"):
        product.search_text = normalize_for_search(
            f"{product.name} {product.short_description} {product.aliases} {product.category.name}"
        )
        changed.append(product)
    products.bulk_update(changed, ["search_text"])


def forward(apps, schema_editor):
    db = schema_editor.connection.alias
    Category = apps.get_model("catalog", "Category")
    Product = apps.get_model("catalog", "Product")
    products = Product.objects.using(db)
    categories = Category.objects.using(db)
    if not categories.filter(slug__in=LEGACY).exists():
        return

    by_slug = {}
    by_pk = {}
    for order, (slug, name, icon, tone, art) in enumerate(CATEGORIES):
        values = dict(name=name, sort_order=order, icon=icon, tone=tone, art=art)
        if slug == "media":
            values["description"] = MEDIA_DESCRIPTION
        category, created = categories.get_or_create(slug=slug, defaults=values)
        if created:
            category.taxonomy_rollback = {
                "created": {"slug": slug, "description": "", **values},
            }
        elif slug in LEGACY:
            if slug == "media" and category.description not in ("", OLD_MEDIA_DESCRIPTION):
                del values["description"]
            category.taxonomy_rollback = {
                "fields": {
                    field: [getattr(category, field), value]
                    for field, value in values.items()
                    if getattr(category, field) != value
                }
            }
            for field, value in values.items():
                setattr(category, field, value)
        by_slug[slug] = category
        by_pk[category.pk] = category

    memberships = Product.additional_categories.through.objects.using(db)
    changed = []
    for product in products.filter(slug__in=MAIN.keys() | ADDITIONAL.keys()):
        original = by_pk.get(product.category_id)
        move = MAIN.get(product.slug)
        if move and original and original.slug == move[0]:
            product.category_id = by_slug[move[1]].pk
            original.taxonomy_rollback.setdefault("moved", []).append(
                [product.pk, product.category_id]
            )
            changed.append(product)
        for slug in ADDITIONAL.get(product.slug, ()):
            target = by_slug[slug]
            if target.pk != product.category_id:
                relation, created = memberships.get_or_create(
                    product_id=product.pk, category_id=target.pk
                )
                if created:
                    target.taxonomy_rollback.setdefault("added", []).append(relation.pk)
    products.bulk_update(changed, ["category"])
    categories.bulk_update(
        by_slug.values(),
        ["name", "sort_order", "icon", "tone", "art", "description", "taxonomy_rollback"],
    )
    refresh_search(products, by_pk)


def backward(apps, schema_editor):
    db = schema_editor.connection.alias
    Category = apps.get_model("catalog", "Category")
    Product = apps.get_model("catalog", "Product")
    products = Product.objects.using(db)
    categories = Category.objects.using(db)
    memberships = Product.additional_categories.through.objects.using(db)
    seeded = list(categories.exclude(taxonomy_rollback={}))
    for category in seeded:
        state = category.taxonomy_rollback
        for pk, assigned in state.get("moved", ()):
            products.filter(pk=pk, category_id=assigned).update(category_id=category.pk)
        memberships.filter(category_id=category.pk, pk__in=state.get("added", ())).delete()
        updates = {
            field: old
            for field, (old, assigned) in state.get("fields", {}).items()
            if getattr(category, field) == assigned
        }
        categories.filter(pk=category.pk).update(**updates, taxonomy_rollback={})
    for category in seeded:
        initial = category.taxonomy_rollback.get("created")
        if (
            initial
            and all(getattr(category, field) == value for field, value in initial.items())
            and not (
                category.intro
                or category.intro_html
                or category.seo_title
                or category.seo_description
            )
            and not products.filter(category=category).exists()
            and not memberships.filter(category=category).exists()
        ):
            categories.filter(pk=category.pk).delete()
    refresh_search(products, [category.pk for category in seeded])


class Migration(migrations.Migration):
    dependencies = [("catalog", "0039_category_memberships_and_theme")]
    operations = [migrations.RunPython(forward, backward)]
