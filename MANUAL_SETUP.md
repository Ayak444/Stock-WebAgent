# 多路由第一版：部署與手工事項

程式已接入：日線 Yahoo 主路由、上市台股 TWSE 備援、5 分鐘有來源快取、資料品質檢查、quick/deep 分流、Groq 故障隔離及後端 route 日誌。此文件不代表正式環境已部署。

## 你需要手工完成

1. **Groq**：撤銷曾放入版本控制或失效的 Key，產生新 Key；到 Render → 服務 → Environment 更新 `GROQ_API_KEY`，並設定 `GROQ_MODEL=openai/gpt-oss-120b`。不要把 Key 貼進對話、前端或 Git。若仍設有舊 `MAIAGENT_API_KEY`，移除以免誤用。更新後重新部署／重啟服務。
2. **Supabase**：在專案設定確認 `SUPABASE_URL` 及後端專用 `SUPABASE_KEY`（以 `.env.example` 實際欄位為準），同步到 Render；曾提交的 secret key 請輪替。前端不可使用 secret/service-role Key。
3. **登入資料表**：先備份、比對 `migrations/001_auth_store.sql` 與現有資料庫，再於 Supabase SQL Editor 執行適用的遷移。若有重複 Email 或既有不同欄位，先處理資料衝突。這次路由本身不需要新資料表。
4. **Render**：部署此版本，維持一個 Uvicorn worker；基本環境變數為 `GROQ_API_KEY`、`SUPABASE_URL`、`SUPABASE_KEY`、`TZ=Asia/Taipei`、`PYTHON_VERSION=3.11.11`，監控功能另依下節設定 `DISCORD_WEBHOOK_URL` 與三個 `HOLDER_ALERT_*` 欄位。啟動命令 `uvicorn main:app --host 0.0.0.0 --port $PORT`。`PORT` 由 Render 自動提供，不要手動固定。快取與熔斷目前是單程序狀態，多副本需後續共用 Redis。
   專案同時包含 `.python-version`，避免 Render 在既有服務未同步 Blueprint 時改用預設 Python 3.14。若建置日誌仍顯示 3.14，刪除服務上覆寫的 `PYTHON_VERSION` 後重新加入 `3.11.11`，再 Clear build cache & deploy。
5. **驗收**：確認 `/health` 及 `/health/auth`；再用自己的帳號登入。若仍出現 Failed to fetch，檢查瀏覽器 Network 的 API 網址、HTTP 狀態及 Render 同時間日誌。不要分享密碼、Authorization header 或完整連線設定。
6. 測試快速分析不需 Groq；深度分析成功時 `ai_route.used=true`。失效 Key 下仍應得到技術結果，`ai_route.reason` 指出退回原因。Render 日誌搜尋 `route task=` 檢查選路。

## 大戶增持 × 量能放大監控

這項功能預設 `HOLDER_ALERT_ENABLED=false`、`HOLDER_ALERT_DRY_RUN=true`，不會自動發送。請依序完成：

1. 先備份 Supabase，再在 SQL Editor 執行 `migrations/002_holder_volume_alerts.sql`。確認三張表 `holder_alert_snapshots`、`holder_alert_events`、`holder_alert_state` 已建立、RLS 已啟用，而且沒有 anon/authenticated policy。遷移可重複執行。
2. Render Environment 新增 `HOLDER_ALERT_TICKERS`。格式只能是逗號分隔的 4–6 位數台股代號並帶市場尾碼，例如 `2330.TW,6488.TWO`；去重後最多 20 檔。
3. 保持 `HOLDER_ALERT_ENABLED=true`、`HOLDER_ALERT_DRY_RUN=true` 部署一次。20:30（Asia/Taipei）後啟動會補跑；檢查 `/api/holder-alerts/status`、`/health` 摘要與 Supabase snapshots/state。dry-run 不應出現 event，也不應送 Discord。
4. 在 Discord 建立專用 Webhook，將 URL 只填入 Render 的 `DISCORD_WEBHOOK_URL` secret 欄位。不要貼到原始碼、前端、SQL、日誌或對話。
5. dry-run 驗收成功後才把 `HOLDER_ALERT_DRY_RUN=false` 並重新部署。通知會停用 mentions，HTTP 最長等待 10 秒；已送事件同檔 7 日內冷卻，失敗事件至少 6 小時後才可重試。
6. Render Free 服務休眠時不會在 20:30 自行喚醒。若必須準時執行，需使用不休眠方案或由外部排程在 20:30 後呼叫一般健康網址喚醒服務；啟動補跑與資料庫鎖會避免同一程序重複執行，但仍應維持單一 Uvicorn worker。

狀態 API 與 `/health` 只讀取程序記憶體，不查詢外部服務，也不回傳 webhook、Supabase 設定或上游錯誤。任何資料庫寫入或事件 claim 失敗都會停止該檔通知；請先修復 migration/權限，再等下一輪執行。

## 操作與界線

`POST /analyze` 保持原 targets 格式，新增 `mode: "quick" | "deep"`，預設 quick。最多 20 檔；deep 只對前 5 檔使用 AI，其他回傳技術分析及 budget_limit。日線價格與指標使用同一資料日期，不冒充即時報價。

回應增加 `route`（source、asof、degraded、from_cache、failed_sources、price_basis）與 `ai_route`。K 線也回傳 route。上市 `.TW` 才能走 TWSE；`.TWO`、海外股目前只有 Yahoo。官方備援最多 13 個月，較長區間只能走 Yahoo。歷史資料是未還原 OHLCV，不適合直接視為含股息總報酬。

資料最新日超過 7 個日曆天或起始缺口超過 10 天即拒絕，長假、停牌、新上市可能顯示無資料；目前尚未接入交易日曆。不回傳過期快取。每個行情來源上限 20 秒。Groq 401/403 停用至 Key 更新或程序重啟；429 冷卻 30–300 秒；連續三次其他錯誤冷卻 60 秒。AI 輸出分數及格式驗證失敗會退回技術分析。

本版不是自我學習最佳化演算法，也未完成全站權限改造、上櫃官方備援或正式環境連線驗收。登入根因仍須以實際部署的 `/health/auth`、登入 HTTP 回應和服務日誌確認。

## 每帳號成交量放大 Discord 通知

登入與個人通知各自需要正常的資料庫權限；`/health/auth` ready 只代表使用者表可以查詢，不能證明私有通知表可讀寫。收盤日線成交量須達前 15–20 個交易日正成交量中位數的 `VOLUME_ALERT_MULTIPLIER` 倍（預設 1.5），行情最後日期必須是台北時間當天才會發送。每帳號最多 20 檔。

1. 在 Render 設定正確同一專案的 `SUPABASE_URL` 與後端 `SUPABASE_KEY`（service role / secret）。先確認 `/health/auth` 回傳 ready。
2. 初次建置且資料表尚不存在時，備份 Supabase，再在 SQL Editor 執行 `migrations/003_account_volume_alerts.sql`。既有專案請先核對資料表，不必為每個 503 重跑遷移。確認兩張通知表 RLS 已開啟，且 anon/authenticated 無權讀寫。
3. 在 Render 產生互相獨立的 `AUTH_SESSION_SECRET`（至少 32 字元）及 `ALERT_WEBHOOK_ENCRYPTION_KEY`（執行 `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` 取得，**不要把輸出貼到對話或提交到 Git**）。遺失 Fernet 金鑰後，先前儲存的 Webhook 無法解密，需用戶重新輸入。
4. 設定 `VOLUME_ALERT_ENABLED=true`，視需求調整 `VOLUME_ALERT_MULTIPLIER`（大於 1），儲存並部署。`VOLUME_ALERT_TICKERS` 是舊全域設定，個人通知不再使用；`DISCORD_WEBHOOK_URL` 仍供其他全域任務使用，個人通知不會借用。
5. 每位使用者登入網站，在「成交量通知設定」填入 `2330.TW,6488.TWO` 之類的股票代號，以及自己頻道的官方 HTTPS Discord Webhook。網址在伺服器加密保存，讀取設定只顯示是否存在，不顯示原文。

每日 20:30 Asia/Taipei 執行，20:30–21:30 內啟動可補跑。同一帳號、股票、交易日的成功發送由資料庫去重；發送失敗可重試。Discord 已接受訊息、但資料庫尚未記錄成功時，仍可能因重試重送。Render Free 休眠可能錯過排程；需要準時通知應使用常駐服務或外部排程。

## ETF 低檔黃金交叉 Discord 通知

1. 沿用既有的 Supabase 後端權限、`ALERT_WEBHOOK_ENCRYPTION_KEY` 與 `migrations/003_account_volume_alerts.sql`。請在網站登入，於「成交量通知設定」儲存要接收 ETF 訊號的 Discord Webhook。若已完成這些設定，沿用原有帳號與同一頻道即可。
2. 在本機 `.env` 或 Render Environment 設定 `ETF_ALERT_DISCORD_ACCOUNT_EMAIL` 為該帳號的網站登入 Email。只有這個欄位未填時，才用舊的 `ETF_ALERT_EMAIL_TO` 查找帳號。請移除已停用的 `ETF_ALERT_EMAIL_FROM`、`ETF_ALERT_RESEND_API_KEY`，並在設定新欄位後移除舊的 `ETF_ALERT_EMAIL_TO`。
3. 把 `ETF_ALERT_TICKERS` 設為要追蹤的台灣 ETF，例如 `0050.TW,00878.TW,00937B.TWO`，並將 `ETF_ALERT_ENABLED` 由預設的 `false` 改成 `true` 後重啟或重新部署。清單以逗號分隔、去重後最多 20 檔。純代號會加上 `.TW`，上櫃標的請填 `.TWO`。ETF 功能透過自己的開關與清單控制，並沿用指定帳號儲存的 Discord Webhook。

台北時間 20:30 掃描當日未還原的收盤日線。兩個交叉須同一交易日發生，且當日 MACD(12,26,9) 與訊號線都低於零，前一根交易日線的 K 與 D 都低於 20。KD 使用 9 期與 1/3 平滑，Discord 通知附 ETF 代號、交易日、收盤價、MACD、訊號線、K、D 及 J（3K−2D）。優先以官方交易日核對近 180 天。Yahoo 的資料缺漏、過時或數值無效時，改用證交所或櫃買中心個別 ETF 的月報核對同一窗口。長窗口無法確認時，可使用近 60 天且至少有 35 根日線的完整窗口。遇到無法驗證的行情會待下一時段重試。

先備份 Supabase，確認已套用成交量通知表的遷移，再執行 [`005_etf_alert_scan_runs`](migrations/005_etf_alert_scan_runs.sql)，之後部署程式。資料表只開放後端讀寫，保存每日掃描進度。平日台北時間 20:30 掃描，未完成時於 21:00、21:30 補跑。同日晚間重啟會補跑當時的時段。每個時段最多認領一次，且距上次認領至少 16 分鐘。完成後停止重掃，隔天重新開始。

官方休市可記錄為 `market_closed`。個股行情、官方交易日資料或通知暫時無法取得時會記錄相應狀態，留待後續時段處理。已送達的帳號、ETF 與交易日保持去重。若 Discord 已接受請求卻未回應，或伺服器尚未將該次送達寫入資料庫，後續重試仍可能重複發送。

在已配置的伺服器執行 `python -m etf_golden_cross_alerts --check` 可驗證指定帳號及 Webhook 的儲存與解密設定，指令不會聯絡 Discord。啟動時也會在 Render Logs 記錄此檢查結果。搜尋 `etf_golden_cross destination=ready` 可確認程式已讀到並驗證帳號的 Webhook 格式。若為 `account_unavailable`、`webhook_unavailable` 或 `store_unavailable`，請分別檢查網站登入 Email、帳號的 Webhook 與加密金鑰，或資料庫連線與權限。

在平日 20:30 後可執行 `python -m etf_golden_cross_alerts` 處理尚未認領的時段，符合條件時會送出 Discord 通知。若只要在本機以模擬行情、資料庫及 Discord 驗證功能，執行 `python scripts/quality_gate.py`。

### 使用 Render Free 每日執行

將本版部署到 Render Free，並把 [GitHub Actions workflow](.github/workflows/etf-render-wake.yml) 放到 GitHub 儲存庫的預設分支。確認儲存庫已啟用 Actions。此流程在平日三個時段讀取 `/api/etf-alerts/status` 以喚醒服務並等待當天結果；也可從 GitHub **Actions → Verify Render ETF alert scan → Run workflow** 手動執行。台北時間平日 20:30 前或週末會直接略過，當天的查詢以午夜為限。

Actions 會核對台北交易日。當天完整掃描後，`completed_no_signal` 代表未發現訊號，`completed_delivered` 代表符合條件的通知皆已記錄為送達，`market_closed` 代表確認休市。未取得這三種狀態會回報尚未確認，請檢查下一次排程或 Render Logs。`/health` 可用於檢查服務與部署 SHA；ETF 結果以專用狀態端點為準。GitHub 排程可能延遲或略過，公開儲存庫連續 60 天沒有活動時也會停用排程。

## Render 免費方案的市場指標監測

[Monitor Render market data](.github/workflows/render-market-health.yml) 在預設分支啟用 GitHub Actions 後，每隔 7 或 8 分鐘讀取一次正式站公開的 `/macro`。在 GitHub 的 **Actions → Monitor Render market data** 可查看每次 HTTP 狀態、八項行情有效數及耗時，也可選 **Run workflow** 手動執行。假日等時段若八項資料皆完整、僅收盤行情被標記過期且 API 回傳 `partial`，流程顯示 `stale_close` 警告並列出受影響的指標，不把舊收盤計入有效項數，也不重試。盤中過期、資料缺漏或請求失敗時隔 15 秒重試，最多嘗試三次。此流程使用公開儲存庫的標準 Ubuntu runner，無需金鑰，與 ETF 掃描排程各自獨立。

[Render 免費方案](https://render.com/docs/free) 的 Web Service 連續 15 分鐘沒有流量就可能休眠，下一次連線需等待喚醒。監測請求會產生流量，能降低休眠機率。[GitHub 排程](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) 可能延遲或略過，公開儲存庫連續 60 天沒有活動也會停用排程，因此無法保證全天運作或首次載入一定低於一秒。

每個 Render 工作區每月有 750 小時免費執行額度，由所有免費 Web Service 共享。單一服務連續運行 31 天會用掉 744 小時，額度耗盡可能使整個工作區的免費服務暫停。若需節省額度，在此工作流程選單使用 **Disable workflow** 即可停止監測。

## 本次儀表板修正的部署與排錯

主要網站為 https://ayak4-trading-strategy-bot-l4oa.onrender.com/ 。請在 **對應這個網址的 Render Web Service** 部署 GitHub 最新版，Environment 也必須儲存在這個服務；另一個 Render 服務的健康狀態不代表此服務設定相同。

通知設定 503 時，先查看同一個服務 Render Logs 的 `account_volume_store` 分類。日誌只回傳安全的類型，不顯示金鑰、網址、使用者資料或上游錯誤原文：

| 分類 | 操作 |
| --- | --- |
| `key_rejected` 或僅有 HTTP 401 而無明確 SQL 代碼 | 核對 `SUPABASE_URL` 與 `SUPABASE_KEY` 是否來自同一個目前專案，金鑰是否仍有效，以及實際角色權限；HTTP 401 本身不能證明金鑰無效。儲存 Environment 後重新部署。即使預期填了 secret，仍須確認設定已實際套用到此服務。 |
| `permission_auth` 或 HTTP 403 / 42501 | 核對有效後端憑證是否具備 service_role 權限，以及兩張通知表與 RPC 的私有權限。不要開放 anon/authenticated，或停用通知表 RLS。 |
| `missing_schema` | 先核對連線專案，再核對通知表、欄位與函式；只有真正缺少結構時才補遷移。 |
| `connectivity` | 系統只會對暫時失敗的設定讀取重試一次；稍後按「重新載入」。持續失敗時檢查 Supabase Data API 與 Render 網路狀態。 |
| `unknown` | 查看安全的錯誤型別與代碼，確認 Data API 已啟用及服務部署版本；不貼任何正式憑證到對話。 |

`credential_kind` 只識別後端 secret、legacy service_role、公用金鑰或 unknown，不驗證金鑰有效性或專案是否相符。登入成功也不能代替通知設定頁的讀取驗證。若歷史 `users` 表仍允許公用角色讀取且未啟用 RLS，請在確認後端專用金鑰與登入可用後，另行移除公用角色權限並啟用 RLS；本次不直接更動正式資料庫。

首頁行事曆使用證交所已公告的上市除權息及市場休市資料，台北日期篩選未來 60 天；不是完整法說會或海外總經行事曆。市場排行只混合**相同交易日**的上市櫃行情，來源日期不同時會明示排除。RSS 加入 Google 新聞台股彙整備援，只統計有有效發布日期且在最近 72 小時的去重新聞，來源不足仍會標示部分覆盖。

回測手續費率與賣出稅率在頁面以**百分比**填寫，例如 `0.1425` 表示 `0.1425%`；最低手續費以 NT$ 填寫。頁面接受 0–10% 的費率與 NT$0–100,000 的最低手續費，這是輸入防呆範圍，不代表法定稅率。預設一般股票示例為 `0.1425% / NT$20 / 0.3%`，股票型 ETF 通常為 `0.1%` 賣出稅率，仍請依商品實際規則調整。錯誤輸入可按「恢復預設成本」。來源：[TWSE ETF 交易規則](https://www.twse.com.tw/zh/products/securities/etf/overview/rules.html)。

回測以台北時間 15:00 為當日收盤資料核對的起點。程式先用證交所年度休市表與已核對的臨時休市紀錄確認最新應完成的交易日，再以證交所或櫃買中心的逐月指數報告核對完整窗口與 30 個暖機交易日。Yahoo 的日期或行情通過核對才使用，否則改驗證對應交易所的個股日線。遇到指數發布延遲、個股停牌、新上市或行情缺漏，頁面會顯示無法驗證，避免以較早的資料填補窗口。每次回測的來源總預算為 45 秒；已核對的交易日可短期快取。

技術分析與回測伺服器計算上限 55 秒，頁面等待上限 65 秒；若服務剛從休眠啟動，仍可能需要使用者再按一次重新執行。寫入、登入與通知設定儲存不會在瀏覽器自動重送。

## 公開市場分析歷史

`POST /analyze` 的結果只回給發出請求的用戶。`/history` 和 `/history/tickers` 讀取伺服器排程產生的市場摘要。部署後先備份 Supabase，再執行 [`004_market_analysis_history`](migrations/004_market_analysis_history.sql)，建立排程使用的資料表並移除公用角色對舊表的存取。新表建立前，公開歷史會回傳空清單，技術分析照常運作。

舊表 `analysis_history` 可能含有舊版存入的個人損益和名稱。遷移保留原始資料，管理員可按資料保留政策另行處理。請一併檢查是否曾建立公開舊資料的 Supabase view、RPC 或自訂角色權限。

## 私人資料與模擬交易的分階段部署

這次有兩份**新增且可重複执行**的 SQL。先備份，依序執行；不要將舊表刪除，也不要把两份 SQL 當成同一個未經檢查的部署步驟：

1. 先在同一 Supabase 專案執行 [`account_atomic_operations`](supabase/migrations/20261002125008_account_atomic_operations.sql)。它新增私有 `virtual_positions`、原子交易與持股清單替換 RPC，不改動舊資料列／餘額，也不撤銷既有表權限。
2. 將這版程式部署到主要 Render 服務。核對 `/health/private`：必須 HTTP 200、`ready=true`，有效角色具備每一項需要的私有權限與 RPC EXECUTE；`/health/auth` 正常並不代表私有權限已通過。只回傳 `ready`、固定分類與 `credential_kind`；無正式憑證或使用者資料。
3. 確認登入、讀取個人持股與通知設定都正常後，再執行 [`account_access_hardening`](supabase/migrations/20261002125014_account_access_hardening.sql)。它為 `users`、`portfolios`、`trades`、`stress_tests` 啟用 RLS，撤銷 public/anon/authenticated 存取，並將後端權限縮到實際所需。再次驗證登入與 `/health/private`。
4. 若私有能力檢查未通過，先修正**對應主要網址服務**的同專案後端金鑰／Data API 設定並重新部署；不要先執行第二份 SQL，以免目前依賴公用角色的錯誤設定造成登入中斷。

所有個人 API 都依登入 session 判定帳號，不再相信傳入的 `user_id`；未登入回 HTTP 401，跨站寫入回 HTTP 403。舊客戶端即使帶了其他 UUID，也不能切換資料主人。持股清單替換會先驗證全部資料再於單一資料庫交易替換；儲存失敗回 HTTP 503，原清單保留。

手動持股清單是分析用的觀察清單，**不能作為模擬賣出的庫存**。只有經 `execute_virtual_trade` 的模擬買入才增加 `virtual_positions`；賣出須有足額模擬庫存，買入須有足額模擬餘額。帳戶、庫存、餘額、交易紀錄在單一 NUMERIC 交易完成或一起回滾。原有交易歷史與餘額會保留，舊手動清單與舊交易不會自動轉成新庫存。這是使用者指定價格的模擬記帳，不是券商下單，也未模擬實際成交成本。

通知頁若顯示 `encryption_not_configured`，管理員須在對應 Render 服務核對 `ALERT_WEBHOOK_ENCRYPTION_KEY` 是否為有效 Fernet key，再部署；`encryption_unavailable` 表示既有 Webhook 無法用目前金鑰讀取，先確認金鑰是否更換／遺失。不要任意生成新金鑰覆蓋原金鑰。遺失原金鑰時，使用者必須重新輸入 Webhook；服務不會回傳網址原文。

總經報價缺少來源、有效價格或日期時顯示「—」；只有一筆有效價格時不推算漲跌。法人資料採 TWSE／TPEx 已公告單日買賣超，回應內單位為股，頁面除以 1,000 顯示張，並標示各市場交易日期；並非連續買超。分析只將與個股行情同日的法人資料納入評分。

AI 摘要的 `generated_at` 是本次生成完成的台北時間，與來源新聞發布日期範圍分開顯示；輸入限最近 72 小時的有效日期新聞，較早新聞不得冒稱今日事件。這條摘要路徑未快取 LLM 結果，因此 `from_cache=false`；新聞來源限制仍適用。

## 公開 AI 額度

聊天每則最多 4,000 字；含搜尋上下文、新聞與系統提示的單次供應商輸入最多 16,000 字。所有付費 AI 路徑共用同一組額度。每個登入帳號或匿名來源在滾動 60 秒內可啟動 12 次 AI 工作、最多實際呼叫供應商 10 次。全站每滾動 60 秒可呼叫 24 次，每滾動 24 小時可呼叫 300 次。供應商呼叫失敗仍計入。快取命中與共用的情緒計算只計實際啟動的工作及供應商呼叫。

直接 AI 功能達上限時回 HTTP 429 和 `Retry-After`。技術分析與選股會保留原有非 AI 結果。匿名來源採 Uvicorn 提供的 ASGI 連線位址。應用程式不解析使用者送入的轉送標頭。若部署在反向代理後，請只信任已知代理，並確認其會清理轉送標頭；多位訪客可能共用同一匿名額度。計數保存在單一程序記憶體，重啟後歸零。增加 worker 或服務副本前，請將額度移至共用儲存。

## WebStock 子專案

WebStock 使用自己的 PostgreSQL 資料庫。在該資料庫執行 [`WebStock/schema.sql`](WebStock/schema.sql)，安裝 `WebStock/backend/requirements.txt` 的依賴，並在伺服器設定 `DATABASE_URL` 和有效的 `CRON_SECRET`。舊版預設值無法啟用排程。從 `WebStock/backend` 啟動 `uvicorn main:app`，或執行 `python hydrate_data.py` 手動回填。根目錄 `render.yaml` 的主站部署不需要載入 WebStock。

排程呼叫 `POST /api/cron/update` 與查詢 `GET /api/cron/jobs/{job_id}` 時，都須帶符合設定的 Bearer 驗證。啟動回 HTTP 202 和資料庫已保存的工作 UUID。查詢可看到 `PENDING`、`IN_PROGRESS`、`COMPLETED`、`PARTIAL` 或 `FAILED`。重複觸發會回同一個進行中的工作。伺服器重啟後，下一次觸發可繼續尚未開始的工作；已執行但超過 15 分鐘未更新的工作會標為失敗，再建立新的工作。

每檔股票的日線與回測結果一併提交。空白、無效或過時的行情會讓該檔失敗，原有日線和回測結果繼續保留。從專案根目錄執行完整離線測試前，請安裝根目錄和 WebStock 兩份 requirements。
