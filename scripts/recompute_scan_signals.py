"""Recompute published signal summaries from the persisted daily bars."""

import json
import os
import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import market_scan_store

DB_PATH = Path(os.environ.get("DENNY888_DB_PATH") or ROOT / "portfolio.db")


def recompute(db_path=DB_PATH, as_of=None):
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with sqlite3.connect(db_path, timeout=60) as db:
        db.row_factory = sqlite3.Row
        query = "SELECT session_date,results FROM daily_market_scans"
        params = ()
        if as_of:
            query += " WHERE session_date=?"
            params = (date.fromisoformat(as_of).isoformat(),)
        query += " ORDER BY session_date"
        snapshots = db.execute(query, params).fetchall()
        report = []
        db.execute("BEGIN IMMEDIATE")
        for snapshot in snapshots:
            session = date.fromisoformat(snapshot["session_date"])
            results = json.loads(snapshot["results"])
            updated = 0
            for symbol in list(results):
                bars = db.execute(
                    "SELECT day,open,high,low,close,volume FROM market_bars "
                    "WHERE symbol=? AND day<=? ORDER BY day DESC LIMIT ?",
                    (symbol, session.isoformat(), market_scan_store.PRICE_WINDOW),
                ).fetchall()
                if not bars:
                    continue
                frame = pd.DataFrame.from_records(
                    [tuple(row) for row in reversed(bars)],
                    columns=["day", "Open", "High", "Low", "Close", "Volume"],
                ).set_index("day")
                frame.index = pd.to_datetime(frame.index)
                try:
                    row, _ = market_scan_store._calculate(symbol, frame, session)
                except (ValueError, TypeError):
                    continue
                if row != results[symbol]:
                    results[symbol] = row
                    updated += 1
            if updated:
                db.execute(
                    "UPDATE daily_market_scans SET published_at=?,results=? WHERE session_date=?",
                    (timestamp, json.dumps(results, allow_nan=False), session.isoformat()),
                )
            report.append((session.isoformat(), len(results), updated))
        db.commit()
    return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--as-of", help="recompute one YYYY-MM-DD snapshot instead of all snapshots")
    arguments = parser.parse_args()
    for session, count, updated in recompute(as_of=arguments.as_of):
        print(f"{session}: {count} rows; {updated} signal summaries recalculated")
