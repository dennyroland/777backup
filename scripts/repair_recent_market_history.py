"""Fill missing exchange-session bars without overwriting stored history."""

import json
import os
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

import exchange_calendars as xcals
import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from market_scan_store import _symbol_frame, recalculate_latest_scan_rows


def repair(db_path: Path):
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        saved = connection.execute(
            "SELECT session_date,members,results FROM daily_market_scans ORDER BY session_date DESC LIMIT 2"
        ).fetchall()
        if not saved:
            print("No published snapshot; nothing to repair.", flush=True)
            return
        latest = date.fromisoformat(saved[0]["session_date"])
        prior = date.fromisoformat(saved[1]["session_date"]) if len(saved) > 1 else latest - timedelta(days=14)
        calendar = xcals.get_calendar("XNYS")
        sessions = calendar.sessions_in_range(pd.Timestamp(prior + timedelta(days=1)), pd.Timestamp(latest))
        symbols = sorted(set(json.loads(saved[0]["results"] or "{}")))
        existing_scans = {row[0] for row in connection.execute(
            "SELECT session_date FROM daily_market_scans WHERE session_date>? AND session_date<=?",
            (prior.isoformat(), latest.isoformat()),
        )}
        missing_by_day = {}
        for stamp in sessions:
            day = stamp.date().isoformat()
            present = {row[0] for row in connection.execute("SELECT symbol FROM market_bars WHERE day=?", (day,))}
            absent = set(symbols) - present
            if absent:
                missing_by_day[day] = absent
            elif day not in existing_scans and day != latest.isoformat():
                # No missing bars means this session already has usable history.
                continue
        if not missing_by_day:
            # Signal rows are a derived snapshot. Recompute the entire latest
            # publication even when no new bars were downloaded, so rows left
            # stale by a prior partial repair cannot keep showing old events.
            symbols = sorted(set(json.loads(saved[0]["results"] or "{}")))
            updated = recalculate_latest_scan_rows(db_path, symbols)
            print(f"No missing session bars found; recomputed {updated} latest rows.", flush=True)
            return

        start_day, end_day = min(missing_by_day), max(missing_by_day)
        pending = sorted(set().union(*missing_by_day.values()))
        print(f"Repairing {len(missing_by_day)} sessions ({start_day}..{end_day}) for {len(pending)} symbols.", flush=True)
        restored_symbols = set()
        unresolved = set(pending)
        for batch_size in (40, 12, 1):
            if not unresolved:
                break
            if batch_size == 1 and len(unresolved) > 80:
                break
            current = sorted(unresolved)
            for offset in range(0, len(current), batch_size):
                batch = current[offset:offset + batch_size]
                try:
                    frame = yf.download(
                        batch, start=start_day, end=(date.fromisoformat(end_day) + timedelta(days=1)).isoformat(),
                        interval="1d", auto_adjust=True, group_by="ticker", threads=4,
                        progress=False, timeout=25, multi_level_index=True,
                    )
                except Exception as exc:
                    print(f"Download batch failed ({len(batch)} symbols): {exc}", flush=True)
                    continue
                for symbol in batch:
                    source = _symbol_frame(frame, symbol, len(batch))
                    if source is None or source.empty or "Close" not in source or "Volume" not in source:
                        continue
                    source = source.copy()
                    index = pd.DatetimeIndex(source.index)
                    if index.tz is not None:
                        index = index.tz_localize(None)
                    source.index = index.normalize()
                    source = source[~source.index.duplicated(keep="last")].sort_index()
                    additions = []
                    for stamp, row in source.iterrows():
                        day = stamp.date().isoformat()
                        if day not in missing_by_day or symbol not in missing_by_day[day]:
                            continue
                        close, volume = row.get("Close"), row.get("Volume")
                        if pd.isna(close) or pd.isna(volume) or float(close) <= 0 or float(volume) < 0:
                            continue
                        def number(key):
                            value = row.get(key)
                            return float(value) if value is not None and pd.notna(value) else None
                        additions.append((symbol, day, number("Open"), number("High"), number("Low"),
                                          float(close), float(volume)))
                    if additions:
                        cursor = connection.executemany(
                            "INSERT OR IGNORE INTO market_bars(symbol,day,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?)",
                            additions,
                        )
                        connection.commit()
                        if cursor.rowcount:
                            restored_symbols.add(symbol)
                    still_missing = False
                    for day in missing_by_day:
                        if symbol in missing_by_day[day] and not connection.execute(
                            "SELECT 1 FROM market_bars WHERE symbol=? AND day=?", (symbol, day)
                        ).fetchone():
                            still_missing = True
                            break
                    if not still_missing:
                        unresolved.discard(symbol)
        # Recalculate every published symbol, not only those for which this
        # run inserted at least one bar. A symbol can still have stale signal
        # dates after a previous partial backfill or failed source response.
        updated = recalculate_latest_scan_rows(db_path, symbols)
        for day in missing_by_day:
            present = {row[0] for row in connection.execute("SELECT symbol FROM market_bars WHERE day=?", (day,))}
            if set(symbols).issubset(present):
                connection.execute(
                    "UPDATE market_scan_backfill SET status='complete',next_retry_at=NULL,last_error=NULL WHERE session_date=?",
                    (day,),
                )
        connection.commit()
        print(f"Restored bars for {len(restored_symbols)} symbols; recomputed {updated} latest rows; "
              f"{len(unresolved)} symbols still need source data.", flush=True)
        for symbol in sorted(unresolved)[:100]:
            print(f"Unresolved: {symbol}", flush=True)
    finally:
        connection.close()


if __name__ == "__main__":
    db_path = Path(os.environ.get("DENNY888_DB_PATH") or "data/market_snapshot.sqlite")
    repair(db_path)
