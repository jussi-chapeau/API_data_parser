#!/usr/bin/env python3
"""Sync Backoffice GET /ledger into Supabase `core.ledger_orders` + `core.ledger_rows`.

Spec: docs/api/BACKOFFICE_LEDGER_ENDPOINT.md. Schema: supabase/migrations/061_ledger.sql.
Runs hourly from .github/workflows/ledger-sync.yml for the current and the previous month.

HOW A MONTH IS WALKED. `period=YYYY-MM&lookback=0&limit=500&include_voided=true`, then follow
`cursor` until it is null. Three things the API does that look like bugs and are not:
  - a page can hold 0 orders while `cursor` is still set (orders with no rows are dropped from
    the page but counted in `orders_in_range`) -- never stop on an empty page;
  - the cursor is a position, not a bookmark: an order can repeat across pages -- de-dup by
    `order_id`, last page wins;
  - the default `lookback=6` times out at API Gateway's 29 s (504). Retrying as-is never helps.
    This script passes `lookback=0` and treats 504 as a stop, not a retry.

WHAT IS COPIED. An allowlist of named fields, nothing else. The order's `sk` (a customer key),
the rows' `notes` and `edits` text, `meta` and the `invoice` record are not read and cannot
leak through a new upstream field. Money stays integer cents.

THE CHECK. In --dry-run (and by default on a write run) the month's walked rows are compared
with `view=totals` for the same month: per holder, `cents_excl_vat` and row count must match.
A mismatch exits 1. VOIDED rows are excluded from the comparison because `totals` excludes them.

Usage:
  export BACKOFFICE_API_URL=... BACKOFFICE_API_KEY=... [SUPABASE_URL=... SUPABASE_SERVICE_KEY=...]
  python3 scripts/sync_ledger.py --period 2026-12 --dry-run
  python3 scripts/sync_ledger.py                      # current + previous month, writes
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

PAGE_LIMIT = 500
MAX_TRIES = 4
PAUSE = 0.25          # 5 req/s shared by everyone on the key
RETRY_SLEEP = 1.2
WRITE_CHUNK = 100     # orders per RPC call


class StopWalk(Exception):
    """The API answered in a way a retry cannot fix (400, 504, exhausted retries)."""


def api(base: str, key: str, path: str, params: dict | None = None, timeout: int = 60):
    """GET {base}/{path}?{params}. Returns (json, None) or (None, error). Retries 429 and 500 only."""
    url = f"{base.rstrip('/')}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(1, MAX_TRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"x-api-key": key})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            time.sleep(PAUSE)
            return data, None
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            if e.code == 400:
                return None, f"400 {body}"
            if e.code == 504:
                return None, ("504 timed out after 29 s; retrying as-is does not help -- "
                              f"lower lookback/limit ({body})")
            if e.code == 429 and attempt < MAX_TRIES:
                time.sleep(RETRY_SLEEP * attempt)
                continue
            if e.code == 500 and attempt < 2:
                time.sleep(RETRY_SLEEP)
                continue
            return None, f"{e.code} {body}"
        except Exception as e:  # network blip
            if attempt == MAX_TRIES:
                return None, str(e)
            time.sleep(RETRY_SLEEP * attempt)
    return None, "exhausted"


def walk_month(base: str, key: str, period: str) -> dict:
    """Follow the cursor to null. Returns {'orders': {id: order}, 'pages', 'empty_pages', 'dups',
    'orders_in_range'}. Raises StopWalk on an unrecoverable answer."""
    params = {"period": period, "lookback": 0, "limit": PAGE_LIMIT, "include_voided": "true"}
    orders: dict[str, dict] = {}
    pages = empty = dups = 0
    in_range = None
    cursor = None
    while True:
        p = dict(params, cursor=cursor) if cursor else params
        data, err = api(base, key, "ledger", p)
        if err:
            raise StopWalk(f"{period} page {pages + 1}: {err}")
        pages += 1
        in_range = data.get("orders_in_range", in_range)
        page = data.get("orders") or []
        if not page:
            empty += 1          # normal: rows filtered away, cursor still set
        for o in page:
            oid = o.get("order_id")
            if not oid:
                continue
            if oid in orders:
                dups += 1
            orders[oid] = o
        cursor = data.get("cursor")
        if cursor is None:
            break
    return {"orders": orders, "pages": pages, "empty_pages": empty, "dups": dups,
            "orders_in_range": in_range}


def cents(v) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(Decimal(str(v)))
    except (InvalidOperation, ValueError):
        return None


def rate(v) -> float | None:
    try:
        return float(Decimal(str(v))) if v not in (None, "") else None
    except (InvalidOperation, ValueError):
        return None


def epoch_iso(v) -> str | None:
    """Epoch-seconds string -> ISO 8601 UTC. None/garbage -> None."""
    if v in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(v), tz=timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def transform(order: dict, synced_at: str) -> tuple[dict, list[dict]]:
    """Allowlisted copy of one order and its rows. Anything not named here is dropped."""
    ot = order.get("order_type")
    order_row = {
        "order_id": order.get("order_id"),
        "executed_at": order.get("executed_at"),
        "period": order.get("period"),
        "state": order.get("state"),
        "hub_id": order.get("hub_id"),
        "organization_id": order.get("organization_id"),
        "organization_name": order.get("organization_name"),
        "order_type_fi": ot.get("fi") if isinstance(ot, dict) else (ot if isinstance(ot, str) else None),
        "route_id": order.get("route_id"),
        "payment_method": order.get("payment_method"),
        "customer_payment": order.get("customer_payment"),
        "amount_paid_cents_incl_vat": cents(order.get("amount_paid_cents_incl_vat")),
        "agreed_price_cents_incl_vat": cents(order.get("agreed_price_cents_incl_vat")),
        "live_cents_excl_vat": cents(order.get("live_cents_excl_vat")),
        "live_cents_incl_vat": cents(order.get("live_cents_incl_vat")),
        "synced_at": synced_at,
    }
    rows = []
    for r in order.get("rows") or []:
        rows.append({
            "order_id": order_row["order_id"],
            "task_id": r.get("task_id"),
            "task_type": r.get("task_type"),
            "recipient": r.get("recipient"),
            "status": r.get("status"),
            "cents_excl_vat": cents(r.get("cents_excl_vat")),
            "cents_incl_vat": cents(r.get("cents_incl_vat")),
            "vat_rate": rate(r.get("vat_rate")),
            "paid_at": epoch_iso(r.get("paid_at")),
            "created_reason": r.get("created_reason"),   # absent on most live rows
            "version": r.get("version"),
            "edits_count": len(r.get("edits") or []),
            "synced_at": synced_at,
        })
    return order_row, rows


def check_totals(base: str, key: str, period: str, rows: list[dict]) -> tuple[bool, list[str]]:
    """Compare walked rows with view=totals for the month. Returns (ok, report lines)."""
    data, err = api(base, key, "ledger", {"period": period, "view": "totals", "lookback": 0,
                                          "limit": PAGE_LIMIT})
    if err:
        return False, [f"totals check failed: {err}"]
    if data.get("cursor") is not None:
        return False, ["totals check skipped: the month no longer fits one page (cursor set); "
                       "totals cover one page only"]
    mine: dict[str, list[int]] = {}
    for r in rows:
        if r["status"] == "VOIDED":
            continue
        m = mine.setdefault(r["recipient"], [0, 0])
        m[0] += r["cents_excl_vat"] or 0
        m[1] += 1
    theirs = data.get("totals") or {}
    lines, ok = [], True
    for holder in sorted(set(mine) | set(theirs)):
        a = mine.get(holder, [0, 0])
        t = theirs.get(holder) or {}
        b = (cents(t.get("cents_excl_vat")) or 0, int(t.get("rows") or 0))
        same = tuple(a) == b
        ok &= same
        lines.append(f"   {'OK ' if same else 'DIFF'} {holder[:44]:44} walked {a[0]:>10} c /{a[1]:>4} rows"
                     f"   totals {b[0]:>10} c /{b[1]:>4} rows")
    lines.insert(0, f"totals check for {period}: {'MATCH' if ok else 'MISMATCH'} "
                    f"({len(mine)} holders walked, {len(theirs)} in view=totals)")
    return ok, lines


def supa_rpc(url: str, key: str, fn: str, body: dict):
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    req = urllib.request.Request(f"{url.rstrip('/')}/rest/v1/rpc/{fn}",
                                 data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def default_periods(now: datetime | None = None) -> list[str]:
    """Current and previous month, Helsinki time (the API's month boundary)."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Helsinki")
    except Exception:
        tz = timezone.utc
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    y, m = now.year, now.month
    prev = (y - 1, 12) if m == 1 else (y, m - 1)
    return [f"{prev[0]:04d}-{prev[1]:02d}", f"{y:04d}-{m:02d}"]


def run_period(base, key, period, synced_at, check, dry_run, su, sk) -> int:
    walk = walk_month(base, key, period)
    orders, rows = [], []
    for o in walk["orders"].values():
        orow, rrows = transform(o, synced_at)
        orders.append(orow)
        rows.extend(rrows)
    print(f"{period}: orders_in_range {walk['orders_in_range']}, orders with rows {len(orders)}, "
          f"rows {len(rows)}, pages {walk['pages']} (empty {walk['empty_pages']}), "
          f"dups removed {walk['dups']}")
    rc = 0
    if check:
        ok, lines = check_totals(base, key, period, rows)
        print("\n".join(lines))
        rc = 0 if ok else 1
    if dry_run:
        print("DRY RUN -- nothing written.")
        return rc
    written = {"orders": 0, "rows": 0}
    by_order = {o["order_id"]: [] for o in orders}
    for r in rows:
        by_order[r["order_id"]].append(r)
    for i in range(0, len(orders), WRITE_CHUNK):
        chunk = orders[i:i + WRITE_CHUNK]
        res = supa_rpc(su, sk, "upsert_ledger",
                       {"p_orders": chunk, "p_rows": [r for o in chunk for r in by_order[o["order_id"]]]})
        for k in written:
            written[k] += int((res or {}).get(k, 0))
    print(f"{period}: upserted {written['orders']} orders, {written['rows']} rows.")
    return rc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--period", action="append", help="YYYY-MM; repeatable. Default: current + previous month")
    ap.add_argument("--dry-run", action="store_true", help="fetch, transform, check; write nothing")
    ap.add_argument("--no-check", action="store_true", help="skip the view=totals comparison")
    args = ap.parse_args()

    base, key = os.environ.get("BACKOFFICE_API_URL"), os.environ.get("BACKOFFICE_API_KEY")
    su, sk = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_KEY")
    if not (base and key):
        print("ERROR: BACKOFFICE_API_URL and BACKOFFICE_API_KEY required.", file=sys.stderr)
        return 2
    if not args.dry_run and not (su and sk):
        print("ERROR: SUPABASE_URL and SUPABASE_SERVICE_KEY required.", file=sys.stderr)
        return 2

    periods = args.period or default_periods()
    synced_at = datetime.now(timezone.utc).isoformat()
    rc = 0
    for period in periods:
        try:
            rc |= run_period(base, key, period, synced_at, not args.no_check, args.dry_run, su, sk)
        except StopWalk as e:
            print(f"STOP {e}", file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
