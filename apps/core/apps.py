from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.core"
    label = "core"
    verbose_name = _("فروشگاه")

    def ready(self) -> None:
        from huey.contrib.djhuey import HUEY

        from apps.core import workers
        from apps.core.staticfiles import serve_static_like_nginx

        serve_static_like_nginx()
        workers.leave_traces(HUEY, workers.ORDERS)
