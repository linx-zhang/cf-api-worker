"""Cron job: fold new activity events into the analytics ledger.

The read path also folds (``load_summary`` calls ``advance``), so this job is a
**safety net**, not the only writer: it guarantees the marker never lags behind
more than an hour even if nobody opens the admin page. That bound is what keeps
a later read's tail small.

The daily retention pass does **not** fold: the hourly run is 45 minutes away,
and a read folds the tail anyway.
"""

from __future__ import annotations

from infra.db import Database
from services.analytics_ledger import refresh_ledger


async def persist_analytics_ledger(db: Database) -> dict:
    """Rebuild the days touched since the marker and move it."""
    return await refresh_ledger(db)
