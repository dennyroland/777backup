"""Publish preliminary and confirmation scans after the official US equity close."""

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd


NEW_YORK = ZoneInfo("America/New_York")
PRELIMINARY_DELAY = timedelta(minutes=60)
CONFIRMATION_DELAY = timedelta(minutes=120)


def _latest_due_close(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    cutoff = now.astimezone(timezone.utc) - PRELIMINARY_DELAY
    market = xcals.get_calendar("XNYS")
    session = market.date_to_session(cutoff.astimezone(NEW_YORK).date(), direction="previous")
    if market.session_close(session) > cutoff:
        session = market.previous_session(session)
    return market.session_close(session)


def latest_due_session(now: datetime) -> date:
    """Return the most recent session eligible for its preliminary scan."""
    return _latest_due_close(now).date()


def run_if_due(db_path: Path, now: datetime):
    from market_scan_store import needs_scheduled_scan, run_scan

    close = _latest_due_close(now)
    target = close.date()
    phase = "confirmation" if now.astimezone(timezone.utc) >= close + CONFIRMATION_DELAY else "preliminary"
    import market_scan_store

    # Persist the exchange-session backlog before touching today's scan. This
    # also covers machines that were powered off while the timer was missed.
    market_scan_store.enqueue_backfill_sessions(db_path, target)
    if needs_scheduled_scan(db_path, target, phase=phase, now=now):
        try:
            result = run_scan(db_path, target, phase=phase)
        except Exception as exc:
            market_scan_store.finish_backfill_attempt(db_path, target, error=str(exc), now=now)
            raise
        market_scan_store.finish_backfill_attempt(db_path, target, now=now)
        return result

    pending = market_scan_store.next_backfill_session(
        db_path, target, now=now, include_latest=(phase == "confirmation"))
    if pending:
        old_session = date.fromisoformat(pending["session_date"])
        old_phase = "confirmation" if pending["published"] else "preliminary"
        roster = market_scan_store.backfill_roster(db_path, old_session)
        loader = (lambda: roster) if roster else None
        try:
            result = run_scan(db_path, old_session, phase=old_phase, load_universe=loader,
                              persist_universe=roster is None)
        except Exception as exc:
            market_scan_store.finish_backfill_attempt(db_path, old_session, error=str(exc), now=now)
            return {"status": "backfill_pending", "as_of": old_session.isoformat(), "error": str(exc)}
        market_scan_store.finish_backfill_attempt(db_path, old_session, now=now)
        return result
    return None


if __name__ == "__main__":
    db_path = Path(os.environ.get("DENNY888_DB_PATH") or Path(__file__).with_name("portfolio.db"))
    result = run_if_due(db_path, datetime.now(timezone.utc))
    if result is not None:
        print(f"Market scan {result['as_of']} {result['phase']} {result['status']} "
              f"({result['count']}/{result['target_count']} symbols)", flush=True)
