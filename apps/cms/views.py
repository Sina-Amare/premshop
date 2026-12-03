from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.cache import patch_cache_control

from apps.cms.models import Page


def page(request: HttpRequest, slug: str) -> HttpResponse:
    return page_response(
        request, get_object_or_404(Page.objects.filter(is_published=True), slug=slug)
    )


def page_response(request: HttpRequest, obj: Page) -> HttpResponse:
    """A page as the shop shows it; a draft only in the panel's preview."""
    response = render(request, "cms/page.html", {"page": obj, "preview": not obj.is_published})
    if not obj.is_published:
        patch_cache_control(response, private=True, no_store=True)
        response["X-Robots-Tag"] = "noindex, nofollow"
    return response
