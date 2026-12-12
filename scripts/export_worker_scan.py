"""Export the latest market-only publication for Cloudflare Worker assets."""

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import market_scan_store


def export(db_path: Path, output: Path) -> dict:
    publication = market_scan_store.read_scan(db_path, group="all")
    if publication.get("status") != "complete" or not publication.get("rows"):
        raise RuntimeError("資料庫沒有可發布的完整掃描結果")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(
        json.dumps(publication, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(output)
    return {
        "as_of": publication["as_of"],
        "rows": len(publication["rows"]),
        "targets": publication["target_count"],
        "missing": publication["missing_count"],
        "bytes": output.stat().st_size,
        "output": str(output.relative_to(ROOT)),
    }


if __name__ == "__main__":
    db_path = Path(os.environ.get("DENNY888_DB_PATH") or ROOT / "portfolio.db")
    output = ROOT / "static" / "data" / "market-scan-latest.json"
    print(json.dumps(export(db_path, output), ensure_ascii=False), flush=True)
