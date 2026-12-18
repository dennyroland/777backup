# 777backup

`777backup` is an independent backup copy of the `denny777` application. Its Cloudflare Worker is `dennyusbk` and uses a separate D1 database named `dennyusbk`.

- Public site: <https://dennyusbk.dennyenfang.workers.dev/>
- Health check: <https://dennyusbk.dennyenfang.workers.dev/health>
- Source project: <https://github.com/dennyroland/777backup>

The deployment is configured through `wrangler.jsonc`. GitHub commits to `main` are intended to deploy this repository to the separate `dennyusbk` Worker. This repository does not deploy to the Raspberry Pi or modify `dennyroland/denny777`.

Market-group scans run from a GitHub Actions hosted runner and do not depend on the Raspberry Pi. The scheduled workflow checks hourly, uses the XNYS trading calendar, starts the preliminary scan 60 minutes after close, starts confirmation 120 minutes after close, retries incomplete confirmations hourly up to five times, and processes missed trading sessions as backfill. Checks that are not due (including weekends and holidays) do not fetch market data. Each run updates the repository's market-only SQLite snapshot and exports `static/data/market-scan-latest.json`; a commit to `main` deploys the refreshed asset through the connected Cloudflare Worker build.

The workflow stores its market-only SQLite checkpoint as a deterministic gzip archive so it stays below GitHub's 100 MB per-file limit. Each run restores the database before scanning and compresses it again before committing. The Worker reads the published JSON asset; it does not consume the SQLite archive. The workflow detects missing exchange-session bars between the latest saved scans and queues them for backfill. A manual workflow dispatch can enable `repair_recent_history` to fill missing bars between the latest two saved scans; it inserts only missing dates, preserves existing historical rows, recalculates the latest published signals, and exports a refreshed Worker snapshot.

The Worker serves market-group results from that published snapshot. Yahoo Finance is used by the scanner and by the Worker’s individual-stock detail and alert endpoints. The D1 database stores holdings, alerts, and cached groups independently from the published market snapshot.

## Signal definitions

The published scan uses the same `market_scan_store.py` signal logic as `denny777`:

- MACD is EMA(12) minus EMA(26); the signal line is EMA(9) of MACD; histogram is MACD minus signal.
- Negative-to-positive and positive-to-negative are histogram crossings of zero (red-to-green and green-to-red), not crossings of the black MACD line.
- A qualified golden cross occurs below zero after a new MACD low in that below-zero phase, when MACD crosses above the signal line. A qualified death cross is the reverse above zero after a new phase high. A later more-extreme low/high invalidates the earlier candidate. The qualification range is 120 trading sessions.
- The scan table shows only the latest MACD event within 3 trading sessions. If opposite events of the same pair occur in that window, only the newer one is shown.
- A volume spike is the highest-volume day in the latest 5 sessions, provided its volume exceeds 1.5 times the average of the preceding 60 sessions after excluding the two largest volumes from that baseline. Volume-plus-MACD combinations require the event dates to match.

The Worker’s Yahoo-backed detail and alert endpoints use these same rules and calculate indicators from the latest 200 trading bars.

`requirements-flask.txt` preserves the original Flask app's Python dependencies for local use. Cloudflare's Python Worker deploy uses `pyproject.toml` and `workers-py` instead.
