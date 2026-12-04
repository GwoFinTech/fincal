#!/usr/bin/env python3
"""Rebuild the (symbol, market) search index (Issue #162).

Runs as the last pipeline stage, after every stage that can change a company name
(`longbridge` and `futu` write `earnings.company_name`, `stock_names` writes the
cache). It is cheap (~400 ms for 10k codes) and keeps `/api/search` — the only
endpoint that used to scan 44k rows per keystroke — reading a 10k-row table.

Also safe to run by hand after any out-of-band write to `earnings` or
`stock_names`; a stale index answers with the names it last saw, and nothing in
the database tells you that.
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import stage_timeout  # noqa: E402
from app.db import init_db  # noqa: E402
from app.search_index import refresh_search_index  # noqa: E402
from app.sync_audit import start_run, finish_run  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def main() -> int:
    """Audited entrypoint: rebuild the index, then record the stage verdict.

    Exit code is non-zero when the rebuild failed, so a stale index is visible as a
    failed stage rather than as search quietly answering with old names.
    """
    init_db()
    run_id = start_run("search_index", "local",
                       idempotency_key="search_index:full",
                       timeout_seconds=stage_timeout("search_index"))
    if run_id is None:
        logger.info("search index refresh already running, skipping")
        return 0
    try:
        count = refresh_search_index()
        finish_run(run_id, status="success", record_count=count,
                   details={"symbols": count})
    except Exception as exc:  # noqa: BLE001
        logger.exception("search index refresh failed")
        finish_run(run_id, status="failed", error_code="search_index_refresh_failed",
                   details={"error": str(exc)})
        return 1
    logger.info("Search index complete: %d symbols", count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
