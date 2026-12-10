"""Static files as runserver and the test live server serve them, with nginx's header."""

from django.contrib.staticfiles import handlers
from django.http import FileResponse, HttpRequest, HttpResponse


class StaticFilesHandler(handlers.StaticFilesHandler):
    """The header `deploy/nginx/premshop.conf` adds: the panel's preview frame has an
    opaque origin, and a browser fetches fonts in CORS mode."""

    def serve(self, request: HttpRequest) -> HttpResponse | FileResponse:
        response = super().serve(request)
        response["Access-Control-Allow-Origin"] = "*"
        return response


def serve_static_like_nginx() -> None:
    # Both look the class up by this name when they start, after the apps are ready.
    handlers.StaticFilesHandler = StaticFilesHandler  # type: ignore[misc]
