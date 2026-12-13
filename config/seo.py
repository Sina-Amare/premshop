"""Crawler entry points composed from each app's public pages."""

# Only constructs XML from public URLs; no XML input is parsed.
from xml.etree.ElementTree import Element, SubElement, tostring  # nosec B405

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.urls import reverse

from apps.catalog.models import Category, Product, category_product_count
from apps.cms.models import Page


def sitemap(request: HttpRequest) -> HttpResponse:
    paths = [reverse("home"), reverse("faq")]
    categories = Category.objects.annotate(product_count=category_product_count(public_only=True))
    paths += [
        reverse("category", args=[category.slug])
        for category in categories.filter(product_count__gt=0)
    ]
    paths += [product.get_absolute_url() for product in Product.objects.public_pages()]
    paths += [page.get_absolute_url() for page in Page.objects.filter(is_published=True)]
    root = Element("urlset", xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")
    for path in paths:
        SubElement(SubElement(root, "url"), "loc").text = settings.SITE_URL + path
    return HttpResponse(
        tostring(root, encoding="utf-8", xml_declaration=True), content_type="application/xml"
    )


def robots(request: HttpRequest) -> HttpResponse:
    agents = (
        "*",
        "Googlebot",
        "Bingbot",
        "GPTBot",
        "OAI-SearchBot",
        "ChatGPT-User",
        "ClaudeBot",
        "Google-Extended",
        "CCBot",
        "PerplexityBot",
    )
    groups = [f"User-agent: {agent}\nAllow: /\n" for agent in agents]
    return HttpResponse(
        "\n".join(groups) + f"\nSitemap: {settings.SITE_URL}/sitemap.xml\n",
        content_type="text/plain",
    )
