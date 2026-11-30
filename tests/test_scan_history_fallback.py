import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from market_scan_store import _db, _download_results, init_schema


class ScanHistoryFallbackTests(unittest.TestCase):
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
