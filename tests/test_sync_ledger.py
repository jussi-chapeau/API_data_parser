"""
Tests for scripts/sync_ledger.py -- fake HTTP, no network, no Supabase.

What matters here, in order: (1) the walk stops on `cursor: null` and nowhere else, because a
page can legitimately hold 0 orders while the cursor is still set; (2) orders repeated across
pages collapse to one; (3) the payload that would reach Supabase carries no customer key (`sk`),
no notes/edits text, no invoice, no meta -- the allowlist is the GDPR boundary and this is where
it is proven; (4) 504 and 400 are stops, not retries.

Run:  python3 -m pytest tests/test_sync_ledger.py -v
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "sync_ledger", Path(__file__).resolve().parents[1] / "scripts" / "sync_ledger.py")
sl = importlib.util.module_from_spec(_SPEC)
sys.modules["sync_ledger"] = sl
_SPEC.loader.exec_module(sl)

B, K = "http://api.test", "key"


def _row(task_id, recipient="partner:hub-1", status="PENDING_PAYOUT", excl="10000", incl="12550",
         **extra):
    r = {"SK": f"LEDGER#1796000000000#{task_id}", "task_id": task_id, "task_type": "WORK_FEE",
         "recipient": recipient, "status": status, "cents_excl_vat": excl, "cents_incl_vat": incl,
         "vat_rate": "25.5", "actual_paid_cents_incl_vat": None, "paid_at": None,
         "created_at": "1796000000", "created_by": "SYSTEM", "quoted_from_slot": "slot-1",
         "version": 0, "edits": [], "notes": []}
    r.update(extra)
    return r


def _order(oid, rows=None, version_bump=0, **extra):
    o = {"order_id": oid, "sk": "USER#cust-123", "executed_at": "2026-12-10T08:00:00+00:00",
         "period": "2026-12", "state": "DELIVERED", "hub_id": "hub-1", "organization_id": "org-1",
         "organization_name": "Testi Oy", "order_type": {"en": "Moving service", "fi": "Muuttopalvelu"},
         "route_id": None, "payment_method": "paytrail", "amount_paid_cents_incl_vat": "21704",
         "customer_payment": "PAID", "invoice": {"state": "PAID", "history": ["secret"]},
         "agreed_price_cents_incl_vat": None, "live_cents_excl_vat": "17294",
         "live_cents_incl_vat": "21704",
         "rows": rows if rows is not None else [
             _row("work", version=version_bump,
                  edits=[{"edit_id": "e1", "reason": "REPRICED", "changes": {}}] * version_bump,
                  notes=[{"at": "1", "by": "staff", "to": "internal", "text": "customer shouted"}]),
             _row("commission", recipient="apukuski", status="N/A", excl="4000", incl="5020",
                  meta={"rate": "0.26"})]}
    o.update(extra)
    return o


def _env(a, b, cursor, in_range=5):
    return {"period": "2026-12", "lookback_months": 0, "orders_in_range": in_range,
            "cursor": cursor, "orders": a, "carried_over": b, "totals": {}}


def _fake_api(pages):
    """pages: list of (json, err) answered in order. Records the params of every call."""
    calls = []

    def fake(base, key, path, params=None, timeout=60):
        calls.append((path, dict(params or {})))
        if not pages:
            raise AssertionError("more calls than scripted pages")
        return pages.pop(0)
    fake.calls = calls
    return fake


# ------------------------------------------------------------------ paging and de-dup

def test_walk_follows_cursor_through_empty_page_and_dedups(monkeypatch):
    pages = [
        (_env([_order("o1"), _order("o2")], [], "c1"), None),
        (_env([], [], "c2"), None),                                 # empty page, cursor set
        (_env([_order("o1", version_bump=2), _order("o3")], [], None), None),
    ]
    fake = _fake_api(pages)
    monkeypatch.setattr(sl, "api", fake)

    walk = sl.walk_month(B, K, "2026-12")

    assert len(fake.calls) == 3, "must not stop on the empty page"
    assert "cursor" not in fake.calls[0][1] and fake.calls[0][1]["period"] == "2026-12"
    assert fake.calls[1][1]["cursor"] == "c1" and fake.calls[2][1]["cursor"] == "c2"
    assert sorted(walk["orders"]) == ["o1", "o2", "o3"]
    assert walk["dups"] == 1 and walk["empty_pages"] == 1 and walk["pages"] == 3
    assert walk["orders_in_range"] == 5
    # last page wins for the repeated order
    assert walk["orders"]["o1"]["rows"][0]["version"] == 2


def test_walk_params_are_the_agreed_ones(monkeypatch):
    fake = _fake_api([(_env([], [], None), None)])
    monkeypatch.setattr(sl, "api", fake)
    sl.walk_month(B, K, "2026-11")
    path, p = fake.calls[0]
    assert path == "ledger"
    assert p == {"period": "2026-11", "lookback": 0, "limit": 500, "include_voided": "true"}


def test_walk_stops_on_api_error(monkeypatch):
    fake = _fake_api([(_env([_order("o1")], [], "c1"), None), (None, "504 timed out")])
    monkeypatch.setattr(sl, "api", fake)
    with pytest.raises(sl.StopWalk) as exc:
        sl.walk_month(B, K, "2026-12")
    assert "504" in str(exc.value) and "page 2" in str(exc.value)


# ------------------------------------------------------------------ transform / allowlist

FORBIDDEN = ('"sk"', "USER#", "HUB#", '"notes"', '"edits"', '"invoice"', '"meta"', "GSI3",
             "cust-123", "customer shouted", '"SK"', "created_by", "quoted_from_slot")


def test_payload_carries_no_sk_notes_edits_invoice_or_meta():
    o = _order("o1", version_bump=1)
    o["rows"][0].update({"GSI3PK": "x", "GSI3SK": "y", "external_ref": "z", "attempts": 1})
    orow, rows = sl.transform(o, "2026-12-17T00:00:00+00:00")
    blob = json.dumps({"orders": [orow], "rows": rows})
    for needle in FORBIDDEN:
        assert needle not in blob, needle
    assert set(orow) == {"order_id", "executed_at", "period", "state", "hub_id", "organization_id",
                         "organization_name", "order_type_fi", "route_id", "payment_method",
                         "customer_payment", "amount_paid_cents_incl_vat",
                         "agreed_price_cents_incl_vat", "live_cents_excl_vat",
                         "live_cents_incl_vat", "synced_at"}
    assert set(rows[0]) == {"order_id", "task_id", "task_type", "recipient", "status",
                            "cents_excl_vat", "cents_incl_vat", "vat_rate", "paid_at",
                            "created_reason", "version", "edits_count", "synced_at"}


def test_transform_values():
    o = _order("o1", version_bump=1)
    o["rows"][0]["paid_at"] = "1796000000"
    o["rows"][0]["created_reason"] = "SALE"
    o["rows"].append(_row("refund", recipient="customer", excl="-500", incl="-628"))
    orow, rows = sl.transform(o, "now")
    assert orow["order_type_fi"] == "Muuttopalvelu"
    assert orow["amount_paid_cents_incl_vat"] == 21704 and isinstance(orow["live_cents_excl_vat"], int)
    assert orow["agreed_price_cents_incl_vat"] is None
    work, commission, refund = rows
    assert work["edits_count"] == 1 and work["version"] == 1 and work["created_reason"] == "SALE"
    assert work["paid_at"] == "2026-11-30T00:53:20+00:00"
    assert work["vat_rate"] == 25.5
    assert commission["created_reason"] is None          # absent upstream -> NULL
    assert commission["paid_at"] is None
    assert refund["cents_excl_vat"] == -500               # negative money is real
    assert all(r["order_id"] == "o1" for r in rows)


def test_transform_tolerates_doc_shapes():
    """The doc says order_type is null and meta is always there; production disagrees. Both work."""
    o = _order("o1", order_type=None)
    orow, _ = sl.transform(o, "now")
    assert orow["order_type_fi"] is None
    o = _order("o2", order_type="Muuttopalvelu")
    assert sl.transform(o, "now")[0]["order_type_fi"] == "Muuttopalvelu"
    assert sl.cents("") is None and sl.cents("12.7") == 12 and sl.cents(None) is None
    assert sl.epoch_iso("garbage") is None


def test_row_keys_unique_per_order():
    o = _order("o1")
    _, rows = sl.transform(o, "now")
    keys = [(r["order_id"], r["task_id"]) for r in rows]
    assert len(keys) == len(set(keys))


# ------------------------------------------------------------------ totals check

def _totals(**holders):
    return {"period": "2026-12", "cursor": None,
            "totals": {h: {"cents_excl_vat": str(c), "cents_incl_vat": "0", "rows": n,
                           "by_status": {}} for h, (c, n) in holders.items()}}


def test_check_totals_matches_and_ignores_voided(monkeypatch):
    rows = [{"recipient": "partner:hub-1", "status": "PENDING_PAYOUT", "cents_excl_vat": 10000},
            {"recipient": "partner:hub-1", "status": "VOIDED", "cents_excl_vat": 999999},
            {"recipient": "apukuski", "status": "N/A", "cents_excl_vat": 4000}]
    monkeypatch.setattr(sl, "api", _fake_api([(_totals(**{"partner:hub-1": (10000, 1),
                                                            "apukuski": (4000, 1)}), None)]))
    ok, lines = sl.check_totals(B, K, "2026-12", rows)
    assert ok and lines[0].endswith("(2 holders walked, 2 in view=totals)")


def test_check_totals_flags_a_difference(monkeypatch):
    rows = [{"recipient": "apukuski", "status": "N/A", "cents_excl_vat": 4000}]
    monkeypatch.setattr(sl, "api", _fake_api([(_totals(apukuski=(4001, 1)), None)]))
    ok, lines = sl.check_totals(B, K, "2026-12", rows)
    assert not ok and any(l.startswith("   DIFF") for l in lines)


def test_check_totals_refuses_a_paged_month(monkeypatch):
    t = _totals(apukuski=(1, 1))
    t["cursor"] = "more"
    monkeypatch.setattr(sl, "api", _fake_api([(t, None)]))
    ok, lines = sl.check_totals(B, K, "2026-12", [])
    assert not ok and "one page" in lines[0]


# ------------------------------------------------------------------ HTTP behaviour

def _http_error(code, body=b'{"message":"x"}'):
    return urllib.error.HTTPError("http://api.test/ledger", code, "err", {}, io.BytesIO(body))


def _urlopen_script(answers):
    """answers: list of HTTPError or bytes, consumed per call."""
    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a

        class R:
            def __enter__(self): return self
            def __exit__(self, *x): return False
            def read(self): return a
        return R()
    fake_urlopen.calls = calls
    return fake_urlopen


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(sl.time, "sleep", lambda *_: None)


def test_504_is_not_retried(monkeypatch):
    f = _urlopen_script([_http_error(504, b'{"message":"Endpoint request timed out"}')])
    monkeypatch.setattr(sl.urllib.request, "urlopen", f)
    data, err = sl.api(B, K, "ledger", {"period": "2026-12"})
    assert data is None and err.startswith("504") and "lookback" in err
    assert len(f.calls) == 1


def test_400_is_not_retried(monkeypatch):
    f = _urlopen_script([_http_error(400, b'{"message":"period must be YYYY-MM"}')])
    monkeypatch.setattr(sl.urllib.request, "urlopen", f)
    data, err = sl.api(B, K, "ledger", {"period": "2026-13"})
    assert data is None and err.startswith("400") and len(f.calls) == 1


def test_429_is_retried_then_succeeds(monkeypatch):
    f = _urlopen_script([_http_error(429, b'{"message":"Limit Exceeded"}'), b'{"cursor": null, "orders": []}'])
    monkeypatch.setattr(sl.urllib.request, "urlopen", f)
    data, err = sl.api(B, K, "ledger", {"period": "2026-12"})
    assert err is None and data == {"cursor": None, "orders": []} and len(f.calls) == 2
    assert "x-api-key" not in f.calls[0]       # the key travels in a header, never the URL


# ------------------------------------------------------------------ dry run writes nothing

def test_dry_run_never_calls_supabase(monkeypatch, capsys):
    monkeypatch.setattr(sl, "api", _fake_api([
        (_env([_order("o1")], [], None, in_range=1), None),
        (_totals(**{"partner:hub-1": (10000, 1), "apukuski": (4000, 1)}), None)]))

    def boom(*a, **k):
        raise AssertionError("supabase was called in a dry run")
    monkeypatch.setattr(sl, "supa_rpc", boom)

    rc = sl.run_period(B, K, "2026-12", "now", check=True, dry_run=True, su=None, sk=None)
    out = capsys.readouterr().out
    assert rc == 0
    assert "orders_in_range 1, orders with rows 1, rows 2" in out
    assert "MATCH" in out and "DRY RUN" in out


def test_write_run_groups_rows_with_their_orders(monkeypatch):
    monkeypatch.setattr(sl, "api", _fake_api([(_env([_order("o1"), _order("o2")], [], None), None)]))
    sent = []

    def fake_rpc(url, key, fn, body):
        sent.append((fn, body))
        return {"orders": len(body["p_orders"]), "rows": len(body["p_rows"])}
    monkeypatch.setattr(sl, "supa_rpc", fake_rpc)

    rc = sl.run_period(B, K, "2026-12", "now", check=False, dry_run=False, su="u", sk="k")
    assert rc == 0 and len(sent) == 1 and sent[0][0] == "upsert_ledger"
    body = sent[0][1]
    assert set(body) == {"p_orders", "p_rows"}
    assert {o["order_id"] for o in body["p_orders"]} == {"o1", "o2"} and len(body["p_rows"]) == 4
    for needle in FORBIDDEN:
        assert needle not in json.dumps(body), needle


def test_default_periods_are_current_and_previous_helsinki_month():
    from datetime import datetime, timezone
    # 2026-12-31 22:30 UTC is already 2027-01-01 00:30 in Helsinki
    assert sl.default_periods(datetime(2026, 12, 31, 22, 30, tzinfo=timezone.utc)) == ["2026-12", "2027-01"]
    assert sl.default_periods(datetime(2026, 6, 15, tzinfo=timezone.utc)) == ["2026-05", "2026-06"]
