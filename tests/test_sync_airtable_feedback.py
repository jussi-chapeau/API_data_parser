"""
Tests for scripts/sync_airtable_feedback.py -- fake Airtable, fake RPC, no network.

What matters, in order: (1) the payload carries only allowlisted columns -- `Sähköposti` and any
unknown Airtable field never reach Supabase; (2) free text is scrubbed, and an email that slips
into any column aborts the run before a write; (3) `--since` becomes an Airtable filter and the
walk follows `offset`; (4) unattended exit codes: 0 ok or nothing new, 1 on fetch/write failure
or a short write, 2 on missing credentials or a bad date; (5) dry run never calls the RPC.

Run:  python3 -m pytest tests/test_sync_airtable_feedback.py -v
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "sync_airtable_feedback",
    Path(__file__).resolve().parents[1] / "scripts" / "sync_airtable_feedback.py")
sf = importlib.util.module_from_spec(_SPEC)
sys.modules["sync_airtable_feedback"] = sf
_SPEC.loader.exec_module(sf)

# Every column the RPC accepts (migration 057). Nothing else may appear in a row.
ALLOWED = {"record_id", "created_at", "submitted_at", "partner_raw", "city", "csat", "nps",
           "found_us", "comment_good", "comment_improve", "comment_staff", "comment_other",
           "comment_other_uses", "scrub_hits", "synced_at"}


def _rec(rid="rec1", created="2026-12-10T09:00:00.000Z", **fields):
    f = {"Sähköposti": "matti.meikalainen@example.fi", "Partner": "Muuttofirma Oy",
         "Paikkakunta": "Espoo", "Kuinka palvelu onnistui? Asteikolla 1-5.": "5",
         "Kuinka todennäköisesti suosittelisit Apukuskia ystävällesi? (0-10)": "9",
         "Missä muissa tilanteissa voisit käyttää palvelua?": "Muutossa",
         "Mitä hyvää palvelussa oli?": "Nopea ja siisti",
         "Mitä mieltä olit työntekijöistä?": "Soittakaa 040 123 4567, asun Mannerheimintie 12",
         "Asiakkaan nimi": "Matti Meikäläinen",          # an unknown future field
         "Last Modified": "2026-12-11T10:00:00.000Z"}
    f.update(fields)
    return {"id": rid, "createdTime": created, "fields": f}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_airtable(pages, seen):
    """urlopen stand-in: serves `pages` in order, records each request URL in `seen`."""
    it = iter(pages)

    def urlopen(req, timeout=None):
        seen.append(req.full_url)
        page = next(it)
        if isinstance(page, Exception):
            raise page
        return _Resp(json.dumps(page).encode())
    return urlopen


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AIRTABLE_API_KEY", "at")
    monkeypatch.setenv("SUPABASE_URL", "http://supa.test")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "sk")


def _run(monkeypatch, argv, pages, rpc=None):
    seen: list[str] = []
    monkeypatch.setattr(sf.urllib.request, "urlopen", _fake_airtable(pages, seen))
    if rpc is not None:
        monkeypatch.setattr(sf, "upsert", rpc)
    monkeypatch.setattr(sys, "argv", ["sync_airtable_feedback.py", *argv])
    return sf.main(), seen


def test_row_holds_only_allowlisted_columns_and_no_email():
    row, _ = sf.build_row(_rec())
    assert set(row) <= ALLOWED
    blob = json.dumps(row, ensure_ascii=False)
    assert "example.fi" not in blob and "Meikäläinen" not in blob


def test_row_values_and_prefix_fields():
    row, hits = sf.build_row(_rec())
    assert row["record_id"] == "rec1" and row["created_at"] == "2026-12-10T09:00:00.000Z"
    assert row["csat"] == 5 and row["nps"] == 9
    assert row["partner_raw"] == "Muuttofirma Oy" and row["city"] == "Espoo"
    assert row["comment_other_uses"] == "Muutossa"
    assert row["comment_staff"] == "Soittakaa [PHONE], asun [ADDRESS]"
    assert hits == 2 and row["scrub_hits"] == 2


def test_blank_text_becomes_null_and_bad_scores_none():
    row, _ = sf.build_row(_rec(**{"Mitä hyvää palvelussa oli?": "  ",
                                  "Kuinka palvelu onnistui? Asteikolla 1-5.": "hyvä"}))
    assert row["comment_good"] is None and row["csat"] is None


def test_since_becomes_a_filter_and_walk_follows_offset(env, monkeypatch, capsys):
    pages = [{"records": [_rec("rec1")], "offset": "o1"},
             {"records": [_rec("rec2", created="2026-09-01T00:00:00.000Z")]}]
    rc, seen = _run(monkeypatch, ["--dry-run", "--since", "2026-09-22"], pages,
                    rpc=lambda *a: pytest.fail("dry run called the RPC"))
    assert rc == 0 and len(seen) == 2
    q = urllib.parse.parse_qs(urllib.parse.urlparse(seen[0]).query)
    assert q["filterByFormula"] == [
        "NOT(IS_BEFORE(LAST_MODIFIED_TIME(), DATETIME_PARSE('2026-09-22T00:00:00Z')))"]
    assert urllib.parse.parse_qs(urllib.parse.urlparse(seen[1]).query)["offset"] == ["o1"]
    out = capsys.readouterr().out
    assert "fetched 2 Airtable records (modified since 2026-09-22)" in out
    assert "created since 2026-09-22  : 1" in out
    assert "DRY RUN" in out


def test_no_since_walks_whole_table(env, monkeypatch):
    rc, seen = _run(monkeypatch, ["--dry-run"], [{"records": [_rec()]}])
    assert rc == 0 and "filterByFormula" not in seen[0]


def test_bad_since_exits_2(env, monkeypatch):
    with pytest.raises(SystemExit) as e:
        _run(monkeypatch, ["--since", "2026-13-01"], [])
    assert e.value.code == 2


def test_missing_credentials_exit_2(monkeypatch):
    monkeypatch.delenv("AIRTABLE_API_KEY", raising=False)
    assert _run(monkeypatch, ["--dry-run"], [])[0] == 2
    monkeypatch.setenv("AIRTABLE_API_KEY", "at")
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    assert _run(monkeypatch, [], [])[0] == 2


def test_email_outside_text_columns_aborts_before_write(env, monkeypatch):
    rc, _ = _run(monkeypatch, [], [{"records": [_rec(Paikkakunta="x@y.fi")]}],
                 rpc=lambda *a: pytest.fail("wrote despite an email"))
    assert rc == 1


def test_write_chunks_of_200_and_logs_count(env, monkeypatch, capsys):
    calls = []

    def rpc(url, key, rows):
        calls.append(rows)
        assert all(set(r) <= ALLOWED for r in rows)
        return len(rows)
    recs = [_rec(f"rec{i}") for i in range(250)]
    rc, _ = _run(monkeypatch, [], [{"records": recs}], rpc=rpc)
    assert rc == 0 and [len(c) for c in calls] == [200, 50]
    assert "written: 250 of 250 rows" in capsys.readouterr().out


def test_short_write_exits_1(env, monkeypatch):
    rc, _ = _run(monkeypatch, [], [{"records": [_rec("a"), _rec("b")]}], rpc=lambda *a: 1)
    assert rc == 1


def test_empty_window_writes_nothing_and_exits_0(env, monkeypatch, capsys):
    rc, _ = _run(monkeypatch, ["--since", "2026-12-17"], [{"records": []}],
                 rpc=lambda *a: pytest.fail("called the RPC with nothing"))
    assert rc == 0 and "nothing to write." in capsys.readouterr().out


def test_airtable_error_exits_1(env, monkeypatch):
    err = urllib.error.HTTPError("u", 503, "down", {}, io.BytesIO(b""))
    assert _run(monkeypatch, ["--dry-run"], [err])[0] == 1


def test_rpc_error_exits_1(env, monkeypatch):
    def rpc(*a):
        raise urllib.error.HTTPError("u", 401, "no", {}, io.BytesIO(b'{"message":"bad key"}'))
    assert _run(monkeypatch, [], [{"records": [_rec()]}], rpc=rpc)[0] == 1


def test_upsert_posts_rows_to_the_rpc(monkeypatch):
    sent = {}

    def urlopen(req, timeout=None):
        sent.update(url=req.full_url, method=req.get_method(), body=json.loads(req.data))
        return _Resp(b"1")
    monkeypatch.setattr(sf.urllib.request, "urlopen", urlopen)
    assert sf.upsert("http://supa.test/", "sk", [{"record_id": "r"}]) == 1
    assert sent == {"url": "http://supa.test/rest/v1/rpc/upsert_feedback", "method": "POST",
                    "body": {"rows": [{"record_id": "r"}]}}
