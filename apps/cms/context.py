from django.http import HttpRequest
from django.utils.functional import SimpleLazyObject

from apps.cms.models import Page


def navigation(request: HttpRequest) -> dict[str, object]:
    def published() -> list[Page]:
        try:
            return list(Page.objects.filter(is_published=True).only("slug", "title"))
        except Exception:  # noqa: BLE001 — navigation must not break an error page.
            return []

    # Lazy: only the shop's footer prints them, and a panel page renders several templates.
    return {"legal_pages": SimpleLazyObject(published)}
