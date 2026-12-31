#!/usr/bin/env python3
"""
query_status.py - print the current validation buckets straight from the DB.

Same rollup the monthly reminder e-mail is built from (known_supported /
known_unsupported / unknown), queryable on demand:

  python scripts/query_status.py                       # all buckets, text
  python scripts/query_status.py --state known_unsupported
  python scripts/query_status.py --distro ubuntu
  python scripts/query_status.py --format json
  python scripts/query_status.py --skus                # per-SKU rows, not the rollup
  python scripts/query_status.py --format markdown --out STATUS.md   # repo status page
  python scripts/query_status.py --product azfilesauth   # one package (default: every enabled one)

Each package (scripts/products.yaml) has its own verdicts, so the report has
one section per package. With --format json and more than one package the
output is {package: buckets}; with one package it is the buckets themselves.

Needs no Azure credentials - it only reads the SQLite DB (DB_PATH env var or
marketplace.db in the repo root).
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

import aznfs_support
import db_manager
import products
import status_rollup

STATES = ("known_supported", "known_unsupported", "pending_publish", "unknown")
_TITLES = {
    "known_supported": "Known supported",
    "known_unsupported": "Known unsupported",
    "pending_publish": "Awaiting manual publish",
    "unknown": "Unknown / not yet validated",
}
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_db_path() -> str:
    return os.environ.get("DB_PATH", os.path.join(_PROJECT_ROOT, "marketplace.db"))


def _fmt(value) -> str:
    return ", ".join(value) if isinstance(value, (list, tuple, set)) else str(value)


def load_buckets(
    db_path: str,
    states: tuple[str, ...] = STATES,
    distro: str = "",
    include_excluded: bool = False,
    product: str = products.LEGACY,
) -> dict[str, list[dict]]:
    """Return {state: [distro rollup, ...]} for the requested states of ``product``."""
    records = db_manager.get_all_records(db_path, product)
    buckets = status_rollup.buckets_by_state(records, in_scope_only=not include_excluded,
                                             product=product)
    needle = distro.casefold()
    return {
        state: [
            row for row in buckets.get(state, [])
            if needle in (row.get("distro_label") or "").casefold()
        ]
        for state in states
    }


def matching_skus(
    db_path: str,
    states: tuple[str, ...] = STATES,
    distro: str = "",
    include_excluded: bool = False,
    product: str = products.LEGACY,
) -> list[dict]:
    """Return the individual SKU rows behind ``product``'s buckets."""
    records = db_manager.get_all_records(db_path, product)
    if not include_excluded:
        records = status_rollup.exclude_distros(records, status_rollup.prefixes_from_env())
        # Match the buckets: a distro the pipeline will never validate should
        # not reappear once you drill into its SKUs.
        records = [r for r in records if aznfs_support.row_supported(r, product)]
    needle = distro.casefold()
    wanted = set(states)
    rows = []
    for record in records:
        state = record.get("validated") or "unknown"
        bucket = state if state in STATES else "unknown"
        if bucket not in wanted:
            continue
        if needle and needle not in (record.get("distro_label") or "").casefold():
            continue
        rows.append(
            {
                "distro_label": record.get("distro_label", ""),
                "state": state,
                "publisher": record.get("publisher", ""),
                "image": record.get("image", ""),
                "sku": record.get("sku", ""),
                "version": record.get("version", ""),
                "architecture": record.get("architecture", ""),
                "last_validated_version": record.get("last_validated_version", ""),
                "last_validated": record.get("last_validated", ""),
                "reason": record.get("reason", ""),
            }
        )
    rows.sort(key=lambda r: (r["distro_label"], r["architecture"], r["sku"]))
    return rows


def render_text(buckets: dict[str, list[dict]], package: str = "AzNFS") -> str:
    total_distros = sum(len(rows) for rows in buckets.values())
    total_skus = sum(row.get("sku_count", 0) for rows in buckets.values() for row in rows)
    lines = [
        f"{package} validation status: {total_distros} distro release(s) "
        f"across {total_skus} SKU(s)",
        "",
    ]
    for state, rows in buckets.items():
        lines.append(f"[{_TITLES.get(state, state)}] ({len(rows)})")
        if not rows:
            lines.append("  (none)")
        for row in rows:
            line = (
                f"  - {row.get('distro_label')} ({row.get('architecture')}) "
                f"({row.get('image')} {row.get('version')}; "
                f"{_fmt(row.get('publishers', []))}; "
                f"{row.get('sku_count')} SKU(s))"
            )
            if state in status_rollup.REASON_STATES and row.get("reason"):
                line += f" -- {row['reason']}"
            lines.append(line)
            if state in status_rollup.REASON_STATES:
                for reason, group in status_rollup.group_skus_by_reason(
                        status_rollup.reason_bearing_skus(row.get("skus"))):
                    for s in group:
                        lines.append(f"      * {status_rollup.sku_label(s)}")
                    if reason:
                        lines.append(f"        -- {reason}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _sku_cell(row: dict) -> str:
    """Why this release is in its bucket, per image.

    The group holds every SKU of the release, passing ones included, so only the
    SKUs whose own state carries a reason are named -- listing the rest would
    imply they failed too.
    """
    skus = status_rollup.reason_bearing_skus(row.get("skus"))
    if not skus:
        return row.get("reason") or "-"
    parts = []
    for reason, group in status_rollup.group_skus_by_reason(skus):
        labels = ", ".join(f"`{status_rollup.sku_label(s)}`" for s in group)
        parts.append(f"{labels} — {reason}" if reason else labels)
    return "<br>".join(parts)


def _utc_stamp(moment: datetime) -> str:
    """Format as UTC, so the "UTC" suffix is true for any caller's datetime."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def render_markdown(
    buckets: dict[str, list[dict]], generated_at: datetime | None = None,
    package: str = "AzNFS",
) -> str:
    total_distros = sum(len(rows) for rows in buckets.values())
    total_skus = sum(row.get("sku_count", 0) for rows in buckets.values() for row in rows)
    counts = " | ".join(
        f"**{_TITLES.get(state, state)}:** {len(rows)}" for state, rows in buckets.items()
    )
    stamp = _utc_stamp(generated_at or datetime.now(timezone.utc))
    out = [
        f"# {package} validation status",
        "",
        f"{total_distros} distro release(s) across {total_skus} marketplace SKU(s).",
        "",
        counts,
        "",
        # A timestamp is the only freshness marker this has: the report lives in
        # a run summary, so there is no commit date to read it from.
        "_Generated from the validation database by the AzFiles validation pipeline at "
        f"{stamp}. "
        "Do not edit by hand._",
        "",
    ]
    for state, rows in buckets.items():
        out += [f"## {_TITLES.get(state, state)} ({len(rows)})", ""]
        if not rows:
            out += ["_None._", ""]
            continue
        actionable = state in status_rollup.REASON_STATES
        header = "| Distro | Arch | Image validated | Version | Publishers | SKUs |"
        divider = "| --- | --- | --- | --- | --- | ---: |"
        if actionable:
            header += " Reason |"
            divider += " --- |"
        out += [header, divider]
        for row in rows:
            line = (
                f"| {row.get('distro_label', '')} | {row.get('architecture', '')} "
                f"| `{row.get('image', '')}` | {row.get('version', '')} "
                f"| {_fmt(row.get('publishers', []))} | {row.get('sku_count', 0)} |"
            )
            if actionable:
                line += f" {_sku_cell(row)} |"
            out.append(line)
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def render_sku_text(rows: list[dict], package: str = "AzNFS") -> str:
    if not rows:
        return "No matching SKUs.\n"
    lines = [f"{len(rows)} SKU(s) ({package}):", ""]
    for row in rows:
        line = (
            f"  - [{row['state']}] {row['distro_label']} ({row['architecture']}) "
            f"{row['publisher']}/{row['image']}/{row['sku']} {row['version']}"
        )
        if row.get("last_validated_version"):
            line += f"; validated {package} {row['last_validated_version']}"
        if row.get("reason"):
            line += f" -- {row['reason']}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=default_db_path(), help="SQLite DB path (default: $DB_PATH or ./marketplace.db)")
    parser.add_argument("--state", action="append", choices=STATES, help="Limit to a bucket (repeatable)")
    parser.add_argument("--distro", default="", help="Case-insensitive distro-label substring filter")
    parser.add_argument("--format", choices=("text", "json", "markdown"), default="text")
    parser.add_argument("--out", default="", help="Write to this file instead of stdout (e.g. STATUS.md)")
    parser.add_argument("--skus", action="store_true", help="List individual SKUs instead of the distro rollup")
    parser.add_argument("--include-excluded", action="store_true", help="Include distros dropped by EXCLUDED_DISTRO_PREFIXES")
    parser.add_argument("--product", default="",
                        help="Comma-separated packages from scripts/products.yaml (default: every enabled package)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not os.path.exists(args.db):
        print(f"Database not found: {args.db}", file=sys.stderr)
        return 2
    states = tuple(args.state) if args.state else STATES
    try:
        selected = products.select(args.product)
    except (KeyError, ValueError) as exc:
        print(f"Bad --product: {exc}", file=sys.stderr)
        return 2

    results: dict = {}
    parts: list[str] = []
    for product in selected:
        if args.skus:
            rows = matching_skus(args.db, states, args.distro, args.include_excluded, product.name)
            results[product.name] = rows
            parts.append(render_sku_text(rows, product.display_name))
        else:
            buckets = load_buckets(args.db, states, args.distro, args.include_excluded, product.name)
            results[product.name] = buckets
            if args.format == "markdown":
                parts.append(render_markdown(buckets, package=product.display_name))
            else:
                parts.append(render_text(buckets, product.display_name))
    if args.format == "json":
        payload = next(iter(results.values())) if len(results) == 1 else results
        rendered = json.dumps(payload, indent=2)
    else:
        rendered = "\n".join(parts)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        print(f"Wrote {args.out}")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
