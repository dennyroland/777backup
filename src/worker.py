from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone, timedelta
from urllib.parse import quote, unquote

from workers import WorkerEntrypoint, Request, Response, fetch


GROUPS = {
    "sp500": ("S&P 500", None, 500),
    "midcap400": ("MidCap 400", None, 400),
    "dow": ("道瓊工業", None, 30),
    "nasdaq": ("NASDAQ", None, 5000),
    "russell2000": ("羅素2000", None, 2000),
    "sheet": ("觀察清單", None, 0),
    "etf": ("ETF清單", None, 0),
    "my": ("我的持股", None, 0),
    "healthcare": ("Healthcare", "Healthcare", 50),
    "financial": ("Financials", "Financial Services", 10),
    "telecom": ("Telecom operators", "Telecom Services", 10),
    "consumer": ("Consumer products", "Consumer Defensive", 50),
    "energy": ("AI電力", None, 15),
}
FIXED_GROUPS = {
    "energy": ["CEG", "VST", "TLN", "NRG", "NEE", "AEP", "SO", "FE", "DUK", "GEV", "BE", "ETN", "PWR", "XLU", "GRID"],
}
UI_GROUPS = ("sp500", "midcap400", "dow", "healthcare", "financial", "telecom", "consumer", "energy", "russell2000", "sheet", "etf", "my", "nasdaq", "all")
UI_LABELS = dict(zip(UI_GROUPS, ("S&P 500", "MidCap 400", "道瓊工業", "醫療保健", "金融", "電信", "消費品", "AI電力", "羅素2000", "觀察清單", "ETF清單", "我的持股", "NASDAQ", "全部 (合併去重)")))
LABELS = {
    "macd_positive": "MACD 柱狀體負轉正",
    "macd_negative": "MACD 柱狀體正轉負",
    "golden_cross": "MACD 黃金交叉",
    "death_cross": "MACD 死亡交叉",
}
SCHEMA_READY = False
DEFAULT_SHEET_ID = "1miH6Rv7AS0xI8bxM-9X-kHTErM3SuPmx-55xh4-nj28"
DEFAULT_SHEET_GID = "0"


def plain(value):
    return value.to_py() if hasattr(value, "to_py") else value


def valid_symbol(value):
    symbol = str(value or "").strip().upper()
    if not symbol or len(symbol) > 20 or not re.fullmatch(r"[A-Z0-9.^=-]+", symbol):
        raise ValueError("請輸入有效的美股代號，例如 AAPL 或 BRK-B。")
    return symbol


def ema(values, period):
    factor = 2 / (period + 1)
    result = []
    current = values[0]
    for value in values:
        current = value * factor + current * (1 - factor)
        result.append(current)
    return result


def qualifying_macd_crosses(points, window=120):
    """Use Denny777's latest-extreme rule for signal-line crosses in each MACD zero-axis phase."""
    start = max(0, len(points) - window)
    recent = points[start:]
    result = {"golden": set(), "death": set()}
    if len(recent) < 2:
        return result

    side = -1 if recent[0]["macd"] <= 0 else 1
    extreme_index = 0
    extreme_value = recent[0]["macd"]
    candidate = None

    def finish():
        if candidate is not None:
            result["golden" if side < 0 else "death"].add(start + candidate)

    for index in range(1, len(recent)):
        current = recent[index]
        current_side = -1 if current["macd"] <= 0 else 1
        if current_side != side:
            finish()
            side = current_side
            extreme_index = index
            extreme_value = current["macd"]
            candidate = None
            continue

        makes_new_extreme = current["macd"] < extreme_value if side < 0 else current["macd"] > extreme_value
        if makes_new_extreme:
            extreme_index = index
            extreme_value = current["macd"]
            candidate = None
        if index <= extreme_index:
            continue

        previous = recent[index - 1]
        crossed_up = previous["macd"] <= previous["signal"] and current["macd"] > current["signal"]
        crossed_down = previous["macd"] >= previous["signal"] and current["macd"] < current["signal"]
        if side < 0 and crossed_up:
            candidate = index
        elif side > 0 and crossed_down:
            candidate = index
    finish()
    return result


def signal_events(points, window=120):
    """Chart events: qualified signal-line crosses and histogram zero-axis flips."""
    start = max(0, len(points) - window)
    qualified = qualifying_macd_crosses(points, window)
    rows = []
    for index in range(1, len(points)):
        previous, current = points[index - 1], points[index]
        if index >= start:
            if index in qualified["golden"]:
                rows.append({"kind": "golden", "label": "黃金交叉", "date": current["date"]})
            if index in qualified["death"]:
                rows.append({"kind": "death", "label": "死亡交叉", "date": current["date"]})
        if previous["histogram"] <= 0 < current["histogram"]:
            rows.append({"kind": "positive", "label": "MACD 柱狀體負轉正", "date": current["date"]})
        if previous["histogram"] >= 0 > current["histogram"]:
            rows.append({"kind": "negative", "label": "MACD 柱狀體正轉負", "date": current["date"]})
    return rows


def latest_recent_signal(points, kinds, window=3):
    """Return only the newest event direction in the last N trading bars."""
    cutoff = {point["date"] for point in points[-window:]}
    events = [(event["date"], event["kind"]) for event in signal_events(points)
              if event["kind"] in kinds and event["date"] in cutoff]
    if not events:
        return "", ""
    latest_date, latest_kind = max(events)
    return latest_kind, latest_date


def latest_event(points, kind):
    return next((event["date"] for event in reversed(signal_events(points))
                 if event["kind"] == kind), "")


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        url = request.url
        path = str(url.split("?", 1)[0].split("/", 3)[-1]) if "/" in url else ""
        # URL parsing is delegated to the JS URL implementation via the request.
        from js import URL
        parsed = URL.new(url)
        path = str(parsed.pathname)
        method = str(request.method).upper()
        try:
            await self.ensure_schema()
            if path == "/health":
                return Response.json({"ok": True, "worker": "dennyusbk"})
            if path == "/api/holdings" and method == "GET":
                await self.sync_sheet()
                return Response.json(await self.all("SELECT symbol, shares, cost FROM holdings ORDER BY symbol"))
            if path == "/api/holdings" and method == "POST":
                data = plain(await request.json())
                symbol = valid_symbol(data.get("symbol"))
                shares, cost = float(data.get("shares", 0)), float(data.get("cost", 0))
                if shares <= 0 or cost < 0:
                    raise ValueError("股數須大於 0，持有成本不可小於 0。")
                await self.run("INSERT INTO holdings(symbol,shares,cost,source) VALUES(?,?,?,'app') ON CONFLICT(symbol) DO UPDATE SET shares=excluded.shares,cost=excluded.cost,source='app'", symbol, shares, cost)
                return Response.json({"symbol": symbol, "shares": shares, "cost": cost})
            if path == "/api/my-holdings" and method == "GET":
                key = self.watchlist_key(request)
                return Response.json(await self.all("SELECT symbol FROM user_holdings WHERE watchlist_id=? ORDER BY symbol", key))
            if path == "/api/my-holdings" and method == "POST":
                key = self.watchlist_key(request)
                data = plain(await request.json()); symbol = valid_symbol(data.get("symbol"))
                await self.run("INSERT OR IGNORE INTO user_holdings(watchlist_id,symbol,created_at) VALUES(?,?,?)", key, symbol, datetime.now(timezone.utc).isoformat())
                return Response.json({"symbol": symbol})
            if path.startswith("/api/my-holdings/") and method == "DELETE":
                key = self.watchlist_key(request); symbol = valid_symbol(unquote(path.rsplit("/",1)[-1]))
                await self.run("DELETE FROM user_holdings WHERE watchlist_id=? AND symbol=?", key, symbol)
                return Response.json({"ok": True})
            if path == "/api/watchlist-scan" and method == "GET":
                key = self.watchlist_key(request)
                symbols = [r["symbol"] for r in await self.all("SELECT symbol FROM user_holdings WHERE watchlist_id=? ORDER BY symbol", key)]
                return Response.json(await self.scan_symbols(symbols, "my", "我的持股"))
            if path.startswith("/api/holdings/") and method == "DELETE":
                symbol = valid_symbol(unquote(path.rsplit("/", 1)[-1]))
                await self.run("DELETE FROM holdings WHERE symbol=?", symbol)
                return Response.json({"ok": True})
            if path == "/api/sync-sheet" and method == "POST":
                result = await self.sync_sheet(force=True)
                return Response.json(result)
            if path == "/api/alerts" and method == "GET":
                rows = await self.all("SELECT id,symbol,kind,signal_date,macd,signal FROM alerts ORDER BY id DESC LIMIT 100")
                return Response.json([{"id": r["id"], "symbol": r["symbol"], "kind": r["kind"], "label": LABELS.get(r["kind"], r["kind"]), "date": r["signal_date"], "macd": r["macd"], "signal": r["signal"]} for r in rows])
            if path == "/api/quotes" and method == "GET":
                sheet = await self.sync_sheet()
                holdings = await self.all("SELECT symbol,shares,cost,source FROM holdings ORDER BY symbol")
                quotes, errors = [], []
                for h in holdings:
                    try:
                        data = await self.stock_data(h["symbol"])
                        p = data["points"][-1]
                        cost = float(h["cost"] or 0)
                        if h["source"] == "sheet" and cost <= 0:
                            cost = p["close"]
                            await self.run("UPDATE holdings SET cost=? WHERE symbol=? AND source='sheet' AND cost<=0", cost, h["symbol"])
                        shares = float(h["shares"] or 0)
                        pnl = (p["close"] - cost) * shares if shares and cost else None
                        quotes.append({"symbol": h["symbol"], "shares": shares, "cost": cost, "price": p["close"], "value": p["close"] * shares if shares else None, "pnl": pnl, "pnl_pct": (p["close"] / cost - 1) * 100 if cost else None, "macd": p["macd"], "signal": p["signal"], "histogram": p["histogram"], "date": p["date"]})
                    except Exception as error:
                        errors.append({"symbol": h["symbol"], "error": str(error)})
                return Response.json({"quotes": quotes, "errors": errors, "sheet": sheet, "holding_count": len(holdings)})
            if path == "/api/scan" and method == "POST":
                return Response.json(await self.scan_holdings())
            if path.startswith("/api/history/"):
                symbol = valid_symbol(unquote(path.rsplit("/", 1)[-1]))
                data = await self.stock_data(symbol)
                return Response.json({"symbol": symbol, "points": [{"date": p["date"], "close": p["close"], "macd": p["macd"], "signal": p["signal"], "histogram": p["histogram"]} for p in data["points"][-120:]]})
            if path.startswith("/api/stock-detail/"):
                symbol = valid_symbol(unquote(path.rsplit("/", 1)[-1]))
                data = await self.stock_data(symbol)
                pts=data["points"]
                return Response.json({"symbol": symbol, "date": pts[-1]["date"], "bar_count":len(pts), "indicator_ready":len(pts)>=35, "volume_indicator_ready":len(pts)>=65, "current_volume_spike_date":data.get("spike_date"), "events":data["events"], "points":pts[-240:]})
            if path in ("/api/market-scan", "/api/market-scan/latest") and method == "GET":
                return Response.json(await self.market_scan(parsed))
            asset = await self.env.ASSETS.fetch(request)
            return asset
        except ValueError as error:
            return Response.json({"error": str(error)}, status=400)
        except Exception as error:
            return Response.json({"error": str(error) or "服務暫時無法完成請求"}, status=503)

    async def all(self, sql, *values):
        result = await self.env.DB.prepare(sql).bind(*values).all()
        return plain(result.results) or []

    async def run(self, sql, *values):
        return await self.env.DB.prepare(sql).bind(*values).run()

    async def ensure_schema(self):
        global SCHEMA_READY
        if SCHEMA_READY:
            return
        await self.run("CREATE TABLE IF NOT EXISTS holdings(symbol TEXT PRIMARY KEY,shares REAL NOT NULL DEFAULT 0,cost REAL NOT NULL DEFAULT 0,source TEXT NOT NULL DEFAULT 'app')")
        await self.run("CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY AUTOINCREMENT,symbol TEXT NOT NULL,kind TEXT NOT NULL,signal_date TEXT NOT NULL,macd REAL NOT NULL,signal REAL NOT NULL,created_at TEXT NOT NULL,UNIQUE(symbol,kind,signal_date))")
        await self.run("CREATE TABLE IF NOT EXISTS universe_cache(group_name TEXT PRIMARY KEY,symbols TEXT NOT NULL,updated_at TEXT NOT NULL)")
        await self.run("CREATE TABLE IF NOT EXISTS market_scan_results(group_name TEXT NOT NULL,as_of TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(group_name,as_of))")
        await self.run("CREATE TABLE IF NOT EXISTS user_holdings(watchlist_id TEXT NOT NULL,symbol TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(watchlist_id,symbol))")
        SCHEMA_READY = True

    def watchlist_key(self, request):
        from js import String
        key = str(request.headers.get("X-Watchlist-ID") or "").strip()
        if not key or len(key)>100 or not re.fullmatch(r"[A-Za-z0-9_-]+",key): raise ValueError("持股識別碼無效")
        return key

    async def get_json(self, url, init=None):
        response = await fetch(url, **(init or {}))
        if not response.ok:
            raise ValueError(f"資料來源回應 {response.status}")
        return plain(await response.json())

    async def stock_data(self, symbol):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?range=1y&interval=1d&events=history&includeAdjustedClose=true"
        payload = await self.get_json(url, {"headers": {"Accept": "application/json", "User-Agent": "Mozilla/5.0 Denny888/1.0"}})
        result = (payload.get("chart") or {}).get("result") or []
        if not result:
            raise ValueError(f"{symbol} 找不到價格資料")
        item = result[0]
        quote_data = (item.get("indicators") or {}).get("quote", [{}])[0] or {}
        closes, opens, highs, lows, volumes = [quote_data.get(k) or [] for k in ("close", "open", "high", "low", "volume")]
        adjusted = ((item.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or closes
        timestamps = item.get("timestamp") or []
        rows = []
        for i, stamp in enumerate(timestamps):
            vals = (closes[i] if i < len(closes) else None, opens[i] if i < len(opens) else None, highs[i] if i < len(highs) else None, lows[i] if i < len(lows) else None)
            if any(v is None for v in vals):
                continue
            close = float(vals[0]); adj = adjusted[i] if i < len(adjusted) else close
            factor = float(adj) / close if close else 1
            rows.append({"date": datetime.fromtimestamp(stamp, timezone.utc).date().isoformat(), "open": float(vals[1]) * factor, "high": float(vals[2]) * factor, "low": float(vals[3]) * factor, "close": float(adj), "volume": float(volumes[i] or 0) if i < len(volumes) else 0})
        # Denny777 calculates every indicator from its latest 200 stored bars.
        rows = rows[-200:]
        if len(rows) < 35:
            raise ValueError(f"{symbol} 日線不足 35 根，暫不計算 MACD")
        c = [r["close"] for r in rows]
        macd12, macd26 = ema(c, 12), ema(c, 26)
        macd = [a - b for a, b in zip(macd12, macd26)]
        signal = ema(macd, 9)
        moving_averages = {}
        for window in (5, 20, 60, 120):
            moving_averages[window] = [
                sum(c[i - window + 1:i + 1]) / window if i + 1 >= window else None
                for i in range(len(c))
            ]
        points = []
        for i, row in enumerate(rows):
            point = {**row, "macd": macd[i], "signal": signal[i], "histogram": macd[i] - signal[i]}
            point.update({f"ma{window}": moving_averages[window][i] for window in moving_averages})
            points.append(point)
        events = signal_events(points)
        spike_date=""
        if len(points)>=65:
            baseline=sorted((p["volume"] for p in points[-65:-5]),reverse=True)[2:]
            avg=sum(baseline)/len(baseline) if baseline else 0
            max_day=max(points[-5:],key=lambda p:p["volume"])
            if avg and max_day["volume"]>avg*1.5: spike_date=max_day["date"]
        return {"points": points, "events": list(reversed(events)),"spike_date":spike_date}

    async def scan_holdings(self):
        await self.sync_sheet()
        holdings = await self.all("SELECT symbol FROM holdings ORDER BY symbol")
        alerts = []; errors = []
        for item in holdings:
            symbol = item["symbol"]
            try:
                points = (await self.stock_data(symbol))["points"]
                if len(points) < 2: continue
                b = points[-1]
                kind_map = {"positive": "macd_positive", "negative": "macd_negative",
                            "golden": "golden_cross", "death": "death_cross"}
                found = [event for event in signal_events(points) if event["date"] == b["date"]]
                for event in found:
                    kind = kind_map[event["kind"]]
                    label = LABELS[kind]
                    inserted = await self.run("INSERT OR IGNORE INTO alerts(symbol,kind,signal_date,macd,signal,created_at) VALUES(?,?,?,?,?,?)", symbol, kind, b["date"], b["macd"], b["signal"], datetime.now(timezone.utc).isoformat())
                    meta = plain(getattr(inserted, "meta", None)) or {}
                    if meta.get("changes", 0): alerts.append({"symbol": symbol, "kind": kind, "label": label, "date": b["date"], "macd": round(b["macd"], 4), "signal": round(b["signal"], 4)})
            except Exception as error: errors.append({"symbol": symbol, "error": str(error)})
        return {"alerts": alerts, "errors": errors}

    async def sync_sheet(self, force=False):
        sheet_id = str(getattr(self.env, "SHEET_ID", "") or DEFAULT_SHEET_ID)
        if not sheet_id: return {"count": 0, "new": 0, "error": None, "message": "尚未設定 Google Sheet"}
        gid = str(getattr(self.env, "SHEET_GID", "") or DEFAULT_SHEET_GID)
        url = f"https://docs.google.com/spreadsheets/d/{quote(sheet_id)}/export?format=csv&gid={quote(gid)}"
        response = await fetch(url, headers={"User-Agent": "Denny888-PWA/1.0"})
        if not response.ok: return {"count": 0, "new": 0, "error": f"Google Sheet 回應 {response.status}"}
        text = await response.text(); reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)
        if not reader.fieldnames: return {"count": 0, "new": 0, "error": "Google Sheet 沒有標題列"}
        header = {str(x or "").strip().casefold(): x for x in reader.fieldnames}
        symcol = next((header[k] for k in ("代號", "股票代號", "ticker", "symbol") if k in header), None)
        qtycol = next((header[k] for k in ("股數", "數量", "shares") if k in header), None)
        costcol = next((header[k] for k in ("平均成本", "每股成本", "持有成本", "cost", "avg cost") if k in header), None)
        if not symcol: return {"count": 0, "new": 0, "error": "Google Sheet 找不到代號欄"}
        imported = 0; count = 0
        for row in rows:
            raw = str(row.get(symcol) or "").strip()
            if not raw: continue
            symbol = valid_symbol(raw); count += 1
            parse_num = lambda val: float(str(val or "").replace(",", "").replace("$", "").strip()) if str(val or "").strip() else None
            shares = parse_num(row.get(qtycol)) if qtycol else None
            cost = parse_num(row.get(costcol)) if costcol else None
            existing = await self.all("SELECT symbol FROM holdings WHERE symbol=?", symbol)
            if not existing:
                await self.run("INSERT INTO holdings(symbol,shares,cost,source) VALUES(?,?,?,'sheet')", symbol, shares if shares is not None else 5, cost or 0)
                imported += 1
        return {"count": count, "new": imported, "error": None}

    async def market_symbols(self, group):
        if group in ("sheet", "etf"):
            sheet_id=str(getattr(self.env,"SHEET_ID","") or DEFAULT_SHEET_ID)
            gid=str(getattr(self.env,"SHEET_GID","") or DEFAULT_SHEET_GID)
            if not sheet_id: raise ValueError("尚未設定 Google Sheet")
            csv_text=await (await fetch(f"https://docs.google.com/spreadsheets/d/{quote(sheet_id)}/export?format=csv&gid={quote(gid)}")).text()
            reader=csv.DictReader(io.StringIO(csv_text)); rows=list(reader)
            headers={str(h or "").strip().casefold():h for h in reader.fieldnames or []}
            expected=("美股觀察名單","觀察清單") if group=="sheet" else ("美股etf名單","etf清單")
            col=next((headers[k] for k in expected if k in headers),None)
            if col is None: raise ValueError(f"Google Sheet 找不到 {UI_LABELS[group]} 欄位")
            return list(dict.fromkeys(valid_symbol(row.get(col)) for row in rows if str(row.get(col) or "").strip()))
        if group not in GROUPS: raise ValueError("未知的股票分類")
        if group in FIXED_GROUPS:
            symbols = FIXED_GROUPS[group]
            await self.run("INSERT INTO universe_cache(group_name,symbols,updated_at) VALUES(?,?,?) ON CONFLICT(group_name) DO UPDATE SET symbols=excluded.symbols,updated_at=excluded.updated_at", group, json.dumps(symbols), datetime.now(timezone.utc).isoformat())
            return symbols
        cached = await self.all("SELECT symbols,updated_at FROM universe_cache WHERE group_name=?", group)
        if cached:
            updated = datetime.fromisoformat(cached[0]["updated_at"])
            if datetime.now(timezone.utc) - updated < timedelta(days=7): return json.loads(cached[0]["symbols"])
        label, sector, limit = GROUPS[group]
        if group in ("sp500","midcap400","dow"):
            wiki={"sp500":"https://en.wikipedia.org/wiki/List_of_S%26P_500_companies","midcap400":"https://en.wikipedia.org/wiki/List_of_S%26P_400_companies","dow":"https://en.wikipedia.org/wiki/List_of_Dow_Jones_Industrial_Average_companies"}[group]
            response = await fetch(wiki, headers={"User-Agent": "Mozilla/5.0 Denny888/1.0"})
            html = await response.text(); symbols = []
            match = re.search(r'<table[^>]*id="constituents"[^>]*>(.*?)</table>', html, re.S)
            if not match: match=re.search(r'<table[^>]*class="[^"]*wikitable[^"]*"[^>]*>(.*?)</table>',html,re.S)
            if not match: raise ValueError("暫時無法讀取 S&P 500 名單")
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", match.group(1), re.S):
                cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
                if cells:
                    ticker = re.sub(r"<[^>]+>", "", cells[0]).strip()
                    if re.fullmatch(r"[A-Z]{1,5}(?:\.[A-Z])?", ticker): symbols.append(ticker.replace(".", "-"))
        elif group in ("nasdaq","russell2000"):
            url="https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt" if group=="nasdaq" else "https://www.ishares.com/us/products/239710/ishares-russell-2000-etf/latest-holdings.csv"
            text=await (await fetch(url,headers={"User-Agent":"Mozilla/5.0 Denny888/1.0"})).text()
            if group=="nasdaq":
                symbols=[r.split("|")[0] for r in text.splitlines()[1:] if "|" in r and not r.startswith("File Creation Time") and r.split("|")[0].isalpha()]
            else:
                symbols=[]
                for row in csv.DictReader(io.StringIO(text)):
                    sym=(row.get("Ticker") or row.get("Symbol") or "").strip()
                    if sym and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}",sym):symbols.append(sym.replace(".","-"))
        else:
            sectors = ("Consumer Defensive", "Consumer Cyclical") if group == "consumer" else (sector,)
            collected = {}
            for sec in sectors:
                query = {"operator": "AND", "operands": [{"operator": "eq", "operands": ["region", "us"]}, {"operator": "eq", "operands": ["sector" if group != "telecom" else "industry", sec]}]}
                body = {"query": query, "quoteType": "EQUITY", "offset": 0, "size": 250, "sortField": "intradaymarketcap", "sortType": "DESC", "userId": "", "userIdType": "guid"}
                data = await self.get_json("https://query1.finance.yahoo.com/v1/finance/screener?corsDomain=finance.yahoo.com&formatted=false&lang=en-US&region=US", {"method": "POST", "headers": {"Content-Type": "application/json", "Accept": "application/json"}, "body": json.dumps(body)})
                quotes = (((data.get("finance") or {}).get("result") or [{}])[0].get("quotes") or [])
                for item in quotes:
                    if item.get("symbol"): collected[item["symbol"]] = item
            symbols = [item["symbol"] for item in sorted(collected.values(), key=lambda x: x.get("marketCap") or 0, reverse=True)[:limit]]
        symbols = list(dict.fromkeys(symbols))[:limit]
        if not symbols: raise ValueError(f"{label} 名單目前無法取得")
        await self.run("INSERT INTO universe_cache(group_name,symbols,updated_at) VALUES(?,?,?) ON CONFLICT(group_name) DO UPDATE SET symbols=excluded.symbols,updated_at=excluded.updated_at", group, json.dumps(symbols), datetime.now(timezone.utc).isoformat())
        return symbols

    async def market_scan(self, parsed):
        group = str(parsed.searchParams.get("group") or "sheet")
        if group == "my":
            return await self.scan_symbols([],group,UI_LABELS[group])
        if group not in (*UI_GROUPS, "all") or group == "my":
            raise ValueError("未知的股票分類")

        asset = await self.env.ASSETS.fetch(
            Request("https://assets.local/data/market-scan-latest.json")
        )
        if not asset.ok:
            raise ValueError("備援站尚未發布完整掃描資料")
        publication = plain(await asset.json())
        if publication.get("status") != "complete":
            raise ValueError("備援站掃描資料尚未完成")

        if group == "all":
            rows = publication.get("rows", [])
            missing = publication.get("missing", [])
            count = publication.get("count", len(rows))
            target_count = publication.get("target_count", count + len(missing))
            missing_count = publication.get("missing_count", max(0, target_count - count))
            group_label = UI_LABELS[group]
        else:
            rows = [row for row in publication.get("rows", []) if group in row.get("groups", [])]
            missing = [item for item in publication.get("missing", []) if group in item.get("groups", [])]
            coverage = publication.get("groups", {}).get(group, {})
            count = coverage.get("count", len(rows))
            target_count = coverage.get("target_count", count + len(missing))
            missing_count = coverage.get("missing_count", max(0, target_count - count))
            group_label = UI_LABELS[group]

        return {
            **publication,
            "group": group,
            "group_label": group_label,
            "rows": rows,
            "missing": missing,
            "count": count,
            "target_count": target_count,
            "total": target_count,
            "missing_count": missing_count,
            "groups": publication.get("groups", {}),
            "offset": 0,
            "next_offset": None,
        }

    async def scan_symbols(self,symbols,group,label,parsed=None):
        offset = int(parsed.searchParams.get("offset") or "0") if parsed else 0
        limit = min(15, max(1, int(parsed.searchParams.get("limit") or "15"))) if parsed else 15
        rows = []
        for symbol in symbols[offset:offset + limit]:
            try:
                points = (await self.stock_data(symbol))["points"]
                if not points: continue
                current, previous = points[-1], points[-2]
                recent_volumes = points[-5:]
                baseline_volumes = points[-65:-5] if len(points) >= 65 else []
                baseline_sorted=sorted((p["volume"] for p in baseline_volumes),reverse=True)
                trimmed=baseline_sorted[2:]
                baseline_volume = sum(trimmed) / len(trimmed) if len(baseline_volumes)==60 and trimmed else 0
                max_volume_day = max(recent_volumes, key=lambda p: p["volume"])
                vol_pct = (max_volume_day["volume"] / baseline_volume - 1) * 100 if baseline_volume else 0
                spike = baseline_volume > 0 and max_volume_day["volume"] > 1.5 * baseline_volume
                avg_dollar = sum(p["close"] * p["volume"] for p in points[-20:]) / min(20,len(points))
                cross_kind,cross_date=latest_recent_signal(points,("golden","death"))
                zero_kind,zero_date=latest_recent_signal(points,("positive","negative"))
                rows.append({"symbol": symbol, "close": current["close"], "change_pct": (current["close"] / previous["close"] - 1) * 100 if previous["close"] else 0,
                    "golden": cross_date if cross_kind=="golden" else "", "positive": zero_date if zero_kind=="positive" else "", "negative": zero_date if zero_kind=="negative" else "", "death": cross_date if cross_kind=="death" else "",
                    "volume": current["volume"], "vol_pct": vol_pct, "avg_dollar_volume": avg_dollar, "spike": spike,
                    "spike_dates": [max_volume_day["date"]] if spike else [], "macd": current["macd"], "signal": current["signal"], "date": current["date"],"groups":[group],"change":current["close"]-previous["close"]})
            except Exception:
                continue
        as_of=max((r["date"] for r in rows),default="")
        groups={k:{"label":UI_LABELS[k],"count":len(rows) if group==k else 0,"target_count":len(symbols) if group==k else 0} for k in UI_GROUPS}
        groups[group]={"label":label,"count":len(rows),"target_count":len(symbols)}
        return {"status":"complete","phase":"published","group":group,"group_label":label,"as_of":as_of,"published_at":datetime.now(timezone.utc).isoformat(),"rows":rows,"missing":[],"groups":groups,"count":len(rows),"total":len(symbols),"offset":offset,"next_offset":offset+limit if offset+limit<len(symbols) else None,"volume_threshold":1.5,"volume_window":5,"volume_baseline_window":60}
