"""A delete page without the tables Django builds for many-to-many fields."""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest
from unfold.admin import ModelAdmin


class HideLinkRows(ModelAdmin):
    """The confirmation lists every row a delete takes with it, one per permission or
    category link too, printed as «User_user_permissions object (207)» under a model name
    Django builds from the table's English name. They go with their owner; none is a
    choice to review."""

    def get_deleted_objects(self, objs: Any, request: HttpRequest) -> Any:
        tree, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        links = [
            field.remote_field.through
            for field in self.model._meta.many_to_many
            if field.remote_field.through._meta.auto_created
        ]
        marks = tuple(f"{link._meta.object_name} object" for link in links)

        def kept(items: list[Any]) -> list[Any]:
            # A row's children follow it as a list, so they go with it.
            out: list[Any] = []
            dropped = False
            for item in items:
                if isinstance(item, list):
                    if not dropped:
                        out.append(kept(item))
                    continue
                dropped = any(mark in item for mark in marks)
                if not dropped:
                    out.append(item)
            return out

        for link in links:
            counts.pop(link._meta.verbose_name_plural, None)
        return kept(tree), counts, perms_needed, protected
