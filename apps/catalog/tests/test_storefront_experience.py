from django.urls import reverse


def test_shared_shell_names_the_brand_and_keeps_real_destinations(client, db):
    response = client.get(reverse("home"))
    body = response.content.decode()
    hero = body.split('class="v-hero__copy"', 1)[1].split('class="v-hero__actions"', 1)[0]
    assert "اشتراک دلاری" in hero and "پرداخت تومانی" in hero
    # The owner's ruling: the home page introduces the shop, never one product.
    assert not any(name in hero for name in ("ChatGPT", "Gemini", "Claude", "Spotify"))
    assert "اشتراک ابزارهای هوش مصنوعی" in body
    assert 'class="v-search"' in body
    assert 'href="/faq/"' in body
    assert 'name="q"' in body
    assert "storefront/icon.html" not in body
    assert "/preview-assets/" not in body
    assert "آزمایش ریل" not in body


def test_delivery_facts_and_answer_remain_without_a_jump_link(client, db):
    from apps.catalog.models import Category, Product

    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    product = Product.objects.create(
        category=category, name="ChatGPT Plus", slug="chatgpt-plus", status="active"
    )
    body = client.get(product.get_absolute_url()).content.decode()
    assert 'class="v-delivery-details"' not in body
    assert '<a href="#delivery">تا' not in body
    assert 'id="delivery"' in body


def test_orbit_takes_the_interleaved_shelfs_first_twelve_in_fixed_queries(client, db):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.catalog.models import Category, Product

    categories = [
        Category.objects.create(name=f"گروه {i}", slug=f"group-{i}", sort_order=i) for i in range(3)
    ]
    expected = []
    for i in range(10):
        for category in categories:
            expected.append(
                Product.objects.create(
                    category=category,
                    name=f"Service {category.pk}-{i}",
                    slug=f"service-{category.pk}-{i}",
                    status="active",
                ).pk
            )
    Product.objects.create(category=categories[0], name="Draft", slug="draft", status="draft")
    Product.objects.create(
        category=categories[0], name="Unavailable", slug="unavailable", status="unavailable"
    )
    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("home"))
    # The shelf's first twelve, departments taking turns.
    assert [p.pk for p in response.context["orbit"]] == expected[:12]
    # Includes legal-page navigation, the scheduled banner and the header's product menu.
    assert len(queries) == 10
    body = response.content.decode()
    assert body.count('<li class="po-node') == 12


def test_the_home_showcase_uses_a_self_hosted_deferred_script(client, db):
    from apps.catalog.models import Category, Product

    category = Category.objects.create(name="هوش مصنوعی", slug="ai")
    Product.objects.create(
        category=category, name="ChatGPT Plus", slug="chatgpt-plus", status="active"
    )
    body = client.get(reverse("home")).content.decode()
    head = body.split("</head>", 1)[0]
    assert 'rel="expect"' not in head
    assert 'id="orbit-placed"' not in body
    assert 'src="/static/js/hero-showcase.js" defer' in body
    assert body.index('src="/static/js/search.js" defer') < body.index(
        'src="/static/js/hero-showcase.js" defer'
    )
    assert body.index('src="/static/js/rails.js" defer') < body.index(
        'src="/static/js/hero-showcase.js" defer'
    )


def test_an_empty_home_page_omits_the_showcase_script_and_renders_one_empty_notice(client, db):
    empty = client.get(reverse("home")).content.decode()
    assert 'rel="expect"' not in empty
    assert "hero-showcase" not in empty
    assert empty.count("فعلاً محصولی برای فروش نداریم.") == 1
