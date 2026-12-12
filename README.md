# 777backup

`777backup` is an independent backup copy of the `denny777` application. Its Cloudflare Worker is `dennyusbk` and uses a separate D1 database named `dennyusbk`.

- Public site: <https://dennyusbk.dennyenfang.workers.dev/>
- Health check: <https://dennyusbk.dennyenfang.workers.dev/health>
- Source project: <https://github.com/dennyroland/777backup>

The deployment is configured through `wrangler.jsonc`. GitHub commits to `main` are intended to deploy this repository to the separate `dennyusbk` Worker. This repository does not deploy to the Raspberry Pi or modify `dennyroland/denny777`.

The Worker currently fetches market data from Yahoo Finance for its market scan and stock detail endpoints. The D1 database stores holdings, alerts, cached groups, and scan results independently from other deployments.

`requirements-flask.txt` preserves the original Flask app's Python dependencies for local use. Cloudflare's Python Worker deploy uses `pyproject.toml` and `workers-py` instead.
