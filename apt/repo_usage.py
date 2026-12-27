#!/usr/bin/env python3
"""Query Cloudflare Workers Analytics Engine for APT & Pacman repository usage.

Reads zero-PII aggregate download metrics recorded by `repo-worker/src/index.ts`
into dataset `headless_phone_repo_usage`:
  - Total package downloads & egress by repository (`apt` vs `pacman`)
  - Top packages & versions (`headless-phone-kernel-*`, `headless-phone-device-*`, `headless-phone-system`, `btop`)
  - Downloads grouped by device codename (`raven`, `rango`, `flame`, `pdx223`, ...)
  - Edge cache HIT ratio vs R2 MISSes

Requires environment variables:
  CLOUDFLARE_ACCOUNT_ID (or R2_ACCOUNT_ID)
  CLOUDFLARE_API_TOKEN  (token with Account Analytics: Read)

Zero third-party dependencies (Python 3.11+ stdlib only).

License: AGPL-3.0-only
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any

DEFAULT_DATASET = "headless_phone_repo_usage"
_IDENT_RE = re.compile(r"^[A-Za-z0-9_]+$")


def build_queries(dataset: str, days: int) -> dict[str, str]:
    if not _IDENT_RE.fullmatch(dataset):
        raise ValueError(f"invalid Analytics Engine dataset name: {dataset!r}")
    if days < 1 or days > 90:
        raise ValueError("--days must be between 1 and 90")
    window = f"timestamp >= NOW() - INTERVAL '{days}' DAY"
    return {
        "by_repo": (
            f"SELECT blob1 AS repo, "
            f"SUM(_sample_interval) AS requests, "
            f"SUM(IF(blob7 = 'GET' AND blob2 IN ('deb', 'pkg') AND double1 = 200, _sample_interval, 0)) AS pkg_downloads, "
            f"SUM(IF(blob7 = 'GET' AND blob2 IN ('deb', 'pkg') AND double1 = 206, _sample_interval, 0)) AS partial_downloads, "
            f"SUM(double2 * _sample_interval) AS bytes_sent "
            f"FROM {dataset} WHERE {window} GROUP BY repo ORDER BY pkg_downloads DESC"
        ),
        "by_package": (
            f"SELECT blob1 AS repo, blob3 AS package, blob4 AS version, blob5 AS device, "
            f"SUM(IF(double1 = 200, _sample_interval, 0)) AS downloads, "
            f"SUM(IF(double1 = 206, _sample_interval, 0)) AS partial_downloads, "
            f"SUM(double2 * _sample_interval) AS bytes_sent "
            f"FROM {dataset} "
            f"WHERE {window} AND blob7 = 'GET' AND blob2 IN ('deb', 'pkg') AND double1 IN (200, 206) "
            f"GROUP BY repo, package, version, device ORDER BY downloads DESC LIMIT 50"
        ),
        "by_device": (
            f"SELECT blob5 AS device, blob1 AS repo, "
            f"SUM(IF(double1 = 200, _sample_interval, 0)) AS downloads, "
            f"SUM(IF(double1 = 206, _sample_interval, 0)) AS partial_downloads, "
            f"SUM(double2 * _sample_interval) AS bytes_sent "
            f"FROM {dataset} "
            f"WHERE {window} AND blob7 = 'GET' AND blob2 IN ('deb', 'pkg') AND double1 IN (200, 206) AND blob5 != '' "
            f"GROUP BY device, repo ORDER BY downloads DESC"
        ),
        "cache_efficiency": (
            f"SELECT blob8 AS cache_status, "
            f"SUM(_sample_interval) AS requests, "
            f"SUM(double2 * _sample_interval) AS bytes_sent "
            f"FROM {dataset} WHERE {window} GROUP BY cache_status ORDER BY requests DESC"
        ),
    }


def run_sql_query(account_id: str, api_token: str, sql: str, *, timeout: float = 30.0) -> list[dict[str, Any]]:
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/analytics_engine/sql"
    req = urllib.request.Request(
        url,
        data=sql.encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "text/plain; charset=utf-8",
            "User-Agent": "headless-phone-repo-usage/1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Cloudflare Analytics SQL API HTTP {exc.code}: {body[:400]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error querying Cloudflare Analytics SQL API: {exc.reason}") from exc
    data = payload.get("data")
    if not isinstance(data, list):
        raise RuntimeError(f"unexpected Analytics Engine response: {payload!r}")
    return data


def _fmt_bytes(n: float | int) -> str:
    val = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{int(n)} B"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report Cloudflare R2 APT & Pacman repository usage.")
    parser.add_argument("--days", type=int, default=30, help="Lookback window in days (1–90, default: 30)")
    parser.add_argument("--dataset", default=DEFAULT_DATASET, help=f"Analytics Engine dataset (default: {DEFAULT_DATASET})")
    parser.add_argument("--account-id", default=os.environ.get("CLOUDFLARE_ACCOUNT_ID") or os.environ.get("R2_ACCOUNT_ID", ""))
    parser.add_argument("--json", action="store_true", help="Emit raw JSON report")
    parser.add_argument("--print-sql", action="store_true", help="Print SQL queries without calling the API")
    args = parser.parse_args(argv)

    queries = build_queries(args.dataset, args.days)
    if args.print_sql:
        for name, sql in queries.items():
            print(f"-- {name}\n{sql};\n")
        return 0

    api_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not args.account_id.strip() or not api_token:
        parser.error("CLOUDFLARE_ACCOUNT_ID (or --account-id) and CLOUDFLARE_API_TOKEN are required")

    report: dict[str, Any] = {"days": args.days, "dataset": args.dataset}
    for name, sql in queries.items():
        report[name] = run_sql_query(args.account_id.strip(), api_token, sql)

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"=== headless-phone Repository Usage (last {args.days} days) ===\n")
    print("By repository:")
    for row in report["by_repo"]:
        print(
            f"  {row.get('repo', '?'):8s}  requests={int(float(row.get('requests', 0))):>8d}  "
            f"pkg_downloads={int(float(row.get('pkg_downloads', 0))):>7d}  "
            f"partial={int(float(row.get('partial_downloads', 0))):>6d}  "
            f"transfer={_fmt_bytes(float(row.get('bytes_sent', 0)))}"
        )
    print("\nBy device:")
    for row in report["by_device"]:
        print(
            f"  {row.get('device', '?'):10s} ({row.get('repo', '?'):6s})  "
            f"downloads={int(float(row.get('downloads', 0))):>7d}  "
            f"transfer={_fmt_bytes(float(row.get('bytes_sent', 0)))}"
        )
    print("\nTop packages:")
    for row in report["by_package"][:20]:
        print(
            f"  [{row.get('repo', '?'):6s}] {row.get('package', '?')}={row.get('version', '?')}  "
            f"downloads={int(float(row.get('downloads', 0))):>6d}  "
            f"transfer={_fmt_bytes(float(row.get('bytes_sent', 0)))}"
        )
    print("\nCache efficiency:")
    for row in report["cache_efficiency"]:
        print(
            f"  {row.get('cache_status', '?'):14s}  requests={int(float(row.get('requests', 0))):>8d}  "
            f"transfer={_fmt_bytes(float(row.get('bytes_sent', 0)))}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
