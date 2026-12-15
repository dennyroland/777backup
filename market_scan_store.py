"""Compute one closed-session scan and publish it transactionally for web readers."""

import json
import math
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf


GROUP_LABELS = {
    "sp500": "S&P 500", "midcap400": "MidCap 400", "dow": "道瓊工業", "healthcare": "醫療保健", "financial": "金融",
    "telecom": "電信營運商", "consumer": "消費品", "energy": "AI電力",
    "russell2000": "羅素2000", "sheet": "觀察清單", "etf": "ETF清單", "nasdaq": "Nasdaq",
}
PRICE_WINDOW = 200
EVENT_WINDOW = 3
MACD_CROSS_WINDOW = 120
VOLUME_WINDOW = 5
VOLUME_BASELINE_WINDOW = 60
MINIMUM_PRICE_BARS = 35
MINIMUM_VOLUME_BARS = VOLUME_WINDOW + VOLUME_BASELINE_WINDOW
SIGNAL_DEFINITION_MIGRATION = "histogram-zero-volume-trim-v2"
MARKET_DATA_REFRESH_MIGRATION = "authoritative-yahoo-rebuild-2026-11-30-v2"
MAX_CONFIRMATION_RETRIES = 5
RETRY_INTERVAL = timedelta(hours=1)
PERMANENTLY_EXCLUDED_SYMBOLS = frozenset({"POWB", "SVA"})


class ScanUnavailable(RuntimeError):
    """A scheduled run could not publish a usable market snapshot."""


@lru_cache(maxsize=32)
def _recent_xnys_dates(latest_day, window):
    import exchange_calendars as xcals

    calendar = xcals.get_calendar("XNYS")
    sessions = calendar.sessions_in_range(
        pd.Timestamp(latest_day - timedelta(days=14)), pd.Timestamp(latest_day)
    )[-window:]
    return tuple(stamp.date().isoformat() for stamp in sessions)


def _keep_latest_opposed_signal(events, first_kind, second_kind):
    first_date, second_date = events.get(first_kind, ""), events.get(second_kind, "")
    if first_date and second_date:
        older_kind = second_kind if first_date > second_date else first_kind
        events[older_kind] = ""
    return events


def _normalize_recent_signals(events):
    _keep_latest_opposed_signal(events, "positive", "negative")
    _keep_latest_opposed_signal(events, "golden", "death")
    return events


def qualifying_volume_spike_dates(volume):
    """Return dates that were the 5-session peak versus the trimmed prior-60 mean."""
    values = pd.to_numeric(volume, errors="coerce")
    required = VOLUME_WINDOW + VOLUME_BASELINE_WINDOW
    dates = set()
    for end in range(required - 1, len(values)):
        baseline = values.iloc[end - required + 1:end - VOLUME_WINDOW + 1]
        recent = values.iloc[end - VOLUME_WINDOW + 1:end + 1]
        day = volume_spike_date(baseline, recent)
        if day:
            dates.add(day)
    return sorted(dates)


def volume_spike_date(baseline, recent):
    """Evaluate one latest-five window against the trimmed preceding-60 mean."""
    if (len(baseline) != VOLUME_BASELINE_WINDOW or len(recent) != VOLUME_WINDOW
            or baseline.isna().any() or recent.isna().any()):
        return ""
    # Remove the two biggest historical-volume outliers; averaging the
    # largest 58 would incorrectly remove the two smallest observations.
    baseline_mean = float(baseline.nsmallest(VOLUME_BASELINE_WINDOW - 2).mean())
    if baseline_mean > 0 and float(recent.max()) > baseline_mean * 1.5:
        return pd.Timestamp(recent.idxmax()).date().isoformat()
    return ""


def init_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS daily_market_scans (
        session_date TEXT PRIMARY KEY, published_at TEXT NOT NULL, members TEXT NOT NULL,
        results TEXT NOT NULL, missing TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan_attempts (
        id INTEGER PRIMARY KEY, session_date TEXT NOT NULL, started_at TEXT NOT NULL,
        finished_at TEXT, status TEXT NOT NULL, target_count INTEGER NOT NULL DEFAULT 0,
        result_count INTEGER NOT NULL DEFAULT 0, error TEXT, missing TEXT NOT NULL DEFAULT '{}',
        corrected_bars INTEGER NOT NULL DEFAULT 0)""")
    attempt_columns = {row[1] for row in db.execute("PRAGMA table_info(market_scan_attempts)")}
    if "corrected_bars" not in attempt_columns:
        db.execute("ALTER TABLE market_scan_attempts ADD COLUMN corrected_bars INTEGER NOT NULL DEFAULT 0")
    # NULL pending means a confirmation has started but none has been published yet.
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan_confirmations (
        session_date TEXT PRIMARY KEY, first_attempt_id INTEGER NOT NULL, pending TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan_backfill_state (
        id INTEGER PRIMARY KEY CHECK(id=1), last_enqueued_session TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan_backfill (
        session_date TEXT PRIMARY KEY, members TEXT, roster_source_date TEXT,
        status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
        next_retry_at TEXT, last_error TEXT)""")
    if not db.execute("SELECT 1 FROM market_scan_backfill_state WHERE id=1").fetchone():
        latest = db.execute("SELECT MAX(session_date) FROM daily_market_scans").fetchone()[0] or ""
        db.execute("INSERT INTO market_scan_backfill_state(id,last_enqueued_session) VALUES(1,?)", (latest,))
    db.execute("""CREATE TABLE IF NOT EXISTS market_invalid_symbols (
        symbol TEXT PRIMARY KEY, confirmed_at TEXT NOT NULL, reason TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_bars (
        symbol TEXT NOT NULL, day TEXT NOT NULL, close REAL NOT NULL, volume REAL NOT NULL,
        PRIMARY KEY(symbol,day))""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan_migrations (
        migration_key TEXT PRIMARY KEY, applied_at TEXT NOT NULL)""")
    # Keep old market snapshots readable while adding the OHLC required for
    # database-backed candlestick charts.
    bar_columns = {row[1] for row in db.execute("PRAGMA table_info(market_bars)")}
    for column in ("open", "high", "low"):
        if column not in bar_columns:
            db.execute(f"ALTER TABLE market_bars ADD COLUMN {column} REAL")
    db.execute("""CREATE TABLE IF NOT EXISTS market_universe_lists (
        list_key TEXT NOT NULL, symbol TEXT NOT NULL, position INTEGER NOT NULL,
        updated_at TEXT NOT NULL, read_at TEXT, confirmed_at TEXT,
        PRIMARY KEY(list_key,symbol))""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(market_universe_lists)")}
    if "read_at" not in columns:
        db.execute("ALTER TABLE market_universe_lists ADD COLUMN read_at TEXT")
    if "confirmed_at" not in columns:
        db.execute("ALTER TABLE market_universe_lists ADD COLUMN confirmed_at TEXT")


def remove_permanently_excluded_symbols(db_path):
    """Purge operator-excluded tickers from every persisted market/user view."""
    symbols = PERMANENTLY_EXCLUDED_SYMBOLS
    with _db(db_path) as db:
        init_schema(db)
        placeholders = ",".join("?" for _ in symbols)
        values = tuple(sorted(symbols))
        for table in ("market_bars", "market_universe_lists", "holdings", "user_holdings", "alerts"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f"DELETE FROM {table} WHERE symbol IN ({placeholders})", values)
        now = _now()
        db.executemany(
            "INSERT INTO market_invalid_symbols(symbol,confirmed_at,reason) VALUES(?,?,?) "
            "ON CONFLICT(symbol) DO UPDATE SET confirmed_at=excluded.confirmed_at,reason=excluded.reason",
            [(symbol, now, "permanently excluded by operator") for symbol in sorted(symbols)],
        )
        for saved in db.execute("SELECT session_date,members,results,missing FROM daily_market_scans").fetchall():
            members = json.loads(saved["members"])
            results = json.loads(saved["results"])
            missing = json.loads(saved["missing"])
            for key, roster in members.items():
                members[key] = [symbol for symbol in roster if symbol not in symbols]
            for symbol in symbols:
                results.pop(symbol, None)
                missing.pop(symbol, None)
            db.execute("UPDATE daily_market_scans SET members=?,results=?,missing=? WHERE session_date=?",
                       (json.dumps(members), json.dumps(results), json.dumps(missing), saved["session_date"]))
            # Completed attempt counters are surfaced beside this published
            # scan. Keep them aligned with the canonical post-exclusion
            # snapshot, including databases that had already purged symbols
            # but retained their pre-purge counters.
            target_count = len({symbol for roster in members.values() for symbol in roster})
            db.execute("UPDATE market_scan_attempts SET target_count=?,result_count=? "
                       "WHERE session_date=? AND status='complete'",
                       (target_count, len(results), saved["session_date"]))
        for attempt in db.execute("SELECT id,missing FROM market_scan_attempts").fetchall():
            missing = json.loads(attempt["missing"] or "{}")
            changed = False
            for symbol in symbols:
                changed |= missing.pop(symbol, None) is not None
            if changed:
                db.execute("UPDATE market_scan_attempts SET missing=? WHERE id=?",
                           (json.dumps(missing), attempt["id"]))
        for confirmation in db.execute("SELECT session_date,pending FROM market_scan_confirmations").fetchall():
            if confirmation["pending"] is None:
                continue
            pending = [symbol for symbol in json.loads(confirmation["pending"]) if symbol not in symbols]
            db.execute("UPDATE market_scan_confirmations SET pending=? WHERE session_date=?",
                       (json.dumps(pending), confirmation["session_date"]))


def save_sheet_lists(db_path, groups, *, read_at=None):
    """Replace the persisted Google Sheet lists with the scan's roster-read time."""
    updated_at = read_at or _now()
    with _db(db_path) as db:
        init_schema(db)
        invalid = ({row[0] for row in db.execute("SELECT symbol FROM market_invalid_symbols")}
                   | PERMANENTLY_EXCLUDED_SYMBOLS)
        for list_key in ("sheet", "etf"):
            symbols = [symbol for symbol in groups.get(list_key, []) if symbol not in invalid]
            db.execute("DELETE FROM market_universe_lists WHERE list_key=?", (list_key,))
            db.executemany(
                "INSERT INTO market_universe_lists(list_key,symbol,position,updated_at,read_at) VALUES(?,?,?,?,?)",
                [(list_key, symbol, position, updated_at, updated_at) for position, symbol in enumerate(symbols, 1)],
            )


def confirm_sheet_lists(db_path, confirmed_at):
    """Stamp both sheet lists with the completion time of the shared confirmation scan."""
    with _db(db_path) as db:
        init_schema(db)
        db.execute("UPDATE market_universe_lists SET confirmed_at=? WHERE list_key IN ('sheet','etf')",
                   (confirmed_at,))


@contextmanager

def _db(path, *, readonly=False):
    address = Path(path).resolve().as_uri() + "?mode=ro" if readonly else str(path)
    with closing(sqlite3.connect(address, uri=readonly, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        yield db


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def latest_completed_session(db_path):
    if not Path(db_path).is_file():
        return None
    with _db(db_path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_market_scans'").fetchone():
            return None
        latest = db.execute("SELECT MAX(session_date) FROM daily_market_scans").fetchone()[0]
    return date.fromisoformat(latest) if latest else None


def _confirmation(db, day):
    # Web requests and the scheduler also read snapshots written before this table existed.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_scan_confirmations'").fetchone():
        return None
    return db.execute("SELECT * FROM market_scan_confirmations WHERE session_date=?", (day,)).fetchone()

def _retry_interval_elapsed(db, session_date, *, after_id=0, now=None):
    if now is None:
        return True
    latest = db.execute("""SELECT started_at,finished_at,status FROM market_scan_attempts
                           WHERE session_date=? AND id>? ORDER BY id DESC LIMIT 1""",
                        (session_date, after_id)).fetchone()
    if latest is None:
        return True
    if latest["status"] == "running":
        return False
    completed = latest["finished_at"] or latest["started_at"]
    try:
        current = now if now.utcoffset() is not None else now.replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(completed) + RETRY_INTERVAL <= current.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return False


def needs_scheduled_scan(db_path, session_date, *, phase="preliminary", max_partial_retries=MAX_CONFIRMATION_RETRIES, now=None):
    if phase not in ("preliminary", "confirmation"):
        raise ValueError("未知的掃描階段。")
    latest = latest_completed_session(db_path)
    if latest != session_date:
        if latest is not None and latest > session_date:
            # Do not abandon a previously published session just because a
            # newer session exists. Only retry sessions with explicit pending
            # confirmation symbols; completed history remains frozen.
            if phase != "confirmation" or not Path(db_path).is_file():
                return False
            day = session_date.isoformat()
            with _db(db_path, readonly=True) as db:
                confirmation = _confirmation(db, day)
                if (confirmation is None or confirmation["pending"] in (None, "[]")):
                    return False
                retries = db.execute(
                    "SELECT COUNT(*) FROM market_scan_attempts WHERE session_date=? AND id>?",
                    (day, confirmation["first_attempt_id"]),
                ).fetchone()[0]
                return retries < max_partial_retries and _retry_interval_elapsed(
                    db, day, after_id=confirmation["first_attempt_id"] - 1, now=now)
        if not Path(db_path).is_file():
            return True
        with _db(db_path, readonly=True) as db:
            attempted = db.execute("SELECT COUNT(*) FROM market_scan_attempts WHERE session_date=?",
                                   (session_date.isoformat(),)).fetchone()[0]
        if attempted == 0:
            return True
        if attempted > max_partial_retries:
            return False
        with _db(db_path, readonly=True) as db:
            return _retry_interval_elapsed(db, session_date.isoformat(), now=now)
    day = session_date.isoformat()
    with _db(db_path, readonly=True) as db:
        db.execute("BEGIN")
        confirmation = _confirmation(db, day)
        if phase == "confirmation":
            if confirmation is None:
                return True
            if confirmation["pending"] == "[]":
                return False
            retries = db.execute("SELECT COUNT(*) FROM market_scan_attempts WHERE session_date=? AND id>?",
                                 (day, confirmation["first_attempt_id"])).fetchone()[0]
            return retries < max_partial_retries and _retry_interval_elapsed(
                db, day, after_id=confirmation["first_attempt_id"] - 1, now=now)
        return False

def _load_groups(loader):
    if loader is None:
        from market_universe import load_universe
        loader = load_universe
    try:
        raw = loader()
        groups = {}
        for name in GROUP_LABELS:
            symbols = raw[name]
            if not isinstance(symbols, (list, tuple)) or not all(isinstance(s, str) and s for s in symbols):
                raise ValueError(name)
            groups[name] = [symbol for symbol in dict.fromkeys(symbols)
                            if symbol not in PERMANENTLY_EXCLUDED_SYMBOLS]
            if name not in ("sheet", "etf") and not groups[name]:
                raise ValueError(name)
        return groups
    except Exception as exc:
        raise ScanUnavailable("無法取得完整的掃描名單。") from exc


def _symbol_frame(frame, symbol, batch_size):
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    if not isinstance(frame.columns, pd.MultiIndex):
        return frame if batch_size == 1 else None
    for level in range(frame.columns.nlevels):
        if symbol in frame.columns.get_level_values(level):
            return frame.xs(symbol, axis=1, level=level)
    return None


def _extend_confirmed_history(db_path, symbol, fresh, published_count, session):
    """Reuse older close/volume history only when fresh prices match its stored suffix."""
    if len(fresh) < 2 or published_count < MINIMUM_PRICE_BARS:
        return fresh
    with _db(db_path, readonly=True) as db:
        previous = db.execute("""SELECT day,open,high,low,close,volume FROM market_bars WHERE symbol=? AND day<=?
                                 ORDER BY day DESC LIMIT ?""",
                              (symbol, session.isoformat(), PRICE_WINDOW)).fetchall()
    if len(previous) < MINIMUM_PRICE_BARS:
        return fresh
    stored = pd.DataFrame.from_records(previous[::-1], columns=["day", "Open", "High", "Low", "Close", "Volume"])
    stored.index = pd.to_datetime(stored.pop("day"))
    overlap = stored.loc[stored.index.intersection(fresh.index)]
    if overlap.empty or not np.allclose(
            overlap["Close"], fresh.loc[overlap.index, "Close"], rtol=0, atol=0.00001):
        return fresh
    # Fresh values replace matching rows; cached bars after Yahoo's latest
    # response preserve the latest known close for this session.
    combined = pd.concat([stored.loc[~stored.index.isin(fresh.index)], fresh])
    return combined[~combined.index.duplicated(keep="last")].sort_index().tail(PRICE_WINDOW)


def qualifying_macd_crosses(macd, signal):
    """Return effective signal-line crosses confirmed after the latest MACD extreme in each zero-axis phase."""
    result = {"golden": [], "death": []}
    if len(macd) != len(signal) or len(macd) < 2:
        return result

    side = -1 if float(macd.iloc[0]) <= 0 else 1
    extreme_index = 0
    extreme_value = float(macd.iloc[0])
    candidate = None

    def finish():
        if candidate is not None:
            result["golden" if side < 0 else "death"].append(candidate)

    for index in range(1, len(macd)):
        current_macd = float(macd.iloc[index])
        current_signal = float(signal.iloc[index])
        current_side = -1 if current_macd <= 0 else 1
        if current_side != side:
            finish()
            side = current_side
            extreme_index = index
            extreme_value = current_macd
            candidate = None
            continue

        makes_new_extreme = current_macd < extreme_value if side < 0 else current_macd > extreme_value
        if makes_new_extreme:
            extreme_index = index
            extreme_value = current_macd
            candidate = None

        if index <= extreme_index:
            continue
        previous_macd = float(macd.iloc[index - 1])
        previous_signal = float(signal.iloc[index - 1])
        crossed_up = previous_macd <= previous_signal and current_macd > current_signal
        crossed_down = previous_macd >= previous_signal and current_macd < current_signal
        if side < 0 and crossed_up:
            candidate = index
        elif side > 0 and crossed_down:
            candidate = index

    finish()
    return result


def _cached_history_count(db_path, symbol, session):
    if not db_path or not Path(db_path).is_file():
        return 0
    with _db(db_path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_bars'").fetchone():
            return 0
        rows = db.execute("SELECT close,volume FROM market_bars WHERE symbol=? AND day<=? "
                          "ORDER BY day DESC LIMIT ?",
                          (symbol, session.isoformat(), PRICE_WINDOW)).fetchall()
    count = 0
    for row in rows:
        if row["close"] is None or row["volume"] is None:
            break
        count += 1
    return count


def _cached_frame(db_path, symbol, session):
    if not db_path or not Path(db_path).is_file():
        return None
    with _db(db_path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_bars'").fetchone():
            return None
        records = db.execute("SELECT day,open,high,low,close,volume FROM market_bars "
                             "WHERE symbol=? AND day<=? ORDER BY day DESC LIMIT ?",
                             (symbol, session.isoformat(), PRICE_WINDOW)).fetchall()
    if not records:
        return None
    frame = pd.DataFrame.from_records(records[::-1], columns=["day", "Open", "High", "Low", "Close", "Volume"])
    frame.index = pd.to_datetime(frame.pop("day"))
    return frame


def _valid_history_count(frame):
    if frame is None or not {"Close", "Volume"}.issubset(frame.columns):
        return 0
    values = frame[["Close", "Volume"]].apply(pd.to_numeric, errors="coerce")
    return int(values.dropna(subset=["Close", "Volume"]).shape[0])


def _retryable_reason(reason):
    text = str(reason).lower()
    return any(token in text for token in ("無可用日線", "缺少當日收盤", "未提供該代號", "network", "timeout", "連線", "網路", "暫時"))


def enqueue_backfill_sessions(db_path, latest_session):
    """Persist each newly elapsed exchange session and its then-known roster."""
    import exchange_calendars as xcals

    with _db(db_path) as db:
        init_schema(db)
        cursor = db.execute("SELECT last_enqueued_session FROM market_scan_backfill_state WHERE id=1").fetchone()[0]
        if not cursor:
            cursor = latest_session.isoformat()
        start = date.fromisoformat(cursor) + timedelta(days=1)
        if start <= latest_session:
            calendar = xcals.get_calendar("XNYS")
            sessions = calendar.sessions_in_range(pd.Timestamp(start), pd.Timestamp(latest_session))
            previous_members = None
            previous_day = None
            for stamp in sessions:
                day = stamp.date().isoformat()
                saved = db.execute("SELECT members,missing FROM daily_market_scans WHERE session_date=?", (day,)).fetchone()
                if saved:
                    members = saved["members"]
                    source_day = day
                    missing = json.loads(saved["missing"] or "{}")
                    status = "pending" if any(_retryable_reason(reason) for reason in missing.values()) else "complete"
                else:
                    if previous_members is None:
                        previous = db.execute("SELECT session_date,members FROM daily_market_scans WHERE session_date<? "
                                              "ORDER BY session_date DESC LIMIT 1", (day,)).fetchone()
                        if previous:
                            previous_members, previous_day = previous["members"], previous["session_date"]
                    members, source_day, status = previous_members, previous_day, "pending"
                db.execute("""INSERT INTO market_scan_backfill(session_date,members,roster_source_date,status)
                              VALUES(?,?,?,?) ON CONFLICT(session_date) DO UPDATE SET
                              members=CASE WHEN excluded.members IS NOT NULL THEN excluded.members ELSE market_scan_backfill.members END,
                              roster_source_date=CASE WHEN excluded.roster_source_date IS NOT NULL THEN excluded.roster_source_date ELSE market_scan_backfill.roster_source_date END,
                              status=CASE WHEN excluded.status='complete' THEN 'complete' ELSE market_scan_backfill.status END""",
                           (day, members, source_day, status))
                if saved:
                    previous_members, previous_day = saved["members"], day
        # Seed retries for older published sessions that were already marked
        # incomplete before this durable queue was introduced.
        for saved in db.execute("SELECT session_date,members,missing FROM daily_market_scans WHERE session_date<=?",
                                (latest_session.isoformat(),)).fetchall():
            missing = json.loads(saved["missing"] or "{}")
            if any(_retryable_reason(reason) for reason in missing.values()):
                db.execute("""INSERT OR IGNORE INTO market_scan_backfill(session_date,members,roster_source_date,status)
                              VALUES(?,?,?,'pending')""",
                           (saved["session_date"], saved["members"], saved["session_date"]))
        db.execute("UPDATE market_scan_backfill_state SET last_enqueued_session=? WHERE id=1",
                   (latest_session.isoformat(),))

        # An imported snapshot can already contain the latest published day
        # while its durable queue cursor was initialized to that same day.
        # Recover any exchange sessions missing between the two newest saved
        # scans so a one-time/imported gap cannot silently become permanent.
        saved_days = db.execute(
            "SELECT session_date,members,results FROM daily_market_scans WHERE session_date<=? ORDER BY session_date DESC LIMIT 2",
            (latest_session.isoformat(),),
        ).fetchall()
        if len(saved_days) == 2:
            newest_day = date.fromisoformat(saved_days[0]["session_date"])
            older_day = date.fromisoformat(saved_days[1]["session_date"])
            if (newest_day - older_day).days > 1:
                calendar = xcals.get_calendar("XNYS")
                gap_sessions = calendar.sessions_in_range(
                    pd.Timestamp(older_day + timedelta(days=1)),
                    pd.Timestamp(newest_day - timedelta(days=1)),
                )
                required_symbols = set(json.loads(saved_days[0]["results"] or "{}"))
                for stamp in gap_sessions:
                    day = stamp.date().isoformat()
                    if db.execute("SELECT 1 FROM daily_market_scans WHERE session_date=?", (day,)).fetchone():
                        continue
                    present_symbols = {row[0] for row in db.execute(
                        "SELECT symbol FROM market_bars WHERE day=?", (day,)
                    )}
                    if required_symbols.issubset(present_symbols):
                        continue
                    db.execute("""INSERT INTO market_scan_backfill(session_date,members,roster_source_date,status)
                                  VALUES(?,?,?,'pending') ON CONFLICT(session_date) DO UPDATE SET
                                  members=COALESCE(market_scan_backfill.members,excluded.members),
                                  roster_source_date=COALESCE(market_scan_backfill.roster_source_date,excluded.roster_source_date),
                                  status='pending',next_retry_at=NULL,last_error='缺少交易日日線，排入補掃'""",
                               (day, saved_days[1]["members"], saved_days[1]["session_date"]))


def next_backfill_session(db_path, latest_session, *, now=None, include_latest=False):
    """Return the oldest due gap, without dropping it after a retry limit."""
    current = now or datetime.now(timezone.utc)
    current = current.astimezone(timezone.utc) if current.utcoffset() is not None else current.replace(tzinfo=timezone.utc)
    with _db(db_path) as db:
        init_schema(db)
        operator = "<=" if include_latest else "<"
        rows = db.execute("SELECT * FROM market_scan_backfill WHERE status='pending' AND session_date" + operator + "? "
                          "ORDER BY session_date", (latest_session.isoformat(),)).fetchall()
        for row in rows:
            if row["next_retry_at"]:
                try:
                    if datetime.fromisoformat(row["next_retry_at"]) > current:
                        continue
                except ValueError:
                    pass
            result = dict(row)
            result["published"] = bool(db.execute(
                "SELECT 1 FROM daily_market_scans WHERE session_date=?", (row["session_date"],)).fetchone())
            return result
    return None


def finish_backfill_attempt(db_path, session_date, *, error=None, now=None):
    """Close a queue attempt; retry transient gaps indefinitely with capped backoff."""
    current = now or datetime.now(timezone.utc)
    current = current.astimezone(timezone.utc) if current.utcoffset() is not None else current.replace(tzinfo=timezone.utc)
    day = session_date.isoformat()
    refresh_symbols = []
    completed = False
    with _db(db_path) as db:
        init_schema(db)
        queue = db.execute("SELECT attempts FROM market_scan_backfill WHERE session_date=?", (day,)).fetchone()
        if queue is None:
            return
        saved = db.execute("SELECT members,missing,results FROM daily_market_scans WHERE session_date=?", (day,)).fetchone()
        if saved:
            missing = json.loads(saved["missing"] or "{}")
            retryable = any(_retryable_reason(reason) for reason in missing.values())
            if not retryable and error is None:
                db.execute("UPDATE market_scan_backfill SET members=?,roster_source_date=?,status='complete',next_retry_at=NULL,last_error=NULL WHERE session_date=?",
                           (saved["members"], day, day))
                refresh_symbols = list(json.loads(saved["results"] or "{}"))
                completed = True
            else:
                refresh_symbols = []
        if not completed:
            roster = saved["members"] if saved else None
            attempts = int(queue["attempts"]) + 1
            delay = min(RETRY_INTERVAL * (2 ** min(attempts - 1, 5)), timedelta(hours=24))
            next_retry = (current + delay).isoformat(timespec="seconds")
            message = error or ("待補缺漏行情" if saved else "掃描尚未成功發布")
            db.execute("UPDATE market_scan_backfill SET members=COALESCE(?,members),status='pending',attempts=?,next_retry_at=?,last_error=? WHERE session_date=?",
                       (roster, attempts, next_retry, message, day))
    if completed and refresh_symbols:
        recalculate_latest_scan_rows(db_path, refresh_symbols)


def backfill_roster(db_path, session_date):
    with _db(db_path, readonly=True) as db:
        row = db.execute("SELECT members FROM market_scan_backfill WHERE session_date=?", (session_date.isoformat(),)).fetchone()
    return json.loads(row["members"]) if row and row["members"] else None


def _is_explicitly_invalid_ticker(symbol):
    """Only Yahoo's explicit missing-ticker exception is strong enough to purge a symbol."""
    try:
        yf.Ticker(symbol).history(period="5d", interval="1d", raise_errors=True)
    except Exception as exc:
        if type(exc).__name__ == "YFTickerMissingError":
            return str(exc) or "Yahoo Finance 回報代號不存在或已下市"
    return None


def _purge_invalid_symbols(db_path, invalid):
    if not invalid:
        return
    with _db(db_path) as db:
        init_schema(db)
        for symbol, reason in invalid.items():
            db.execute("INSERT OR REPLACE INTO market_invalid_symbols(symbol,confirmed_at,reason) VALUES(?,?,?)",
                       (symbol, _now(), str(reason)))
            db.execute("DELETE FROM market_bars WHERE symbol=?", (symbol,))
            db.execute("DELETE FROM market_universe_lists WHERE symbol=?", (symbol,))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_holdings'").fetchone():
                db.execute("DELETE FROM user_holdings WHERE symbol=?", (symbol,))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='alerts'").fetchone():
                db.execute("DELETE FROM alerts WHERE symbol=?", (symbol,))
        for saved in db.execute("SELECT session_date,members,results,missing FROM daily_market_scans").fetchall():
            members = json.loads(saved["members"])
            changed = False
            for key, roster in members.items():
                filtered = [symbol for symbol in roster if symbol not in invalid]
                changed |= len(filtered) != len(roster)
                members[key] = filtered
            results, missing = json.loads(saved["results"]), json.loads(saved["missing"])
            for symbol in invalid:
                changed |= results.pop(symbol, None) is not None
                changed |= missing.pop(symbol, None) is not None
            if changed:
                db.execute("UPDATE daily_market_scans SET members=?,results=?,missing=? WHERE session_date=?",
                           (json.dumps(members), json.dumps(results), json.dumps(missing), saved["session_date"]))
        for row in db.execute("SELECT session_date,pending FROM market_scan_confirmations WHERE pending IS NOT NULL"):
            pending = [symbol for symbol in json.loads(row["pending"]) if symbol not in invalid]
            db.execute("UPDATE market_scan_confirmations SET pending=? WHERE session_date=?",
                       (json.dumps(pending), row["session_date"]))

def _calculate(symbol, frame, session, *, db_path=None, published_count=0):
    if frame is None or not {"Close", "Volume"}.issubset(frame.columns):
        raise ValueError("無可用日線")
    columns = [column for column in ("Open", "High", "Low", "Close", "Volume") if column in frame.columns]
    if not {"Close", "Volume"}.issubset(columns):
        raise ValueError("無可用日線")
    data = frame[columns].apply(pd.to_numeric, errors="coerce").copy()
    # Daily labels are exchange-local trading dates. Do not convert midnight to a different timezone.
    dates = pd.DatetimeIndex(data.index).tz_localize(None).normalize()
    data.index = dates
    data = data[~data.index.duplicated(keep="last")].sort_index().loc[:session.isoformat()]
    data = data.replace([np.inf, -np.inf], np.nan).dropna(subset=["Close"])
    if data.empty:
        raise ValueError("無可用日線")
    fresh_count = len(data)
    required_volume_bars = VOLUME_WINDOW + VOLUME_BASELINE_WINDOW
    if fresh_count < min(published_count, PRICE_WINDOW) and published_count:
        data = _extend_confirmed_history(db_path, symbol, data, published_count, session)
    # The web detail endpoint reads at most PRICE_WINDOW rows from SQLite.
    # Calculate the published signals from that same window, even when the
    # provider returned a longer initial-history download.
    data = data.tail(PRICE_WINDOW)
    latest_day = data.index[-1].date()
    close, volume = data["Close"], data["Volume"]
    checked_volume_bars = min(len(volume), required_volume_bars)
    if (close <= 0).any() or volume.tail(checked_volume_bars).isna().any() or (volume.tail(checked_volume_bars) < 0).any():
        raise ValueError("價格或成交量不完整")
    has_macd = len(data) >= MINIMUM_PRICE_BARS
    has_volume_indicators = len(data) >= MINIMUM_VOLUME_BARS
    macd = signal = None
    events = {kind: "" for kind in ("golden", "death", "positive", "negative")}
    if has_macd:
        macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
        signal = macd.ewm(span=9, adjust=False).mean()
        previous_macd, previous_signal = macd.shift(), signal.shift()
        histogram = macd - signal
        previous_histogram = histogram.shift()
        cross_window = min(len(macd), MACD_CROSS_WINDOW)
        cross_offset = len(macd) - cross_window
        qualifying_crosses = qualifying_macd_crosses(macd.tail(cross_window), signal.tail(cross_window))
        crosses = {
            "golden": pd.Series(False, index=macd.index),
            "death": pd.Series(False, index=macd.index),
            "positive": (previous_histogram <= 0) & (histogram > 0),
            "negative": (previous_histogram >= 0) & (histogram < 0),
        }
        for kind, indexes in qualifying_crosses.items():
            if indexes:
                crosses[kind].iloc[[cross_offset + index for index in indexes]] = True
        for kind, condition in crosses.items():
            # Limit events by actual XNYS sessions, not the last N rows:
            # a data gap must never make an old event look recent.
            recent_days = set(_recent_xnys_dates(latest_day, EVENT_WINDOW))
            recent = condition.loc[[index.date().isoformat() in recent_days for index in condition.index]]
            days = recent.index[recent]
            events[kind] = days[-1].date().isoformat() if len(days) else ""
        _normalize_recent_signals(events)
    # Compare the highest-volume day in the latest five sessions with a trimmed
    # prior-60-session mean, excluding the two largest baseline volumes.
    baseline = volume.iloc[-required_volume_bars:-VOLUME_WINDOW] if has_volume_indicators else None
    baseline_volume = (float(baseline.nsmallest(VOLUME_BASELINE_WINDOW - 2).mean())
                       if baseline is not None and len(baseline) == VOLUME_BASELINE_WINDOW else 0.0)
    last_volume = float(volume.iloc[-1])
    recent_volumes = volume.iloc[-VOLUME_WINDOW:] if has_volume_indicators else volume.iloc[-1:]
    highest_volume_date = recent_volumes.idxmax()
    highest_volume = float(recent_volumes.loc[highest_volume_date])
    volume_pct = (highest_volume / baseline_volume - 1) * 100 if baseline_volume else 0.0
    spike_date = volume_spike_date(baseline, recent_volumes) if has_volume_indicators else ""
    spike_dates = [spike_date] if spike_date else []
    row = dict(symbol=symbol, date=latest_day.isoformat(), data_status="" if latest_day == session else "資料缺漏",
               close=float(close.iloc[-1]),
               change_pct=float((close.iloc[-1] / close.iloc[-2] - 1) * 100) if len(close) > 1 else 0.0,
               volume=last_volume, vol_pct=volume_pct, spike=bool(spike_dates), spike_dates=spike_dates,
               avg_dollar_volume=float((close * volume).tail(20).mean()),
               macd=float(macd.iloc[-1]) if has_macd else None,
               signal=float(signal.iloc[-1]) if has_macd else None,
               bar_count=min(len(close), PRICE_WINDOW), **events)
    row["indicator_status"] = ("" if has_volume_indicators else
                                (f"爆量指標需 {MINIMUM_VOLUME_BARS} 根日線" if has_macd else
                                 f"日線不足 {MINIMUM_PRICE_BARS} 根，暫不計算指標"))
    if len(data) > fresh_count:
        row["stored_history_bars"] = len(data) - fresh_count
    if any(not math.isfinite(value) for value in row.values() if isinstance(value, float)):
        raise ValueError("無法計算有限的行情指標")
    bars = []
    for index, values in data.tail(PRICE_WINDOW).iterrows():
        turnover = values["Volume"]
        if pd.isna(turnover) or turnover < 0:
            continue
        ohlc = [float(values[column]) if column in data and pd.notna(values[column]) else None
                for column in ("Open", "High", "Low")]
        bars.append((symbol, index.date().isoformat(), *ohlc, float(values["Close"]), float(turnover)))
    return row, bars


def recompute_latest_snapshot_signals(db_path):
    """Migrate the current published summary to the active signal definitions once."""
    with _db(db_path) as db:
        init_schema(db)
    with _db(db_path, readonly=True) as db:
        if db.execute("SELECT 1 FROM market_scan_migrations WHERE migration_key=?",
                      (SIGNAL_DEFINITION_MIGRATION,)).fetchone():
            return {"migrated": False, "reason": "already applied", "updated": 0}
        saved = db.execute("SELECT session_date,published_at,results FROM daily_market_scans "
                           "ORDER BY session_date DESC LIMIT 1").fetchone()
        if not saved:
            return {"migrated": False, "reason": "no published scan", "updated": 0}
        session = date.fromisoformat(saved["session_date"])
        results = json.loads(saved["results"])
        updated = 0
        for symbol, previous in list(results.items()):
            records = db.execute(
                "SELECT day,open,high,low,close,volume FROM market_bars "
                "WHERE symbol=? AND day<=? ORDER BY day DESC LIMIT ?",
                (symbol, session.isoformat(), PRICE_WINDOW),
            ).fetchall()
            if not records:
                continue
            frame = pd.DataFrame.from_records(
                [tuple(record) for record in reversed(records)],
                columns=["day", "Open", "High", "Low", "Close", "Volume"],
            ).set_index("day")
            frame.index = pd.to_datetime(frame.index)
            try:
                current, _ = _calculate(symbol, frame, session)
            except (TypeError, ValueError):
                continue
            for key, value in previous.items():
                current.setdefault(key, value)
            if current != previous:
                results[symbol] = current
                updated += 1

    with _db(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT session_date,published_at FROM daily_market_scans "
                             "ORDER BY session_date DESC LIMIT 1").fetchone()
        if (not current or current["session_date"] != saved["session_date"]
                or current["published_at"] != saved["published_at"]):
            return {"migrated": False, "reason": "scan changed during migration", "updated": 0}
        db.execute("UPDATE daily_market_scans SET published_at=?,results=? WHERE session_date=?",
                   (_now(), json.dumps(results, allow_nan=False), session.isoformat()))
        db.execute("INSERT INTO market_scan_migrations(migration_key,applied_at) VALUES(?,?)",
                   (SIGNAL_DEFINITION_MIGRATION, _now()))
    return {"migrated": True, "as_of": session.isoformat(), "updated": updated}


def recalculate_latest_scan_rows(db_path, symbols):
    """Refresh latest derived rows after older missing bars have been restored."""
    symbols = set(symbols or ())
    if not symbols:
        return 0
    with _db(db_path, readonly=True) as db:
        saved = db.execute("SELECT session_date,published_at,results FROM daily_market_scans "
                           "ORDER BY session_date DESC LIMIT 1").fetchone()
        if not saved:
            return 0
        session = date.fromisoformat(saved["session_date"])
        results = json.loads(saved["results"] or "{}")
        updated = 0
        for symbol in symbols.intersection(results):
            records = db.execute(
                "SELECT day,open,high,low,close,volume FROM market_bars "
                "WHERE symbol=? AND day<=? ORDER BY day DESC LIMIT ?",
                (symbol, session.isoformat(), PRICE_WINDOW),
            ).fetchall()
            if not records:
                continue
            frame = pd.DataFrame.from_records(
                [tuple(record) for record in reversed(records)],
                columns=["day", "Open", "High", "Low", "Close", "Volume"],
            ).set_index("day")
            frame.index = pd.to_datetime(frame.index)
            try:
                current, _ = _calculate(symbol, frame, session)
            except (TypeError, ValueError):
                continue
            previous = results[symbol]
            for key, value in previous.items():
                current.setdefault(key, value)
            if current != previous:
                results[symbol] = current
                updated += 1
    if not updated:
        return 0
    with _db(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT session_date,published_at FROM daily_market_scans "
                             "ORDER BY session_date DESC LIMIT 1").fetchone()
        if (not current or current["session_date"] != saved["session_date"]
                or current["published_at"] != saved["published_at"]):
            return 0
        db.execute("UPDATE daily_market_scans SET results=? WHERE session_date=?",
                   (json.dumps(results, allow_nan=False), session.isoformat()))
    return updated

def _download_results(symbols, session, download, *, db_path, published_rows, phase="preliminary"):
    rows, bars, missing, invalid = {}, [], {}, {}
    pending = list(symbols)
    cached_counts = {symbol: _cached_history_count(db_path, symbol, session) for symbol in pending}
    # A review refreshes only its target session. Historical pending symbols
    # can be repaired without rewriting already-correct neighboring bars.
    update_dates = {session.isoformat()}
    source_start = min(update_dates)
    for size in (40, 12, 1):
        # A provider-wide outage should not trigger hundreds of single-name requests.
        if not pending or (size == 1 and len(pending) > 32):
            break
        for start in range(0, len(pending), size):
            batch = pending[start:start + size]
            # Existing symbols fetch only the mutable session window. New symbols
            # get one full initial history; previously saved dates stay frozen.
            initial_history = any(cached_counts.get(symbol, 0) == 0 for symbol in batch)
            source_start_for_batch = (session - timedelta(days=390)).isoformat() if initial_history else source_start
            download_failed = False
            try:
                frame = download(batch, start=source_start_for_batch,
                                 end=(session + timedelta(days=1)).isoformat(), interval="1d", auto_adjust=True,
                                 group_by="ticker", threads=4, progress=False, timeout=25, multi_level_index=True)
            except Exception:
                frame = None
                download_failed = True
            for symbol in batch:
                try:
                    published_count = cached_counts.get(symbol, 0)
                    source = _symbol_frame(frame, symbol, len(batch))
                    missing_from_response = source is None or source.empty
                    cached = _cached_frame(db_path, symbol, session)
                    if source is not None and not source.empty:
                        source = source.copy()
                        source_index = pd.DatetimeIndex(source.index)
                        if source_index.tz is not None:
                            source_index = source_index.tz_localize(None)
                        source.index = source_index.normalize()
                        source = source[~source.index.duplicated(keep="last")].sort_index()
                    if cached is None or cached.empty:
                        symbol_data = source
                    elif missing_from_response:
                        symbol_data = cached
                    else:
                        incoming = source.loc[source.index.map(lambda value: value.date().isoformat()).isin(update_dates)]
                        replaced_dates = incoming.index
                        symbol_data = pd.concat([cached.loc[~cached.index.isin(replaced_dates)], incoming])
                        symbol_data = symbol_data[~symbol_data.index.duplicated(keep="last")].sort_index().tail(PRICE_WINDOW)
                    row, history = _calculate(symbol, symbol_data, session,
                                              db_path=db_path, published_count=published_count)
                except ValueError as exc:
                    reason = str(exc) if str(exc).startswith(("無", "缺少", "日線", "價格")) else "無法讀取日線資料"
                    if reason != "無可用日線" or symbol not in missing:
                        missing[symbol] = reason
                else:
                    rows[symbol] = row
                    bars.extend(history)
                    if download_failed or missing_from_response:
                        missing[symbol] = (f"網路連線問題，暫用 {row['date']} 資料庫行情" if download_failed
                                           else f"Yahoo未提供該代號行情，暫用 {row['date']} 資料庫行情")
                    elif row.get("data_status"):
                        missing[symbol] = f"缺少當日收盤，顯示 {row['date']} 最近資料"
                    else:
                        missing.pop(symbol, None)
        pending = list(missing)
    # A missing-ticker response is different from a temporary provider outage.
    # Verify only the small residual set after the batched requests have failed.
    if len(pending) <= 32:
        for symbol in pending:
            reason = _is_explicitly_invalid_ticker(symbol)
            if reason:
                invalid[symbol] = reason
                missing.pop(symbol, None)
                rows.pop(symbol, None)
    return rows, bars, missing, invalid

def run_scan(db_path, session_date, *, phase="preliminary", load_universe=None, download=None,
             persist_universe=True):
    """Publish one session; the first confirmation re-fetches the entire initial roster."""
    if type(session_date) is not date:
        raise TypeError("session_date must be a date")
    if phase not in ("preliminary", "confirmation"):
        raise ValueError("未知的掃描階段。")
    remove_permanently_excluded_symbols(db_path)
    # This lock database has no portfolio data. SQLite releases its lock after a process crash.
    lock_path = str(Path(db_path).resolve()) + ".scan-lock"
    with closing(sqlite3.connect(lock_path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            raise ScanUnavailable("已有掃描正在執行。") from exc
        return _run_locked(db_path, session_date, phase, load_universe, download or yf.download,
                           persist_universe=persist_universe)


def _confirmation_session_dates(session):
    """The confirmation may replace data only in the latest five XNYS sessions."""
    import exchange_calendars as xcals

    calendar = xcals.get_calendar("XNYS")
    sessions = calendar.sessions_in_range(
        pd.Timestamp(session - timedelta(days=14)), pd.Timestamp(session))
    return {stamp.date().isoformat() for stamp in sessions[-5:]}


def _count_changed_bars(db, bars):
    changed = 0
    for symbol, day, open_, high, low, close, volume in bars:
        old = db.execute("SELECT open,high,low,close,volume FROM market_bars WHERE symbol=? AND day=?",
                         (symbol, day)).fetchone()
        if old is not None and tuple(old) != (open_, high, low, close, volume):
            changed += 1
    return changed


def _run_locked(db_path, session, phase, loader, download, *, persist_universe=True):
    day = session.isoformat()
    with _db(db_path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        init_schema(db)
        db.execute("""UPDATE market_scan_attempts SET status='interrupted', finished_at=?,
                      error='上次掃描未完成。' WHERE status='running'""", (_now(),))
        saved = db.execute("SELECT * FROM daily_market_scans WHERE session_date=?", (day,)).fetchone()
        confirmation = _confirmation(db, day)
        groups = json.loads(saved["members"]) if saved else None
        rows = json.loads(saved["results"]) if saved else {}
        missing = json.loads(saved["missing"]) if saved else {}
        previous_missing = dict(missing)
        pending = json.loads(confirmation["pending"]) if confirmation and confirmation["pending"] is not None else None
        if saved and ((phase == "preliminary" and (confirmation or not missing)) or pending == []):
            return dict(status="skipped", phase=phase, as_of=day, count=len(rows), target_count=len(rows) + len(missing),
                        missing_count=len(missing))
        attempt_started = _now()
        attempt = db.execute("INSERT INTO market_scan_attempts(session_date,started_at,status) VALUES(?,?,'running')",
                             (day, attempt_started)).lastrowid
        if phase == "confirmation" and confirmation is None:
            db.execute("INSERT INTO market_scan_confirmations(session_date,first_attempt_id) VALUES(?,?)", (day, attempt))
    try:
        if groups is None:
            groups = _load_groups(loader)
            if persist_universe:
                save_sheet_lists(db_path, groups, read_at=attempt_started)
        targets = list(dict.fromkeys(s for symbols in groups.values() for s in symbols))
        # Include browser-specific holdings in the shared scan pass so their
        # prices, signals, and history are available from SQLite intraday.
        with _db(db_path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_holdings'").fetchone():
                personal_symbols = [row[0] for row in db.execute(
                    "SELECT DISTINCT symbol FROM user_holdings ORDER BY symbol").fetchall()]
            else:
                personal_symbols = []
        targets = list(dict.fromkeys([*targets, *personal_symbols]))
        with _db(db_path) as db:
            invalid_symbols = {row[0] for row in db.execute("SELECT symbol FROM market_invalid_symbols")}
        invalid_symbols |= PERMANENTLY_EXCLUDED_SYMBOLS
        targets = [symbol for symbol in targets if symbol not in invalid_symbols]
        groups = {key: [symbol for symbol in symbols if symbol not in invalid_symbols]
                  for key, symbols in groups.items()}
        with _db(db_path, readonly=True) as db:
            existing_symbols = {row[0] for row in db.execute("SELECT DISTINCT symbol FROM market_bars")}
        with _db(db_path) as db:
            db.execute("UPDATE market_scan_attempts SET target_count=?, result_count=? WHERE id=?",
                       (len(targets), len(rows), attempt))
        if phase == "confirmation":
            requested = targets if pending is None else pending
        else:
            requested = [s for s in targets if s not in rows]
        fresh, bars, missing, invalid = _download_results(requested, session, download, db_path=db_path,
                                                          published_rows=rows if phase == "confirmation" else {},
                                                          phase=phase)
        if phase == "confirmation" and pending is not None:
            # Preserve non-retryable status for symbols outside this retry
            # batch; do not clear their notices without checking them.
            missing.update({symbol: reason for symbol, reason in previous_missing.items()
                            if symbol not in requested})
        _purge_invalid_symbols(db_path, invalid)
        for symbol in invalid:
            rows.pop(symbol, None)
            missing.pop(symbol, None)
        targets = [symbol for symbol in targets if symbol not in invalid]
        groups = {key: [symbol for symbol in symbols if symbol not in invalid]
                  for key, symbols in groups.items()}
        update_days = {session.isoformat()}
        # New symbols need one full initial history. Existing symbols are
        # immutable outside the exact session being scanned.
        bars = [bar for bar in bars if bar[0] not in existing_symbols or bar[1] in update_days]
        if phase == "confirmation" and not fresh and saved:
            # Keep the already-published preliminary snapshot visible and retry
            # the confirmation later. A provider miss for one or every symbol
            # must not turn good preliminary quotes into a failed publication.
            retry_symbols = [symbol for symbol, reason in missing.items() if _retryable_reason(reason)]
            finished = _now()
            message = "複核未取得新行情；保留初掃資料，稍後重試。"
            with _db(db_path) as db:
                db.execute("UPDATE market_scan_confirmations SET pending=? WHERE session_date=?",
                           (json.dumps(retry_symbols), day))
                db.execute("""UPDATE market_scan_attempts SET status='partial',finished_at=?,result_count=?,error=?,missing=?
                            WHERE id=?""", (finished, len(rows), message, json.dumps(missing), attempt))
            return dict(status="partial", phase=phase, as_of=day, count=len(rows), target_count=len(targets),
                        missing_count=len(missing), confirmation_pending_count=len(retry_symbols))
        rows.update(fresh)
        finished = _now()
        unavailable = dict(missing)
        with _db(db_path) as db:
            corrected_bars = _count_changed_bars(db, bars) if phase == "confirmation" else 0
            db.executemany("""INSERT INTO market_bars(symbol,day,open,high,low,close,volume)
                            VALUES(?,?,?,?,?,?,?)
                            ON CONFLICT(symbol,day) DO UPDATE SET open=excluded.open,high=excluded.high,
                            low=excluded.low,close=excluded.close,volume=excluded.volume
                            WHERE market_bars.open IS NOT excluded.open OR market_bars.high IS NOT excluded.high
                               OR market_bars.low IS NOT excluded.low OR market_bars.close != excluded.close
                               OR market_bars.volume != excluded.volume""", bars)
            db.execute("""INSERT INTO daily_market_scans(session_date,published_at,members,results,missing)
                        VALUES(?,?,?,?,?) ON CONFLICT(session_date) DO UPDATE SET
                        published_at=excluded.published_at,results=excluded.results,missing=excluded.missing""",
                       (day, finished, json.dumps(groups), json.dumps(rows, allow_nan=False), json.dumps(unavailable)))
            retry_symbols = [symbol for symbol, reason in missing.items() if _retryable_reason(reason)]
            if phase == "confirmation":
                db.execute("UPDATE market_scan_confirmations SET pending=? WHERE session_date=?",
                           (json.dumps(retry_symbols), day))
            db.execute("""UPDATE market_scan_attempts SET status='complete',finished_at=?,result_count=?,missing=?
                        WHERE id=?""", (finished, len(rows), json.dumps(missing), attempt))
            db.execute("UPDATE market_scan_attempts SET corrected_bars=? WHERE id=?",
                       (corrected_bars, attempt))
        if phase == "confirmation" and latest_completed_session(db_path) == session:
            confirm_sheet_lists(db_path, finished)
        return dict(status="complete", phase=phase, as_of=day, count=len(rows), target_count=len(targets),
                    missing_count=len(unavailable), confirmation_pending_count=len(retry_symbols) if phase == "confirmation" else None,
                    corrected_bars=corrected_bars if phase == "confirmation" else 0)
    except Exception as exc:
        message = str(exc) if isinstance(exc, ScanUnavailable) else "掃描未完成，請查看排程紀錄。"
        with _db(db_path) as db:
            db.execute("""UPDATE market_scan_attempts SET status='failed',finished_at=?,result_count=?,error=?,missing=?
                        WHERE id=?""", (_now(), len(rows), message, json.dumps(missing), attempt))
        if isinstance(exc, ScanUnavailable):
            raise
        raise ScanUnavailable(message) from exc

def _repair_persisted_indicator_rows(db_path, as_of=None):
    """Recalculate persisted rows whose history warning conflicts with cached bars."""
    if not Path(db_path).is_file():
        return
    with _db(db_path) as db:
        init_schema(db)
        saved = (db.execute("SELECT session_date,results FROM daily_market_scans WHERE session_date=?", (as_of,)).fetchone()
                 if as_of else db.execute("SELECT session_date,results FROM daily_market_scans "
                                          "ORDER BY session_date DESC LIMIT 1").fetchone())
    if not saved:
        return
    session = date.fromisoformat(saved["session_date"])
    old_results = json.loads(saved["results"])
    stale_symbols = [symbol for symbol, row in old_results.items()
                     if str(row.get("indicator_status", "")).startswith((
                         f"日線不足 {MINIMUM_PRICE_BARS} 根", f"爆量指標需 {MINIMUM_VOLUME_BARS} 根"))]
    if not stale_symbols:
        return
    refreshed = {}
    with _db(db_path, readonly=True) as db:
        for start in range(0, len(stale_symbols), 400):
            batch = stale_symbols[start:start + 400]
            placeholders = ",".join("?" for _ in batch)
            records = db.execute(f"SELECT symbol,day,open,high,low,close,volume FROM market_bars "
                                 f"WHERE day<=? AND symbol IN ({placeholders}) ORDER BY symbol,day DESC",
                                 [session.isoformat(), *batch]).fetchall()
            grouped = {}
            for record in records:
                bucket = grouped.setdefault(record["symbol"], [])
                if len(bucket) < PRICE_WINDOW:
                    bucket.append(record)
            for symbol, bars in grouped.items():
                valid_count = sum(row["close"] is not None and row["volume"] is not None for row in bars)
                current_status = str(old_results.get(symbol, {}).get("indicator_status", ""))
                required_count = (MINIMUM_VOLUME_BARS if current_status.startswith("爆量指標需")
                                  else MINIMUM_PRICE_BARS)
                if valid_count < required_count:
                    continue
                frame = pd.DataFrame.from_records(
                    [tuple(row) for row in reversed(bars)],
                    columns=["symbol", "day", "Open", "High", "Low", "Close", "Volume"])
                frame = frame.drop(columns="symbol").set_index("day")
                frame.index = pd.to_datetime(frame.index)
                try:
                    result, _ = _calculate(symbol, frame, session)
                except (ValueError, TypeError):
                    continue
                refreshed[symbol] = result
    if not refreshed:
        return
    with _db(db_path) as db:
        current = db.execute("SELECT results FROM daily_market_scans WHERE session_date=?",
                             (session.isoformat(),)).fetchone()
        if not current:
            return
        results = json.loads(current["results"])
        changed = False
        for symbol, row in refreshed.items():
            existing = results.get(symbol, {})
            if str(existing.get("indicator_status", "")).startswith((
                    f"日線不足 {MINIMUM_PRICE_BARS} 根", f"爆量指標需 {MINIMUM_VOLUME_BARS} 根")):
                results[symbol] = row
                changed = True
        if changed:
            db.execute("UPDATE daily_market_scans SET results=? WHERE session_date=?",
                       (json.dumps(results, allow_nan=False), session.isoformat()))


def read_scan(db_path, group="all", as_of=None):
    """Return one coherent persisted publication; no source or quote calls on the request path."""
    if group != "all" and group not in GROUP_LABELS:
        raise ValueError("未知的股票分類。")
    if as_of:
        try:
            as_of = date.fromisoformat(as_of).isoformat()
        except ValueError:
            raise ValueError("資料日期須為 YYYY-MM-DD。") from None
    # Published snapshots are immutable when read; repair/rebuild is an explicit operation.
    with _db(db_path, readonly=True) as db:
        db.execute("BEGIN")
        if as_of:
            saved = db.execute("SELECT * FROM daily_market_scans WHERE session_date=?", (as_of,)).fetchone()
        else:
            saved = db.execute("SELECT * FROM daily_market_scans ORDER BY session_date DESC LIMIT 1").fetchone()
        attempt = db.execute("SELECT * FROM market_scan_attempts ORDER BY id DESC LIMIT 1").fetchone()
        confirmation = _confirmation(db, saved["session_date"]) if saved else None
        attempt_confirmation = _confirmation(db, attempt["session_date"]) if attempt else None
        persisted_lists = {}
        invalid_symbols = set()
        confirmation_attempts = 0
        if confirmation is not None:
            confirmation_attempts = db.execute(
                "SELECT COUNT(*) FROM market_scan_attempts WHERE session_date=? AND id>=?",
                (saved["session_date"], confirmation["first_attempt_id"])).fetchone()[0]
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_universe_lists'").fetchone():
            for key in ("sheet", "etf"):
                persisted_lists[key] = [row[0] for row in db.execute(
                    "SELECT symbol FROM market_universe_lists WHERE list_key=? ORDER BY position", (key,)
                )]
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_invalid_symbols'").fetchone():
            invalid_symbols = {row[0] for row in db.execute("SELECT symbol FROM market_invalid_symbols")}
    latest_attempt = None
    if attempt:
        confirmation_attempt = attempt_confirmation and attempt["id"] >= attempt_confirmation["first_attempt_id"]
        latest_attempt = dict(as_of=attempt["session_date"], status=attempt["status"],
                              phase="confirmation" if confirmation_attempt else "preliminary",
                              started_at=attempt["started_at"], finished_at=attempt["finished_at"],
                              target_count=attempt["target_count"], count=attempt["result_count"],
                              corrected_bars=attempt["corrected_bars"],
                              error=attempt["error"], missing=json.loads(attempt["missing"]))
    if not saved:
        return dict(status="pending", error="此交易日尚無已發布的掃描結果。", rows=[], latest_attempt=latest_attempt)
    groups, results, missing_reasons = (json.loads(saved[k]) for k in ("members", "results", "missing"))
    # The energy roster is maintained in code. Older published snapshots may
    # still contain the retired energy-sector list, so present the current
    # AI-power roster even before the next scheduled market scan refreshes it.
    from market_universe import AI_POWER_SYMBOLS
    groups["energy"] = AI_POWER_SYMBOLS.copy()
    groups = {key: [symbol for symbol in symbols if symbol not in invalid_symbols]
              for key, symbols in groups.items()}
    # Normalize persisted rows so opposite directions cannot be selected together.
    for row in results.values():
        _normalize_recent_signals(row)
    # These two rosters are editable in Google Sheets and are stored separately
    # so a newly imported list is visible before the next full market scan.
    for key, roster in persisted_lists.items():
        if roster:
            groups[key] = [symbol for symbol in roster if symbol not in invalid_symbols]
    membership, summaries = {}, {}
    for key, symbols in groups.items():
        for rank, symbol in enumerate(symbols, start=1):
            membership.setdefault(symbol, {})[key] = rank
        count = sum(symbol in results and symbol not in missing_reasons for symbol in symbols)
        summaries[key] = dict(label=GROUP_LABELS[key], count=count, target_count=len(symbols), missing_count=len(symbols)-count)
    for key, label in GROUP_LABELS.items():
        summaries.setdefault(key, dict(label=label, count=0, target_count=0, missing_count=0))
    symbols = list(membership) if group == "all" else groups.get(group, [])
    checked = confirmation is not None and confirmation["pending"] is not None
    pending = set(json.loads(confirmation["pending"])) if checked else set()
    confirmation_exhausted = bool(checked and pending and confirmation_attempts >= 1 + MAX_CONFIRMATION_RETRIES)
    rows, missing = [], []
    for symbol in symbols:
        ranks = membership[symbol]
        if symbol in results:
            row = dict(results[symbol], groups=list(ranks), group_ranks=ranks)
            if symbol in missing_reasons:
                row["data_status"] = "資料缺漏"
                row["missing_reason"] = missing_reasons[symbol]
            rows.append(row)
            if symbol in missing_reasons:
                reason = "覆核失敗" if symbol in pending and confirmation_exhausted else "資料缺漏"
                kind = "data"
            elif symbol in pending:
                reason = "覆核失敗" if confirmation_exhausted else "資料缺漏"
                kind = "review"
            else:
                continue
        else:
            reason = "覆核失敗" if symbol in pending and confirmation_exhausted else "資料缺漏"
            kind = "data" if symbol not in pending else "review"
        missing.append(dict(symbol=symbol, reason=reason, kind=kind,
                            groups=list(ranks), group_ranks=ranks))
    if group == "all":
        rows.sort(key=lambda row: (-row["avg_dollar_volume"], row["symbol"]))
    awaiting = [s for s in symbols if s in pending]
    return dict(status="complete", group=group, group_label=GROUP_LABELS.get(group, "全部"), groups=summaries,
                as_of=saved["session_date"], published_at=saved["published_at"], latest_attempt=latest_attempt,
                phase="confirmation" if checked else "preliminary", confirmation_pending=awaiting,
                confirmation_pending_count=len(awaiting),
                confirmation_exhausted=confirmation_exhausted,
                target_count=len(symbols), count=len(rows), missing_count=sum(item["kind"] == "data" for item in missing),
                missing=missing, rows=rows,
                volume_threshold=1.5, volume_window=VOLUME_WINDOW,
                volume_baseline_window=VOLUME_BASELINE_WINDOW,
                price_window=PRICE_WINDOW, event_window=EVENT_WINDOW)
