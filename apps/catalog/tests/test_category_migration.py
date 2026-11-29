import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)
BEFORE = [("catalog", "0038_voice_review_help")]
AFTER = [("catalog", "0040_catalogue_by_use")]


def migrate(target):
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return executor.loader.project_state(target).apps


def test_category_migration_preserves_original_assignments_on_reversal():
    apps = migrate(BEFORE)
    Category = apps.get_model("catalog", "Category")
    Product = apps.get_model("catalog", "Product")
    media = Category.objects.create(slug="media", name="Original media", description="Owner copy")
    ai = Category.objects.create(slug="ai", name="Original AI")
    custom = Category.objects.create(slug="custom", name="Custom")
    spotify = Product.objects.create(slug="spotify-premium", name="Spotify Premium", category=media)
    youtube = Product.objects.create(slug="youtube-premium", name="YouTube Premium", category=media)
    midjourney = Product.objects.create(slug="midjourney", name="Midjourney", category=ai)
    other = Product.objects.create(slug="other", name="Other", category=custom)
    try:
        for _ in range(2):
            apps = migrate(AFTER)
            categories = apps.get_model("catalog", "Category").objects
            products = apps.get_model("catalog", "Product").objects
            assert products.get(pk=spotify.pk).category.slug == "music"
            assert products.get(pk=youtube.pk).category_id == media.pk
            assert list(
                products.get(pk=youtube.pk).additional_categories.values_list("slug", flat=True)
            ) == ["music"]
            assert products.get(pk=midjourney.pk).category.slug == "content-creation"
            assert products.get(pk=midjourney.pk).status == midjourney.status
            assert products.get(pk=other.pk).category_id == custom.pk
            assert categories.get(pk=media.pk).description == "Owner copy"

            apps = migrate(BEFORE)
            categories = apps.get_model("catalog", "Category").objects
            products = apps.get_model("catalog", "Product").objects
            assert set(categories.values_list("slug", flat=True)) == {"media", "ai", "custom"}
            assert categories.get(pk=media.pk).name == "Original media"
            assert products.get(pk=spotify.pk).category_id == media.pk
            assert products.get(pk=midjourney.pk).category_id == ai.pk
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
