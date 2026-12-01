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
    """In-memory stand-in for the two reads and one write the script issues."""

    def __init__(self, rows, watch=()):
        self.rows = [dict(row) for row in rows]
        self.watch = list(watch)
        self.executed: list[str] = []
        self.backed_up: list[tuple] = []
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
        elif flat.startswith("SELECT * FROM earnings"):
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
         "report_type": "A", "fiscal_year": 2026, "fiscal_quarter": 4},
        {"id": 2, "symbol": "ST/HK/195.HK", "market": "HK", "report_date": "2026-06-23",
         "report_type": "H", "fiscal_year": 2026, "fiscal_quarter": 2},
        {"id": 3, "symbol": "2967.HK", "market": "HK", "report_date": "2026-06-29",
         "report_type": "Q", "fiscal_year": 2026, "fiscal_quarter": 4},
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
    assert "earnings rows to purge: 2" in out
    assert not [s for s in cursor.executed if s.startswith(("DELETE", "CREATE", "INSERT"))]
    assert len(cursor.rows) == 3


def test_purge_apply_backs_up_then_deletes_and_is_idempotent(capsys):
    cursor = _PurgeCursor(_rows(),
                          watch=[{"user_id": 7, "symbol": "ST/HK/2967.HK", "market": "HK"}])
    with _patched_db(cursor):
        assert purge.main(["--apply"]) == 0
        assert len(cursor.rows) == 1 and cursor.rows[0]["symbol"] == "2967.HK"
        assert [args[0] for args in cursor.backed_up] == [1, 2]
        assert json.loads(cursor.backed_up[0][3])["symbol"] == "ST/HK/2967.HK"
        backed_up = len(cursor.backed_up)

        # Second apply selects nothing: the same predicate no longer matches.
        assert purge.main(["--apply"]) == 0
    assert len(cursor.backed_up) == backed_up
    assert "nothing to purge" in capsys.readouterr().out
    # The user's watchlist row is reported, never deleted.
    assert not [s for s in cursor.executed if s.startswith("DELETE FROM watchlist")]


def test_purge_keeps_a_servable_row_matching_the_purged_company():
    """``2967.HK 2026-06-29 Q`` is the real twin of the counter-id row."""
    cursor = _PurgeCursor(_rows())
    with _patched_db(cursor):
        purge.main(["--apply"])
    assert [(r["symbol"], r["report_date"], r["report_type"]) for r in cursor.rows] == [
        ("2967.HK", "2026-06-29", "Q")
    ]
