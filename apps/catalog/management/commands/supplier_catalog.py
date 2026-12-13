"""Read or refresh the cached supplier catalog snapshot from the command line."""

from __future__ import annotations

import json
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser

from apps.catalog import supplier_feed


def _escape_terminal_text(value: Any) -> str:
    """Escape control characters so untrusted supplier text cannot forge rows or ANSI sequences."""
    out: list[str] = []
    for ch in str(value):
        code = ord(ch)
        if ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        elif ch in ("\u2028", "\u2029"):
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    return "".join(out)


def _write_human_line(stdout: Any, line: str) -> None:
    encoding = getattr(stdout, "encoding", None)
    if encoding:
        try:
            line.encode(encoding)
        except UnicodeEncodeError, LookupError:
            line = line.encode(encoding, errors="backslashreplace").decode(encoding)
    stdout.write(line)


class Command(BaseCommand):
    help = "Read the cached supplier catalog (no supplier HTTP) or trigger one live refresh."

    def add_arguments(self, parser: CommandParser) -> None:
        subparsers = parser.add_subparsers(dest="subcommand", required=True)

        read_parser = subparsers.add_parser(
            "read",
            help="Read the cached PostgreSQL snapshot without calling the supplier API.",
        )
        read_parser.add_argument("--supplier", default=supplier_feed.SNAPSHOT_KEY)
        read_parser.add_argument("--section", default="all")
        read_parser.add_argument("--search", default="")
        read_parser.add_argument(
            "--stock",
            default="all",
            choices=["all", "available", "in_stock", "manual", "out_of_stock", "unknown"],
        )
        read_parser.add_argument(
            "--warranty",
            default="all",
            choices=["all", *supplier_feed.WARRANTY_LABELS.keys()],
        )
        read_parser.add_argument("--type", dest="product_type", default="all")
        read_parser.add_argument(
            "--sort",
            default="supplier",
            choices=["supplier", "sold", "price_asc", "price_desc", "stock", "name"],
        )
        read_parser.add_argument("--rate", default=None)
        read_parser.add_argument("--limit", type=int, default=0)
        read_parser.add_argument("--json", action="store_true", dest="as_json")

        refresh_parser = subparsers.add_parser(
            "refresh",
            help="Fetch a fresh snapshot from the configured supplier endpoint.",
        )
        refresh_parser.add_argument(
            "--allow-drop",
            action="store_true",
            help="Confirm replacing the cached snapshot even when item count drops over 50%%.",
        )
        refresh_parser.add_argument("--json", action="store_true", dest="as_json")

    def handle(self, *args: Any, **options: Any) -> None:
        if options["subcommand"] == "read":
            self._handle_read(options)
        else:
            self._handle_refresh(options)

    def _handle_read(self, options: dict[str, Any]) -> None:
        snapshot = supplier_feed.get_snapshot(key=options["supplier"])
        use_override = options["rate"] is not None
        rate_override: int | None = None
        if use_override:
            try:
                rate_override = supplier_feed.parse_toman_rate(str(options["rate"]))
            except ValidationError as exc:
                raise CommandError(" ".join(exc.messages)) from None

        items, _ = supplier_feed.query_snapshot_items(
            snapshot,
            section=options["section"],
            q=options["search"],
            stock=options["stock"],
            warranty=options["warranty"],
            product_type=options["product_type"],
            sort=options["sort"],
            rate_override=rate_override,
            use_rate_override=use_override,
        )
        limit = int(options["limit"] or 0)
        if limit > 0:
            items = items[:limit]

        effective_rate = (
            rate_override
            if use_override
            else (
                int(snapshot.usdt_rate_toman)
                if snapshot is not None and snapshot.usdt_rate_toman is not None
                else None
            )
        )

        if options["as_json"]:
            payload = {
                "fetched_at": (
                    snapshot.fetched_at.isoformat()
                    if snapshot is not None and snapshot.fetched_at is not None
                    else None
                ),
                "currency": snapshot.currency if snapshot is not None else "",
                "item_count": snapshot.item_count if snapshot is not None else 0,
                "matched_count": len(items),
                "usdt_rate_toman": effective_rate,
                "last_error_code": snapshot.last_error_code if snapshot is not None else "",
                "items": [
                    {
                        "product_id": item["product_id"],
                        "source_index": item["source_index"],
                        "name": item["name"],
                        "description": item["description"],
                        "product_type": item["product_type"],
                        "price_amount": item["price_amount"],
                        "price_currency": item["price_currency"],
                        "estimated_toman": item["estimated_toman"],
                        "stock_status": item["stock_status"],
                        "available": item["available"],
                        "sold": item["sold"],
                        "section_key": item["section_key"],
                        "warranty_bucket": item["warranty_bucket"],
                        "warranty_min_days": item["warranty_min_days"],
                        "warranty_summary": item["warranty_summary"],
                        "promotions": item["promotions"],
                        "purchase_requirements": item["purchase_requirements"],
                    }
                    for item in items
                ],
            }
            self.stdout.write(json.dumps(payload, ensure_ascii=True))
            return

        if snapshot is None or not snapshot.items:
            self.stdout.write("No cached supplier snapshot.")
            return
        _write_human_line(
            self.stdout,
            f"Snapshot: {snapshot.item_count} items ({_escape_terminal_text(snapshot.currency)}), "
            f"matched {len(items)}, rate={effective_rate or 'unset'}",
        )
        for item in items:
            est = (
                f" (~{item['estimated_toman']:,} toman)"
                if item["estimated_toman"] is not None
                else ""
            )
            stock = (
                str(item["available"])
                if item["stock_status"] == "in_stock"
                else _escape_terminal_text(item["stock_status"])
            )
            _write_human_line(
                self.stdout,
                f"{_escape_terminal_text(item['product_id'])} | {item['section_key']} | "
                f"${item['price_amount']}{est} | stock={stock} | "
                f"warranty={item['warranty_bucket']} | {_escape_terminal_text(item['name'])}",
            )

    def _handle_refresh(self, options: dict[str, Any]) -> None:
        try:
            snapshot = supplier_feed.refresh_snapshot(allow_drop=bool(options["allow_drop"]))
        except supplier_feed.SupplierFeedError as exc:
            wait = f" (wait {exc.wait_seconds}s)" if exc.wait_seconds else ""
            raise CommandError(f"Supplier refresh failed [{exc.code}]{wait}") from None
        if options["as_json"]:
            self.stdout.write(
                json.dumps(
                    {
                        "fetched_at": (
                            snapshot.fetched_at.isoformat() if snapshot.fetched_at else None
                        ),
                        "item_count": snapshot.item_count,
                        "currency": snapshot.currency,
                    },
                    ensure_ascii=True,
                )
            )
            return
        self.stdout.write(
            f"Refreshed supplier snapshot: {snapshot.item_count} items ({snapshot.currency})."
        )
