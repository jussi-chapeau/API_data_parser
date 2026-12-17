#!/usr/bin/env python3
"""Sync Backoffice /route into Supabase `public.routes` -- the ONLY writer since 2026-12-15.

Spec: docs/api/BACKOFFICE_ROUTE_ENDPOINT.md. Runs from GitHub Actions
(.github/workflows/routes-sync.yml): daily at 02:00 UTC over a rolling 45-day window, and by
hand (workflow_dispatch) for backfills. Stdlib only, so the Action installs nothing.

WHY THE N8N WORKFLOW WAS RETIRED (2026-12-15). The backend shipped the rename `internalCost`
(euros) -> `internalCostCents` (cents, string). The N8N "Routes Sync" workflow still read
`d.internalCost`, got `undefined`, and wrote NULL into the cost column every night. 39 of 64
routes had no cost, 32 routes that exist on `orders` were never in the table at all, and
`sync_log.started_at` was NULL on every row, so a dead sync and a quiet one looked the same.

THE UNIT TRAP, STILL HANDLED. `cost_cents()` reads BOTH shapes and always stores cents:

    internalCostCents present -> take as cents          contract_version='internalCostCents'
    internalCost present      -> euros, multiply by 100 contract_version='internalCost_eur'

THE 32 ROUTES THAT EXIST ON `orders` BUT NOT HERE CANNOT BE FETCHED FROM THIS SIDE. Measured
2026-12-15: `/route` by date returns nothing dated before 2026-08-05 in any window from 2024 on,
`/route/{id}` is 403 and `?routeId=` is 400. Their orders are dated 2026-05-04..2026-08-05, so
they are a backend index gap (docs/STATUS.md: `backfill_route_gsi2pk.py` never confirmed in
production). BACKFILL_START stays 2026-05-01 so they appear the day the backend fixes it.

Verified live 2026-12-15: every route now carries `internalCostCents`; the euro branch is kept
so a rollback upstream cannot silently reintroduce the 100x error, and `contract_version`
makes whichever shape arrived observable in the data.

totalSales IS DELIBERATELY NOT READ. It is a snapshot the backend does not recompute when
orders are added to a route, so it drifts from the orders table. `total_sales_cents` is written
NULL explicitly (decision 2026-12-15) so the 25 September figures cannot be read as current.
No margin is computed either: internal cost is free text staff copy from a partner invoice with
unverified VAT status. include=stops,orders (live since 2026-12) is probed once per run for
observability but NOT requested: nothing from it is stored, and `stops` carries addresses.

Usage:
  export BACKOFFICE_API_URL=... BACKOFFICE_API_KEY=... SUPABASE_URL=... SUPABASE_SERVICE_KEY=...
  python3 scripts/sync_routes.py --dry-run              # full backfill window, writes nothing
  python3 scripts/sync_routes.py --days 45              # what the schedule runs
  python3 scripts/sync_routes.py --start 2026-05-01     # explicit window
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

CHUNK_DAYS = 30
MAX_TRIES = 4
WORKFLOW = "routes-sync"
BACKFILL_START = "2026-05-01"   # see docstring: the API serves nothing before 2026-08-05 (yet)
LOOKAHEAD_DAYS = 14             # routes are dated by service day and exist before it arrives


def api(base: str, key: str, params: dict, timeout: int = 120):
    url = f"{base.rstrip('/')}/route?{urllib.parse.urlencode(params)}"
    for attempt in range(1, MAX_TRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"x-api-key": key})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8")), None
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8")[:200]
            if e.code == 400:
                return None, body          # contract error: do not retry
            if attempt == MAX_TRIES:
                return None, f"{e.code} {body}"
        except Exception as e:
            if attempt == MAX_TRIES:
                return None, str(e)
        time.sleep(1.5 * attempt)
    return None, "exhausted"


def supports_include(base: str, key: str, day: str) -> bool:
    """One probe per run. 400 means the breakdown PR has not landed yet."""
    _, err = api(base, key, {"start_date": day, "end_date": day, "include": "orders"})
    return err is None


def cost_cents(route: dict) -> tuple[int | None, str]:
    """Return (cents, contract_version). Handles both sides of the rename."""
    if route.get("internalCostCents") is not None:
        try:
            return int(Decimal(str(route["internalCostCents"]))), "internalCostCents"
        except (InvalidOperation, ValueError):
            return None, "internalCostCents"
    raw = route.get("internalCost")
    if raw is None:
        return None, "internalCost_eur"
    try:
        # euros, possibly decimal -- never int() the string, that truncates 786.3 to 786
        return int((Decimal(str(raw)) * 100).to_integral_value()), "internalCost_eur"
    except (InvalidOperation, ValueError):
        return None, "internalCost_eur"


def supa(url: str, key: str, path: str, body=None, prefer: str = "", method: str = "POST"):
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if prefer:
        headers["Prefer"] = prefer
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{url.rstrip('/')}/rest/v1/{path}", data=data,
                                 method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def existing_route_ids(su: str, sk: str) -> set[str]:
    rows = supa(su, sk, "routes?select=route_id&limit=100000", method="GET") or []
    return {r["route_id"] for r in rows}


def fetch_routes(base, key, start: date, end: date) -> tuple[list, list]:
    """Base response only. `include=stops,orders` is deliberately NOT requested: nothing from
    the breakdown is stored, and `stops` carries customer addresses that have no business
    passing through a GitHub Actions runner for nothing. Add it back only with a GDPR review."""
    routes, failures = [], []
    cur = start
    while cur <= end:
        stop = min(cur + timedelta(days=CHUNK_DAYS - 1), end)
        p = {"start_date": cur.isoformat(), "end_date": stop.isoformat()}
        data, err = api(base, key, p)
        if err:
            failures.append(f"{cur.isoformat()}..{stop.isoformat()}: {err}")
        else:
            routes.extend(data or [])
        cur = stop + timedelta(days=1)
    return routes, failures


def to_row(r: dict, now: str) -> tuple[dict, str]:
    cc, ver = cost_cents(r)
    order_ids = r.get("orderIds") or []
    wh_ids = r.get("warehouseOrderIds") or []
    return {
        "route_id": r.get("routeId"),
        "date": r.get("date"),
        "hub_id": r.get("hubId"),
        "partner": r.get("partner"),
        # NULL on purpose: totalSales is a stale snapshot (see module docstring). Writing the
        # NULL, rather than omitting the key, clears the values an earlier version stored.
        "total_sales_cents": None,
        "internal_cost_cents": cc,
        "order_ids": order_ids,
        "warehouse_order_ids": wh_ids,
        "order_count": len(order_ids),
        "warehouse_count": len(wh_ids),
        "contract_version": ver,
        "synced_at": now,
    }, ver


def log_row(started: datetime, status: str, date_range: str, rows: int, details: dict,
            error: str | None = None) -> dict:
    return {"workflow": WORKFLOW, "started_at": started.isoformat(),
            "completed_at": datetime.now(timezone.utc).isoformat(), "date_range": date_range,
            "rows_upserted": rows, "status": status, "error_message": error, "details": details}


def run(args, base, key, su, sk, started: datetime) -> int:
    end = date.fromisoformat(args.end) if args.end else date.today() + timedelta(days=LOOKAHEAD_DAYS)
    start = end - timedelta(days=args.days) if args.days else date.fromisoformat(args.start)
    date_range = f"{start.isoformat()} to {end.isoformat()}"
    print(f"window: {date_range}")

    inc = supports_include(base, key, end.isoformat())   # observability only, see fetch_routes
    print(f"include=orders supported by the API: {inc}  (recorded in sync_log.details, not used)")

    routes, failures = fetch_routes(base, key, start, end)
    print(f"routes fetched: {len(routes)}   failed windows: {len(failures)}")
    for f in failures:
        print(f"   FAILED {f}", file=sys.stderr)

    now = datetime.now(timezone.utc).isoformat()
    rows, versions = [], {}
    for r in routes:
        row, ver = to_row(r, now)
        if row["route_id"]:
            rows.append(row)
            versions[ver] = versions.get(ver, 0) + 1
    print(f"contract versions seen: {versions}")
    if "internalCost_eur" in versions:
        print("WARNING: the API sent euro `internalCost` on some routes -- the backend rename "
              "has regressed; cents were converted, check contract_version.", file=sys.stderr)
    no_cost = [r["route_id"] for r in rows if r["internal_cost_cents"] is None]
    print(f"routes without a cost in the API response: {len(no_cost)}")

    details = {"routes_fetched": len(rows), "contract_versions": versions,
               "failed_windows": failures, "include_supported": inc, "no_cost": len(no_cost)}
    if su and sk:
        have = existing_route_ids(su, sk)
        new = sorted(r["route_id"] for r in rows if r["route_id"] not in have)
        details["routes_new"] = len(new)
        print(f"already in routes: {len(rows) - len(new)}   new: {len(new)}")
        for rid in new:
            print(f"   NEW {rid}")
    else:
        print("(set SUPABASE_URL/SUPABASE_SERVICE_KEY to see which routes are new)")

    status = "partial" if failures else "success"
    if args.dry_run:
        print("DRY RUN -- nothing written. sync_log row would be:")
        print(json.dumps(log_row(started, status, date_range, len(rows), details), indent=1))
        return 0

    for i in range(0, len(rows), 200):
        supa(su, sk, "routes?on_conflict=route_id", rows[i:i + 200],
             "resolution=merge-duplicates,return=minimal")
    supa(su, sk, "sync_log", [log_row(started, status, date_range, len(rows), details,
                                      "; ".join(failures) or None)], "return=minimal")
    print(f"upserted {len(rows)} routes; sync_log row written ({status}).")
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=BACKFILL_START, help="first service date (inclusive)")
    ap.add_argument("--end", default=None, help=f"last service date; default today+{LOOKAHEAD_DAYS}")
    ap.add_argument("--days", type=int, default=None, help="rolling window: start = end - N days")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    started = datetime.now(timezone.utc)

    base, key = os.environ.get("BACKOFFICE_API_URL"), os.environ.get("BACKOFFICE_API_KEY")
    su, sk = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_KEY")
    if not (base and key):
        print("ERROR: BACKOFFICE_API_URL and BACKOFFICE_API_KEY required.", file=sys.stderr)
        return 2
    if not args.dry_run and not (su and sk):
        print("ERROR: SUPABASE_URL and SUPABASE_SERVICE_KEY required.", file=sys.stderr)
        return 2
    try:
        return run(args, base, key, su, sk, started)
    except Exception as e:                       # noqa: BLE001 -- the failure must reach sync_log
        traceback.print_exc()
        if not args.dry_run:
            try:
                supa(su, sk, "sync_log", [log_row(started, "failed", "", 0, {}, f"{type(e).__name__}: {e}"[:500])],
                     "return=minimal")
            except Exception as e2:              # noqa: BLE001
                print(f"ERROR: could not write sync_log failure row: {e2}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
