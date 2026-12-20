"""Run the isolated Huey consumer for supplier catalog refresh jobs."""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand
from huey.consumer_options import ConsumerConfig, OptionParserHandler


class Command(BaseCommand):
    help = "Run the isolated Huey consumer for read-only supplier catalog refreshes."
    _type_map: dict[str, Any] = {"int": int, "float": float}

    def add_arguments(self, parser: Any) -> None:
        option_handler = OptionParserHandler()
        groups = (
            option_handler.get_logging_options(),
            option_handler.get_worker_options(),
            option_handler.get_scheduler_options(),
        )
        for option_list in groups:
            for short, full, kwargs in option_list:
                if short == "-v":
                    full = "--huey-verbose"
                    short = "-V"
                if "type" in kwargs:
                    kwargs["type"] = self._type_map[kwargs["type"]]
                kwargs.setdefault("default", None)
                parser.add_argument(full, short, **kwargs)

    def handle(self, *args: Any, **options: Any) -> None:
        from apps.catalog.supplier_queue import SUPPLIER_HUEY

        consumer_options: dict[str, Any] = {}
        supplier_huey_cfg = getattr(settings, "SUPPLIER_HUEY", None)
        if isinstance(supplier_huey_cfg, dict):
            consumer_options.update(supplier_huey_cfg.get("consumer", {}))

        for key, value in options.items():
            if value is not None:
                consumer_options[key] = value

        logger = logging.getLogger("huey")
        config = ConsumerConfig(**consumer_options)
        config.validate()
        if not logger.handlers:
            config.setup_logger(logger)

        consumer = SUPPLIER_HUEY.create_consumer(**config.values)
        consumer.run()
