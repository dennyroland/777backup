import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from market_scan_store import (
    _calculate,
    _db,
    _download_results,
    init_schema,
    recompute_latest_snapshot_signals,
    volume_spike_date,
)


class ScanHistoryFallbackTests(unittest.TestCase):
    def test_volume_baseline_discards_two_largest_previous_volumes(self):
        dates = pd.bdate_range("2026-01-01", periods=65)
        baseline = pd.Series([100.0] * 58 + [10_000.0, 8_000.0], index=dates[:60])
        recent = pd.Series([151.0, 100.0, 100.0, 100.0, 100.0], index=dates[60:])

        self.assertEqual(volume_spike_date(baseline, recent), dates[60].date().isoformat())

        recent.iloc[0] = 150.0
        self.assertEqual(volume_spike_date(baseline, recent), "")

    def test_zero_transition_uses_histogram_even_while_macd_is_below_zero(self):
        dates = pd.bdate_range(end="2026-11-27", periods=104)
        dates = dates[dates.date != date(2026, 11, 26)][-103:]
        close = np.r_[np.linspace(100, 50, 100), np.linspace(50, 60, 3)]
        frame = pd.DataFrame({"Close": close, "Volume": np.full(len(close), 1000.0)}, index=dates)

        row, _ = _calculate("TEST", frame, date(2026, 11, 27))

        self.assertEqual(row["positive"], dates[100].date().isoformat())
        self.assertLess(row["macd"], 0)
        self.assertEqual(row["negative"], "")

    def test_latest_snapshot_migration_replaces_old_black_line_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "portfolio.sqlite3"
            dates = pd.bdate_range(end="2026-11-27", periods=104)
            dates = dates[dates.date != date(2026, 11, 26)][-103:]
            close = np.r_[np.linspace(100, 50, 100), np.linspace(50, 60, 3)]
            with _db(db_path) as db:
                init_schema(db)
                db.executemany(
                    "INSERT INTO market_bars(symbol,day,close,volume) VALUES(?,?,?,?)",
                    [("TEST", day.date().isoformat(), float(value), 1000.0)
                     for day, value in zip(dates, close)],
                )
                db.execute(
                    "INSERT INTO daily_market_scans(session_date,published_at,members,results,missing) "
                    "VALUES(?,?,?,?,?)",
                    ("2026-11-27", "before", '{"all":["TEST"]}',
                     '{"TEST":{"symbol":"TEST","date":"2026-11-27","positive":"2026-11-27"}}', "{}"),
                )

            result = recompute_latest_snapshot_signals(db_path)
            with _db(db_path, readonly=True) as db:
                saved = json.loads(db.execute(
                    "SELECT results FROM daily_market_scans WHERE session_date='2026-11-27'"
                ).fetchone()["results"])["TEST"]

            self.assertTrue(result["migrated"])
            self.assertEqual(saved["positive"], dates[100].date().isoformat())
            self.assertLess(saved["macd"], 0)
            self.assertFalse(recompute_latest_snapshot_signals(db_path)["migrated"])

    def test_short_mismatched_yahoo_history_retries_full_window(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "portfolio.sqlite3"
            prior_days = [day for day in pd.bdate_range(end="2026-11-25", periods=205)
                          if day.date() != date(2026, 11, 26)][-200:]
            with _db(db_path) as db:
                init_schema(db)
                db.executemany(
                    "INSERT INTO market_bars(symbol,day,close,volume) VALUES(?,?,?,?)",
                    [("AAA", day.date().isoformat(), 100 + index / 10, 1000)
                     for index, day in enumerate(prior_days)],
                )

            calls = []

            def download(tickers, *, start, end, **options):
                range_days = (date.fromisoformat(end) - date.fromisoformat(start)).days
                calls.append((list(tickers), range_days))
                target = date.fromisoformat(end) - timedelta(days=1)
                if range_days < 100:
                    dates = pd.bdate_range(end=target, periods=33)
                    close = np.linspace(500, 510, len(dates))
                else:
                    dates = pd.bdate_range(end=target, periods=209)
                    dates = dates[dates.date != date(2026, 11, 26)]
                    close = np.linspace(100, 120, len(dates))
                return pd.DataFrame(
                    {"Close": close, "Volume": np.full(len(dates), 1000.0)},
                    index=dates,
                )

            rows, bars, missing, _ = _download_results(
                ["AAA"], date(2026, 11, 27), download,
                db_path=db_path, published_rows={},
            )

            self.assertEqual(calls[0][1], 46)
            self.assertEqual(calls[1][1], 391)
            self.assertEqual(rows["AAA"]["date"], "2026-11-27")
            self.assertEqual(rows["AAA"]["bar_count"], 200)
            self.assertEqual(len(bars), 200)
            self.assertEqual(missing, {})


if __name__ == "__main__":
    unittest.main()
