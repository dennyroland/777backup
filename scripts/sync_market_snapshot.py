"""Sync published market tables without touching Pi user or holdings tables."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import market_scan_store

MARKET_TABLES = (
    "daily_market_scans",
    "market_scan_attempts",
    "market_scan_confirmations",
    "market_bars",
    "market_universe_lists",
)


def summary(db, schema):
    row = db.execute(
        f"SELECT session_date,published_at,members,results FROM {schema}.daily_market_scans "
        "ORDER BY session_date DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    members = json.loads(row["members"])
    results = json.loads(row["results"])
    targets = len({symbol for symbols in members.values() for symbol in symbols})
    return {"session": row["session_date"], "published_at": row["published_at"],
            "targets": targets, "results": len(results)}


def should_import(source, destination):
    if destination is None or source["session"] > destination["session"]:
        return True, "source is newer"
    if source["session"] < destination["session"]:
        return False, "destination has a newer session"
    if source["targets"] < destination["targets"] or source["results"] < destination["results"]:
        return False, "same session but source has less coverage"
    if source["published_at"] <= destination["published_at"]:
        return False, "destination is already current"
    return True, "same session has a newer, broader publication"


def sync(source_path, destination_path, *, include_bars=True, force=False):
    source_path = Path(source_path).resolve()
    destination_path = Path(destination_path).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(destination_path, timeout=60, uri=True) as db:
        db.row_factory = sqlite3.Row
        market_scan_store.init_schema(db)
        # The release snapshot can live in a read-only deployment directory.
        # Attach it explicitly read-only so SQLite never tries to create a
        # rollback journal beside the published artifact during the import.
        db.execute("ATTACH DATABASE ? AS incoming", (source_path.as_uri() + "?mode=ro&immutable=1",))
        source = summary(db, "incoming")
        destination = summary(db, "main")
        if source is None:
            return {"imported": False, "reason": "snapshot has no published scans"}
        import_now, reason = (True, "operator-approved validated full refresh") if force else should_import(source, destination)
        if not import_now:
            return {"imported": False, "reason": reason, "source": source, "destination": destination}

        db.execute("BEGIN IMMEDIATE")
        tables = MARKET_TABLES if include_bars else tuple(table for table in MARKET_TABLES if table != "market_bars")
        for table in tables:
            db.execute(f"DELETE FROM main.{table}")
            main_columns = {row[1] for row in db.execute(f"PRAGMA main.table_info({table})")}
            incoming_columns = {row[1] for row in db.execute(f"PRAGMA incoming.table_info({table})")}
            columns = [row[1] for row in db.execute(f"PRAGMA main.table_info({table})")
                       if row[1] in incoming_columns and row[1] in main_columns]
            names = ",".join(f'"{column}"' for column in columns)
            db.execute(f"INSERT INTO main.{table} ({names}) SELECT {names} FROM incoming.{table}")
        db.commit()
        return {"imported": True, "reason": reason, "source": source, "previous": destination}


def sync_market_bars(source_path, destination_path):
    """Merge price history without blocking application startup on the full bar table."""
    source_path = Path(source_path).resolve()
    destination_path = Path(destination_path).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    with sqlite3.connect(destination_path, timeout=60, uri=True) as db:
        market_scan_store.init_schema(db)
        db.execute("ATTACH DATABASE ? AS incoming", (source_path.as_uri() + "?mode=ro&immutable=1",))
        source_count = db.execute("SELECT COUNT(*) FROM incoming.market_bars").fetchone()[0]
        destination_count = db.execute("SELECT COUNT(*) FROM main.market_bars").fetchone()[0]
        db.execute("BEGIN IMMEDIATE")
        before = db.total_changes
        main_columns = {row[1] for row in db.execute("PRAGMA main.table_info(market_bars)")}
        incoming_columns = {row[1] for row in db.execute("PRAGMA incoming.table_info(market_bars)")}
        columns = [row[1] for row in db.execute("PRAGMA main.table_info(market_bars)")
                   if row[1] in incoming_columns and row[1] in main_columns]
        names = ",".join(f'"{column}"' for column in columns)
        updates = [column for column in columns if column not in ("symbol", "day")]
        assignments = ",".join(f'"{column}"=excluded."{column}"' for column in updates)
        changed = " OR ".join(f'main.market_bars."{column}" IS NOT excluded."{column}"'
                              for column in updates)
        db.execute(f"INSERT INTO main.market_bars ({names}) SELECT {names} FROM incoming.market_bars "
                   f"WHERE 1 ON CONFLICT(symbol,day) DO UPDATE SET {assignments} WHERE {changed}")
        changed = db.total_changes - before
        db.commit()
        return {"imported": True, "source_count": source_count,
                "destination_count": db.execute("SELECT COUNT(*) FROM main.market_bars").fetchone()[0],
                "changed": changed}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--destination", required=True)
    arguments = parser.parse_args()
    print(json.dumps(sync(arguments.source, arguments.destination), ensure_ascii=False))
