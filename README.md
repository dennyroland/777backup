# 美股雷達站

此 repo 收錄 Flask/PWA 美股掃描器「美股雷達站」，介面包含個人持股、MACD 歷史圖、個股詳情及市場訊號掃描。

## Windows 本機啟動

需要 Python 3.10 或更新版本。在此資料夾開啟 PowerShell：

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

編輯 `.env` 設定所需資料來源，然後執行：

```powershell
python -m flask --app app run --host 127.0.0.1 --port 5002
```

瀏覽 <http://127.0.0.1:5002/>。持股及掃描資料會儲存在此資料夾的 `portfolio.db`。如需 Sheet 匯入功能，再填入 `SHEET_ID` 和 `SHEET_GID`。

## 我的持股

任何訪客都可在首頁輸入股票代號新增持股，並可刪除清單中的股票。代號清單儲存在 SQLite，不要求登入，也不記錄股數、成本或損益。瀏覽器保留一個匿名識別碼，用來取回自己的資料；不同瀏覽器或裝置不會自動同步。持股指標與個股 MACD 歷史圖透過行情 API 顯示，訊號紀錄列出金叉、爆量＋金叉、爆量＋負轉正。

## 功能與資料

所有「N 日」指標期間與訊號回溯範圍均按 N 根有效日線（交易日）計算，週末及休市日不計入。行情 API 使用日曆日期作為取數緩衝時，只用來取得足夠日線，不作指標期數。

- 儲存在 SQLite 並依匿名瀏覽器識別碼區分的美股持股清單；不記錄股數、成本或損益。
- 120 個交易日 MACD(12,26,9) 歷史圖與個股詳情；個股 K 線上的 MA5/20/60/120 使用相應交易日的收盤價平均。
- 有效金叉：在最近 120 個交易日內的 MACD 零軸下方走勢段，黑線創出該段新低後，再向上穿越訊號線；若之後再創更低點，先前金叉候選作廢。有效死叉反向判定：在零軸上方走勢段創新高後，黑線向下穿越訊號線；若之後再創更高點，先前死叉候選作廢。個股圖表中金叉及死叉合計只標出目前顯示範圍內最新兩次有效訊號。
- 若最近 3 個交易日內同時出現同一組相反訊號（正轉負／負轉正，或死叉／金叉），掃描列表及個股訊號卡只顯示日期較新的訊號。
- 美股收盤掃描涵蓋 S&P 500、S&P MidCap 400、道瓊工業、羅素2000、醫療保健前 50、金融前 10、電信營運商前 10、消費品前 50、AI電力（CEG、VST、TLN、NRG、NEE、AEP、SO、FE、DUK、GEV、BE、ETN、PWR、XLU、GRID）、Nasdaq 掛牌股票（排除 ETF、測試代號、權證、優先股等非普通股，以及與 S&P 500 重複的代號），以及 [觀察清單與 ETF清單](https://docs.google.com/spreadsheets/d/1miH6Rv7AS0xI8bxM-9X-kHTErM3SuPmx-55xh4-nj28/edit?usp=sharing)。S&P 500、S&P MidCap 400 及道瓊成分來自目前成分表；羅素2000以 iShares IWM 的 Equity 持股作為免費、定期更新的名單代理（ETF 可能不會逐一持有指數全部成分，實際筆數依基金持股變動）。Nasdaq 名單來自 Nasdaq Trader，每日載入且會隨掛牌變動；實際數量依名單變動。兩個 Google Sheet 清單分別讀取「美股觀察名單」與「美股ETF名單」欄下的代號；各分類保留成員資格，同一代號每天合併掃描一次。消費品合計防禦性與循環性消費類股。Nasdaq、羅素2000及「全部（合併去重）」列表每頁顯示 500 檔。
- 爆大量（取最近 5 個交易日中成交量最大的日期；此前 60 個交易日作為基準，先扣除其中最高量與次高量，再以其餘 58 日計算平均量；該日成交量須大於此平均量的 1.5 倍）、MACD 零軸翻轉、黃金／死亡交叉及組合篩選。掃描表的四種 MACD 訊號只顯示最近 3 個交易日內最新一次訊號的日期，沒有訊號時留白；組合篩選要求爆量日與 MACD 訊號日相同。
- 行情由排程在每日初掃與複核時透過 yfinance / Yahoo Finance 抓取並寫入 SQLite；首頁、持股報價、提醒及個股詳細資料只讀資料庫，盤中查詢不會即時呼叫 Yahoo。個股 K 線及移動平均需要初掃／複核已保存該代號的完整 OHLCV 日線。已加入「我的持股」的代號會納入下一次排程掃描；不在任何掃描名單或持股中的新查詢代號，必須先加入名單並等到排程抓取後才能顯示詳細資料。

「美股訊號掃描」讀取 SQLite 最近發布的交易日結果。每次掃描保存當日名單、逐股結果、行情缺漏及掃描時間。網頁的分類、訊號篩選與欄位排序直接使用這份結果。若上游資料暫時無法發布，網頁繼續顯示上一次成功的日期與結果。

本機開發可執行 `python scheduled_market_scan.py`，產生最近已到期的交易日結果。觀察清單及 ETF清單分別讀取同一 Google Sheet 中「美股觀察名單」和「美股ETF名單」欄，共用持股由管理頁維護。

## GitHub 市場行情快照

`data/market_snapshot.sqlite` 是從本機 `portfolio.db` 匯出的市場資料快照，包含掃描結果、分類名單、掃描紀錄及日線，不包含 `holdings`、`user_holdings` 或 `alerts` 個人資料表。更新快照時執行 `python scripts/export_market_snapshot.py`，再提交此檔案。正式 Raspberry Pi 服務仍使用 `~/.local/share/denny777/data/portfolio.db`；新版本啟動時會將較新且覆蓋度不低於現有資料的市場表同步進持久資料庫，並保留個人持股、提醒及瀏覽器清單。舊快照不會覆蓋較新的正式資料。

## ropihung 部署

正式服務使用 Gunicorn。Cloudflare Tunnel 連到 `http://127.0.0.1:5002`。市場掃描可公開瀏覽。本站將持股代號儲存在 SQLite 資料庫，以瀏覽器的匿名識別碼區分清單。

首頁的「我的持股」可新增或刪除這個瀏覽器的追蹤代號。[開啟美股雷達站](https://denny777.usdollar.win/)

在具備 user systemd、linger、Bubblewrap、Git、curl 及 Python 3.10+（含 venv）的 Linux 主機上，將此 repo 唯讀 deploy key 的私鑰存入 `~/.config/denny777/deploy_key`，將該目錄及私鑰的權限分別設為 `0700`、`0600`。部署程式使用嚴格主機驗證，請將已核對的 GitHub SSH 主機公鑰存入同目錄的 `known_hosts`。[GitHub 官方指紋](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)

從已審查的程式碼執行一次安裝：

```sh
bash deploy/ropihung/install.sh
systemctl --user status denny777.service denny777-deploy.timer denny777-market-scan.timer
curl -fsS http://127.0.0.1:5002/healthz
```

可在 `~/.config/denny777/service.env` 指定 `SHEET_ID`、`SHEET_GID` 或 `DENNY777_PORT`。未設定 Google Sheet 時，仍可在 APP 管理持股。

正式網域為 `https://denny777.usdollar.win`。Pi 以公開瀏覽模式提供市場掃描，個人持股透過 `/api/my-holdings` 管理。

計時器每兩分鐘檢查 `main`。新版本通過獨立資料庫測試後才會切換，實際服務的 `/healthz` 回傳狀態及完整 commit SHA。啟動失敗會回到前一個可用版本。資料庫存於 `~/.local/share/denny777/data/portfolio.db`，更版前的最近五份快照存於 `backups/`。套件安裝、測試與服務分別在 Bubblewrap 裡執行，GitHub 憑證位於沙箱外。若更新部署腳本或 systemd 單元，請審查後在主機重新執行安裝程式。

手動觸發檢查可執行 `systemctl --user start denny777-deploy.service`。在 ropihung 查看最近紀錄可執行 `journalctl _SYSTEMD_USER_UNIT=denny777-deploy.service -n 50 --no-pager`。

`denny777-market-scan.timer` 每 5 分鐘檢查一次 NYSE 日曆；這只檢查排程是否到期，不會每次都重抓行情。初掃在交易日收盤後 60 分鐘開始，初次複核在收盤後 120 分鐘開始；一般為美東 17:00、18:00，13:00 提早收盤時為 14:00、15:00。若初掃耗時較久，服務完成後會在下一個 5 分鐘檢查點接續複核。若第一次複核仍缺行情，缺漏代號每小時重試一次，最多 5 次；取得資料的代號會停止重試。行情逐檔處理，缺少個別代號不會阻擋其他已取得行情發布；最終仍缺漏者保留為待補。初掃與複核會保存 OHLCV 日線；舊資料庫缺少 OHLC 時，排程會重新抓取完整歷史以補足，網頁查詢不會觸發抓取。複核重新抓取名單行情；若 Yahoo 回傳的歷史資料較短，只有在重疊日期及收盤價吻合時才以快取的舊資料補齊歷史區段。主機恢復後會檢查最近到期的階段。手動檢查可用 `systemctl --user start denny777-market-scan.service`，實際發布結果可查 `/api/market-scan/latest`。選擇特定歷史日期與分類的例子為 `/api/market-scan?as_of=2026-11-18&group=sheet`。

持股匯入表的設定和正式 SQLite 資料庫存放在 Pi 上。行情與訊號僅供資訊參考。

公開網域透過 Cloudflare Tunnel 連到 Pi 上的 Gunicorn 與 SQLite。本機的 Worker / D1 設定來自原始專案，美股雷達站正式站使用上方的 Pi 部署流程。
