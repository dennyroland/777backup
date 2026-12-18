"""Compress the scanner database for GitHub's per-file size limit."""

import gzip
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATABASE = ROOT / "data" / "market_snapshot.sqlite"
ARCHIVE = ROOT / "data" / "market_snapshot.sqlite.gz"
TEMPORARY = ARCHIVE.with_suffix(ARCHIVE.suffix + ".tmp")
GITHUB_FILE_LIMIT = 100_000_000
SAFE_FILE_LIMIT = 90_000_000


def compress_snapshot():
    if not DATABASE.is_file():
        raise FileNotFoundError(f"Market snapshot not found: {DATABASE}")
    source_size = DATABASE.stat().st_size
    TEMPORARY.unlink(missing_ok=True)
    try:
        with DATABASE.open("rb") as source, TEMPORARY.open("wb") as raw_target:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_target, compresslevel=9, mtime=0) as target:
                while block := source.read(1024 * 1024):
                    target.write(block)
        compressed_size = TEMPORARY.stat().st_size
        if compressed_size >= SAFE_FILE_LIMIT:
            raise RuntimeError(
                f"Compressed SQLite snapshot is {compressed_size:,} bytes; "
                f"it is too close to GitHub's {GITHUB_FILE_LIMIT:,}-byte file limit."
            )
        os.replace(TEMPORARY, ARCHIVE)
    finally:
        TEMPORARY.unlink(missing_ok=True)
    DATABASE.unlink()
    print(
        f"Compressed market snapshot: {ARCHIVE.stat().st_size:,} bytes "
        f"(source was {source_size:,} bytes).",
        flush=True,
    )


if __name__ == "__main__":
    compress_snapshot()
