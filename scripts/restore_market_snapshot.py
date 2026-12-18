"""Restore the scheduled scanner's compressed SQLite snapshot."""

import gzip
import os
import sqlite3
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATABASE = ROOT / "data" / "market_snapshot.sqlite"
ARCHIVE = ROOT / "data" / "market_snapshot.sqlite.gz"


def restore_snapshot():
    if DATABASE.exists():
        print(f"Using existing SQLite snapshot ({DATABASE.stat().st_size:,} bytes).", flush=True)
        return
    if not ARCHIVE.is_file():
        raise FileNotFoundError(f"Market snapshot not found: {ARCHIVE}")

    temporary = DATABASE.with_suffix(DATABASE.suffix + ".tmp")
    temporary.unlink(missing_ok=True)
    try:
        with gzip.open(ARCHIVE, "rb") as source, temporary.open("wb") as target:
            while block := source.read(1024 * 1024):
                target.write(block)
        connection = sqlite3.connect(temporary)
        try:
            integrity = connection.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            connection.close()
        if integrity != "ok":
            raise RuntimeError(f"Restored SQLite snapshot is invalid: {integrity}")
        os.replace(temporary, DATABASE)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Restored SQLite snapshot ({DATABASE.stat().st_size:,} bytes).", flush=True)


if __name__ == "__main__":
    restore_snapshot()
