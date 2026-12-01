"""Issue #160: only a code this calendar can serve may be stored.

Longbridge marked delisted/renamed counters by putting the internal counter id
into the event's ``symbol`` field (``ST/HK/2967``); ``normalize`` appended
``.HK``, so ``earnings`` grew ``ST/HK/2967.HK`` rows that search showed, the
watchlist accepted, and every read path refused (``invalid_symbol``).  The same
gap on the user write side stored ``HELLO WORLD`` / ``%20`` under US.

These cases pin the one predicate (``is_servable_code``) and its three callers:
the provider ingest, the user/admin write paths, and the one-off purge script.
"""
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.admin_watchlist import normalize_managed_symbol  # noqa: E402
from app.auth import get_current_user  # noqa: E402
from app.main import app  # noqa: E402
from app.symbol import (  # noqa: E402
    from_lb_calendar_info, is_servable_code, normalize_user_symbol,
)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


purge = _load("purge_unservable_symbols", ROOT / "scripts" / "purge_unservable_symbols.py")
sync_earnings = _load("sync_earnings", ROOT / "scripts" / "sync_earnings.py")


# ── The predicate ────────────────────────────────────────────────────────

def test_servable_shape_is_canonical_hk_and_bare_us():
    for symbol, market in (("0700.HK", "HK"), ("0001.HK", "HK"),
                           # the five-digit RMB counter series stays legal
                           ("82333.HK", "HK"),
                           ("AAPL", "US"), ("BRK.B", "US"), ("MTB-L", "US")):
        assert is_servable_code(symbol, market) is True, (symbol, market)


def test_a_counter_id_spelling_is_not_a_stored_code():
    for symbol, market in (
        ("ST/HK/2967.HK", "HK"),      # what the old ingest wrote
        ("ST/HK/2967", "HK"),         # what the provider sent
        ("0700", "HK"),               # unnormalized: no suffix
        ("HELLO WORLD", "US"), ("AA PL", "US"), ("%20", "US"),
        ("", "US"), (None, "HK"),
        ("0700.HK", "SZ"),
    ):
        assert is_servable_code(symbol, market) is False, (symbol, market)
    # Shape alone is not market identity: a wrong-market pairing is the write
    # path's separate refusal (``market_mismatch``), not this predicate's.
    assert is_servable_code("2967.HK", "HK") is True


# ── Provider ingest ──────────────────────────────────────────────────────

def test_a_counter_id_in_the_symbol_field_resolves_to_the_real_code():
    assert from_lb_calendar_info({"symbol": "ST/HK/2967", "market": "HK"}) == ("2967.HK", "HK")
    # The already-suffixed spelling the old ingest persisted resolves too, so a
    # replay of that payload lands on the right row instead of splitting it.
    assert from_lb_calendar_info({"symbol": "ST/HK/2967.HK", "market": "HK"}) == ("2967.HK", "HK")
    assert from_lb_calendar_info({"symbol": "ST/US/BRK.B", "market": "US"}) == ("BRK.B", "US")


def test_an_unparsable_identity_is_unresolved_not_a_fake_code():
    assert from_lb_calendar_info({"symbol": "ST/SZ/600028", "market": "SZ"}) == ("", "")
    assert from_lb_calendar_info({"symbol": "600028.SH"}) == ("", "")
    assert from_lb_calendar_info({"symbol": "ST/HK/xyz", "market": "HK"}) == ("", "")


def test_the_sync_counts_an_unresolvable_event_as_unresolved():
    """No fake row is written, and the run can say how many events it lost."""
    event = {
        "symbol": "ST/HK/??", "market": "HK", "counter_name": "Bad",
        "currency": "HKD", "date": "2026.06.29 (香港)", "date_type": "盘后",
        "data_kv": [], "ext": {"financial_report": {"fiscal_year": "2026",
                                                    "period": "4", "period_type": "af"}},
    }
    written: list = []

    def fake_fetch(market, start, end):
        return [{"infos": [event]}] if market == "HK" else []

    def fake_flush(stats, batch, label):
        written.extend(batch)

    stats = sync_earnings.SyncStats()
    with patch.object(sync_earnings, "fetch_calendar", side_effect=fake_fetch), \
         patch.object(sync_earnings, "check_cancelled"), \
         patch("app.sync_audit.heartbeat"), \
         patch.object(sync_earnings, "_flush_batch", side_effect=fake_flush):
        sync_earnings.sync_earnings(1, stats)

    assert written == [], written
    assert stats.unresolved == 1
    assert stats.events == 1


# ── User / admin write path ──────────────────────────────────────────────

def test_the_user_write_path_refuses_a_non_code():
    for symbol in ("HELLO WORLD", "AA PL", "%20", "TENCENT HOLDINGS", "A" * 20):
        with pytest.raises(ValueError, match="symbol_invalid"):
            normalize_user_symbol(symbol, "US")


def test_the_user_write_path_keeps_every_servable_spelling():
    assert normalize_user_symbol("AAPL.US", "us") == ("AAPL", "US")
    assert normalize_user_symbol("US.AAPL", "US") == ("AAPL", "US")
    assert normalize_user_symbol("BRK.B", "US") == ("BRK.B", "US")
    assert normalize_user_symbol("MTB-L", "US") == ("MTB-L", "US")
    assert normalize_user_symbol("700", "HK") == ("0700.HK", "HK")
    assert normalize_user_symbol("0700.HK", "HK") == ("0700.HK", "HK")


def test_the_admin_write_path_refuses_a_non_code():
    with pytest.raises(ValueError, match="symbol_invalid"):
        normalize_managed_symbol("HELLO WORLD", "US")
    assert normalize_managed_symbol("0700", "HK") == ("0700.HK", "HK")


class _RecordingCursor:
    rowcount = 1

    def __init__(self, executed):
        self._executed = executed

    def execute(self, sql, params=None):
        self._executed.append(" ".join(str(sql).split()))

    def fetchone(self):
        return {
            "id": 1, "portal_user_id": 1, "email": "t@t.com", "name": "T",
            "ical_token": "tok-abc", "symbol": "AAPL", "market": "US",
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
        }

    def fetchall(self):
        return []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _RecordingConn:
    def __init__(self, executed):
        self._executed = executed

    def cursor(self, **kw):
        return _RecordingCursor(self._executed)

    def __enter__(self):
        return _RecordingCursor(self._executed)

    def __exit__(self, *a):
        return False


def test_post_watchlist_answers_400_symbol_invalid_and_writes_nothing():
    executed: list[str] = []
    app.dependency_overrides = {
        get_current_user: lambda: {"id": 1, "email": "t@t.com", "name": "T", "role": "user"}
    }
    try:
        with patch.object(db, "db_cursor", lambda: _RecordingConn(executed)):
            client = TestClient(app, raise_server_exceptions=False)
            for symbol in ("HELLO%20WORLD", "AA%20PL", "%25%20"):
                resp = client.post(f"/api/watchlist?symbol={symbol}&market=US")
                assert resp.status_code == 400, (symbol, resp.text)
                assert resp.json()["error"]["code"] == "symbol_invalid", resp.text
            assert not [s for s in executed if "INSERT INTO watchlist" in s], executed

            # The codes a user actually has in hand still go through.
            assert client.post("/api/watchlist?symbol=BRK.B&market=US").status_code == 200
            assert client.post("/api/watchlist?symbol=MTB-L&market=US").status_code == 200
            assert client.post("/api/watchlist?symbol=0700&market=HK").status_code == 200
    finally:
        app.dependency_overrides = {}


# ── One-off purge script ─────────────────────────────────────────────────

class _PurgeConnection:
    encoding = "UTF8"  # psycopg2's own encoding name (extras indexes by it)


class _PurgeCursor:
    """In-memory stand-in for the reads and writes the script issues."""

    def __init__(self, rows, watch=()):
        self.rows = [dict(row) for row in rows]
        self.watch = list(watch)
        self.executed: list[str] = []
        self.backed_up: list[tuple] = []
        self.updates: list[tuple] = []
        self.snapshots: list[dict] = []
        self.rowcount = 0
        self.connection = _PurgeConnection()
        self._result: list[dict] = []

    def mogrify(self, template, args):
        # ``execute_values`` hands each row's parameters here; that is the
        # backup INSERT in this script.
        self.backed_up.append(args)
        return str(args).encode()

    def execute(self, sql, params=None):
        flat = " ".join(str(sql).split())
        self.executed.append(flat)
        if flat.startswith("SELECT DISTINCT symbol, market FROM earnings"):
            seen = {(r["symbol"], r["market"]) for r in self.rows}
            self._result = [{"symbol": s, "market": m} for s, m in sorted(seen)]
        elif flat.startswith("SELECT * FROM earnings_estimate_snapshots"):
            ids = set(params[0])
            self._result = [r for r in self.snapshots if r["earning_id"] in ids]
        elif flat.startswith("SELECT * FROM earnings"):
            wanted = set(params[0])
            self._result = [r for r in self.rows if (r["symbol"], r["market"]) in wanted]
        elif flat.startswith("SELECT id, symbol, market, report_date"):
            wanted = set(params[0])
            self._result = [r for r in self.rows if (r["symbol"], r["market"]) in wanted]
        elif flat.startswith("SELECT user_id, symbol, market FROM watchlist"):
            self._result = self.watch
        elif flat.startswith("DELETE FROM earnings"):
            ids = set(params[0])
            before = len(self.rows)
            self.rows = [r for r in self.rows if r["id"] not in ids]
            self.rowcount = before - len(self.rows)
            self._result = []
        elif flat.startswith("UPDATE earnings SET symbol"):
            self.updates.append(params)
            for row in self.rows:
                if row["id"] == params[1]:
                    row["symbol"] = params[0]
                    if "company_name = ''" in flat:
                        row["company_name"] = ""
            self._result = []
        elif flat.startswith("SELECT count(*) AS total FROM earnings_unservable"):
            self._result = [{"total": len(self.backed_up)}]
        else:
            self._result = []

    def fetchall(self):
        return self._result

    def fetchone(self):
        return self._result[0] if self._result else None


def _rows():
    return [
        {"id": 1, "symbol": "ST/HK/2967.HK", "market": "HK", "report_date": "2026-06-29",
         "report_type": "A", "fiscal_year": 2026, "fiscal_quarter": 4, "is_predicted": False},
        {"id": 2, "symbol": "ST/HK/195.HK", "market": "HK", "report_date": "2026-06-23",
         "report_type": "H", "fiscal_year": 2026, "fiscal_quarter": 2, "is_predicted": False,
         "company_name": "195.HK"},
        {"id": 3, "symbol": "2967.HK", "market": "HK", "report_date": "2026-06-29",
         "report_type": "Q", "fiscal_year": 2026, "fiscal_quarter": 4, "is_predicted": False},
    ]


@contextmanager
def _patched_db(cursor):
    with patch.object(purge, "db_cursor", lambda: _cursor_ctx(cursor)):
        yield cursor


@contextmanager
def _cursor_ctx(cursor):
    yield cursor


def test_purge_dry_run_is_read_only(capsys):
    cursor = _PurgeCursor(_rows())
    with _patched_db(cursor):
        assert purge.main([]) == 0
    out = capsys.readouterr().out
    assert "earnings rows found: 2 (delete 1, re-key 1, skip 0)" in out
    assert not [s for s in cursor.executed if s.startswith(("DELETE", "CREATE", "INSERT", "UPDATE"))]
    assert len(cursor.rows) == 3


def test_a_duplicate_event_is_deleted_and_an_uncovered_one_is_re_keyed(capsys):
    cursor = _PurgeCursor(_rows(),
                          watch=[{"user_id": 7, "symbol": "ST/HK/2967.HK", "market": "HK"}])
    with _patched_db(cursor):
        assert purge.main(["--apply"]) == 0
        # 2967.HK 2026-06-29 Q already covers that event → the A duplicate goes;
        # nothing serves 0195.HK 2026-06-23 H, so that row keeps its event.
        assert [(r["symbol"], r["report_date"], r["report_type"]) for r in cursor.rows] == [
            ("0195.HK", "2026-06-23", "H"),
            ("2967.HK", "2026-06-29", "Q"),
        ]
        assert [args[0] for args in cursor.backed_up] == [1, 2]
        assert [(args[3], args[4]) for args in cursor.backed_up] == [
            ("delete", "2967.HK"), ("rekey", "0195.HK"),
        ]
        assert json.loads(cursor.backed_up[0][6])["symbol"] == "ST/HK/2967.HK"
        assert cursor.updates == [("0195.HK", 2)]
        assert cursor.rows[0]["company_name"] == ""
        assert any("company_name = ''" in s for s in cursor.executed), cursor.executed
        backed_up = len(cursor.backed_up)

        # Second apply selects nothing: the same predicate no longer matches.
        assert purge.main(["--apply"]) == 0
    assert len(cursor.backed_up) == backed_up
    assert "nothing to clean" in capsys.readouterr().out
    # The user's watchlist row is reported, never deleted.
    assert not [s for s in cursor.executed if s.startswith("DELETE FROM watchlist")]


def test_the_backup_carries_the_snapshots_the_delete_cascades():
    cursor = _PurgeCursor(_rows())
    cursor.snapshots = [{"earning_id": 1, "captured_at": "2026-11-08", "eps_estimate": 1.2}]
    with _patched_db(cursor):
        purge.main(["--apply"])
    # Both touched rows are backed up; only the deleted one carries snapshots.
    related = [json.loads(args[7]) for args in cursor.backed_up]
    assert related[0][0]["eps_estimate"] == 1.2
    assert cursor.backed_up[1][7] == "[]"


def test_a_same_date_disclosure_is_deleted_even_when_the_types_differ():
    """``af``/``saf`` disclosure + ``qf`` release on one date = one announcement."""
    existing = [{"id": 122920, "symbol": "2988.HK", "market": "HK",
                 "report_date": "2026-08-27", "report_type": "Q",
                 "fiscal_year": 2026, "fiscal_quarter": 4, "is_predicted": False}]
    plans = purge.plan_actions(
        [{"id": 804086, "symbol": "ST/HK/2988.HK", "market": "HK",
          "report_date": "2026-08-27", "report_type": "H",
          "fiscal_year": 2026, "fiscal_quarter": 2, "is_predicted": False}],
        existing,
    )
    assert [(p["action"], p["reason"]) for p in plans] == [
        ("delete", "same_event_servable")
    ]


def test_a_row_whose_fiscal_period_is_already_servable_is_deleted_not_re_keyed():
    """The unique fiscal-identity index leaves no room for a second row."""
    existing = [{"id": 3, "symbol": "2968.HK", "market": "HK", "report_date": "2026-07-28",
                 "report_type": "Q", "fiscal_year": 2026, "fiscal_quarter": 4,
                 "is_predicted": False}]
    plans = purge.plan_actions(
        [{"id": 1, "symbol": "ST/HK/2968.HK", "market": "HK", "report_date": "2026-06-29",
          "report_type": "A", "fiscal_year": 2026, "fiscal_quarter": 4,
          "is_predicted": False}],
        existing,
    )
    assert [(p["action"], p["reason"], p["target"]) for p in plans] == [
        ("delete", "fiscal_period_servable", "2968.HK")
    ]


def test_a_row_with_no_servable_target_is_only_reported():
    plans = purge.plan_actions(
        [{"id": 9, "symbol": "ST/??", "market": "HK", "report_date": "2026-06-29",
          "report_type": "A", "fiscal_year": None, "fiscal_quarter": None,
          "is_predicted": False}],
        [],
    )
    assert [(p["action"], p["reason"]) for p in plans] == [("skip", "no_servable_target")]


# ── The read boundary a re-keyed row reaches ─────────────────────────────

class _NameCursor:
    """Answers the read query with one row; every other query returns nothing."""

    def __init__(self, row):
        self.row = row
        self._rows = []

    def execute(self, sql, params=None):
        flat = " ".join(str(sql).split())
        self._rows = [self.row] if "FROM earnings e LEFT JOIN earnings_consensus" in flat else []

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


def test_an_unnamed_row_reads_as_an_empty_name_not_none():
    """``company_name`` is ``str`` in the response model; NULL used to 500."""
    from datetime import date, datetime

    from app import db as db_module
    from app import earnings as earnings_module

    row = {
        "symbol": "8558.HK", "market": "HK", "company_name": None,
        "company_name_en": None, "stock_names_company_name": None,
        "stock_names_company_name_en": None,
        "report_date": date(2026, 6, 25), "report_type": "A",
        "fiscal_year": 2026, "fiscal_quarter": 4, "before_after": "after",
        "is_predicted": False, "date_source": "longbridge", "date_status": "confirmed",
        "eps_estimate": None, "eps_actual": None,
        "revenue_estimate": None, "revenue_actual": None,
        "estimate_currency": None, "actual_currency": None,
        "estimate_as_of": None, "actual_as_of": None,
        "updated_at": datetime(2026, 11, 30, 8, 5),
    }
    cursor = _NameCursor(row)

    @contextmanager
    def _ctx():
        yield cursor

    with patch.object(db_module, "db_cursor", _ctx):
        rows = earnings_module.fetch_earnings_from_db(
            symbols=["8558.HK"], markets=["HK"],
            start=date(2025, 11, 1), end=date(2026, 7, 31),
        )

    assert rows[0]["company_name"] == ""
