"""One annual report must not read as two events under two fiscal-year labels.

Issue #162: the sync derives a future annual event's ``fiscal_year`` from the
latest confirmed annual row before it.  The first sync of ``0300.HK
2027-03-29`` only saw the FY2025 report and stored ``fy2026``; the next sync
re-announced the same event one day later, saw that fy2026 row as a closing, and
stored a second ``fy2027`` row.  Production carried 397 such pairs (395 symbols),
each rendered twice by the calendar, both exports and the iCal feed.

Pinned here: the read-boundary fold keeps the row with the smaller fiscal year
(the drift only ever adds a year), leaves real consecutive annual reports alone,
and is visible through the single read entry point the API/calendar/iCal share.
"""
import sys
from datetime import date, datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import db, earnings as earnings_module, fiscal  # noqa: E402
from app.ical import generate_ical  # noqa: E402

STAMP = datetime(2026, 11, 29, 9, 0)


def _row(symbol="0300.HK", market="HK", report_date=date(2027, 3, 29),
         fiscal_year=2026, fiscal_quarter=4, report_type="A", row_id=1,
         eps_estimate=7.232372, eps_actual=None, ident=True):
    return {
        "id": row_id, "symbol": symbol, "market": market,
        "company_name": symbol, "company_name_en": symbol,
        "report_date": report_date, "report_type": report_type,
        "fiscal_year": fiscal_year if ident else None,
        "fiscal_quarter": fiscal_quarter if ident else None,
        "eps_estimate": eps_estimate, "revenue_estimate": 1_000.0,
        "eps_actual": eps_actual, "revenue_actual": None,
        "is_predicted": False, "date_status": "scheduled",
        "date_source": "longbridge", "estimate_source": "longbridge",
        "estimate_as_of": STAMP, "estimate_currency": "HKD",
        "estimate_basis": "consensus", "actual_source": None,
        "actual_as_of": None, "actual_currency": None, "actual_basis": None,
        "updated_at": STAMP,
    }


def _ids(rows):
    return [row["id"] for row in rows]


# ── the fold ──────────────────────────────────────────────────────────────

def test_the_named_production_pair_folds_to_the_original_year():
    original = _row(row_id=499915, eps_estimate=7.232372)
    shadow = _row(row_id=528141, report_date=date(2027, 3, 30),
                  fiscal_year=2027, eps_estimate=7.256838)

    kept = fiscal.collapse_fiscal_duplicates([original, shadow])

    assert _ids(kept) == [499915]
    assert kept[0]["fiscal_year"] == 2026
    assert kept[0]["report_date"] == date(2027, 3, 29)


def test_the_other_two_universe_symbols_fold_too():
    rows = [
        _row(symbol="9992.HK", row_id=448046, report_date=date(2027, 3, 19)),
        _row(symbol="9992.HK", row_id=807651, report_date=date(2027, 3, 24), fiscal_year=2027),
        _row(symbol="ONDS", market="US", row_id=467559, report_date=date(2027, 3, 17)),
        _row(symbol="ONDS", market="US", row_id=802244, report_date=date(2027, 3, 23), fiscal_year=2027),
    ]

    kept = fiscal.collapse_fiscal_duplicates(rows)

    assert _ids(kept) == [467559, 448046]


def test_a_chain_of_shadows_keeps_only_the_first_label():
    rows = [
        _row(row_id=1, report_date=date(2027, 3, 29), fiscal_year=2026),
        _row(row_id=2, report_date=date(2027, 4, 3), fiscal_year=2027),
        _row(row_id=3, report_date=date(2027, 4, 8), fiscal_year=2028),
    ]

    assert _ids(fiscal.collapse_fiscal_duplicates(rows)) == [1]


def test_two_real_annual_reports_a_year_apart_stay():
    rows = [
        _row(row_id=1, report_date=date(2026, 3, 30), fiscal_year=2025),
        _row(row_id=2, report_date=date(2027, 3, 29), fiscal_year=2026),
    ]

    assert _ids(fiscal.collapse_fiscal_duplicates(rows)) == [1, 2]


def test_adjacent_dates_of_different_quarters_stay():
    rows = [
        _row(row_id=1, report_date=date(2027, 3, 29), fiscal_year=2026, fiscal_quarter=4),
        _row(row_id=2, report_date=date(2027, 4, 5), fiscal_year=2027, fiscal_quarter=1),
    ]

    assert _ids(fiscal.collapse_fiscal_duplicates(rows)) == [1, 2]


def test_a_pair_outside_the_fourteen_day_window_stays():
    rows = [
        _row(row_id=1, report_date=date(2027, 3, 1), fiscal_year=2026),
        _row(row_id=2, report_date=date(2027, 3, 16), fiscal_year=2027),
    ]

    assert _ids(fiscal.collapse_fiscal_duplicates(rows)) == [1, 2]
    assert fiscal.SHADOW_FISCAL_YEAR_WINDOW_DAYS == 14


def test_rows_without_a_fiscal_identity_pass_through():
    rows = [
        _row(row_id=1, symbol="FJTSY", market="US", ident=False),
        _row(row_id=2, symbol="FJTSY", market="US", report_date=date(2027, 3, 30),
             fiscal_year=2027, ident=False),
    ]

    assert _ids(fiscal.collapse_fiscal_duplicates(rows)) == [1, 2]


def test_a_release_and_a_disclosure_on_one_date_still_fold_to_the_release():
    rows = [
        _row(row_id=1, report_type="A", report_date=date(2027, 8, 28), fiscal_year=2027),
        _row(row_id=2, report_type="Q", report_date=date(2027, 8, 28), fiscal_year=2026),
    ]

    kept = fiscal.collapse_fiscal_duplicates(rows)

    assert _ids(kept) == [2]


def test_a_shadow_never_hides_the_row_that_carries_actuals():
    rows = [
        _row(row_id=1, report_date=date(2027, 3, 29), fiscal_year=2026),
        _row(row_id=2, report_date=date(2027, 3, 30), fiscal_year=2027, eps_actual=7.24),
    ]

    assert _ids(fiscal.collapse_fiscal_duplicates(rows)) == [1, 2]


# ── the single read entry point: API/calendar, export and iCal agree ──────

class _ReadCursor:
    def __init__(self, earning_rows):
        self.earning_rows = list(earning_rows)
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(str(sql).split()))

    def fetchall(self):
        if "FROM earnings_estimate_snapshots" in self.statements[-1]:
            return []
        return list(self.earning_rows)

    def fetchone(self):  # pragma: no cover - the read path only uses fetchall
        return None


class _ReadConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self._cursor

    def __exit__(self, *args):
        return False

    def cursor(self, *args, **kwargs):
        return self._cursor


def _read(rows):
    cursor = _ReadCursor(rows)
    with mock.patch.object(db, "db_cursor", lambda: _ReadConn(cursor)):
        return earnings_module.fetch_earnings_from_db()


def _ical_row(row):
    payload = dict(row)
    payload.update({
        "estimate_collected_at": None,
        "revenue_estimate_currency": row.get("estimate_currency"),
        "eps_estimate_currency": row.get("estimate_currency"),
    })
    return payload


def test_the_read_boundary_returns_one_row_for_the_pair():
    rows = _read([_row(row_id=499915), _row(row_id=528141, report_date=date(2027, 3, 30),
                                          fiscal_year=2027)])

    assert _ids(rows) == [499915]
    assert rows[0]["fiscal_year"] == 2026


def test_the_subscription_feed_emits_one_event_for_the_pair():
    rows = _read([_row(row_id=499915), _row(row_id=528141, report_date=date(2027, 3, 30),
                                          fiscal_year=2027)])

    ics = generate_ical([_ical_row(row) for row in rows], title_lang="zh")

    assert ics.count("BEGIN:VEVENT") == 1
    assert "FY2026-Q4" in ics
    assert "FY2027-Q4" not in ics
    assert "DTSTART;VALUE=DATE:20270329" in ics
