# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Taiwan stock financial data pipeline that fetches data from FinMind API, TDCC, and other sources, processes it, and outputs JSON files to GitHub Pages as a static API. Paired with a private `stock_map` repo that handles analysis and UI.

## Agent safety / Cross-workspace instructions

This pipeline and sibling `stock_map` are one system. For cross-repo data operations read stock_map's `AGENTS.md` / `CLAUDE.md` and `.claude/skills/_shared/agent-safety.md` (Q2/Q3); this file supplies data-workspace details, not an override of those safety restrictions. If the paired checkout is unavailable or instructions conflict, stop the affected write and report it; do not infer policy from historical notes.

Company-topic content follows stock_map's `docs/guides/COMPANY_TOPIC_STANDARD.md`, even when initiated here. Local copies of app metadata/topic indexes are inputs, not a new app source of truth; confirm the input version before use. Financial history and ETF accumulated metadata are not assumed rebuildable from a fresh clone.

## Rules with a single implementation

Engineering principles (one rule one implementation, missing is not zero, `/simplify` before commit) live in stock_map's `AGENTS.md`. These rules each have exactly one home here; do not write another, guard tests reject copies:

- **TW trading days / market holidays**: `finance_tools/core/trading_day.py` (calendar file `src/data/market/tw-trading-calendar.json`; typhoon closures go only in its `unscheduled`). Never fetch the TWSE holiday table or hard-code closed dates elsewhere. Rule for daily jobs: today's data present → update; absent and calendar says closed → skip as success; absent but a trading day → fail.
- **TW individual stock vs ETF**: `finance_tools/core/tw_codes.py` `is_tw_stock` (mirrors stock_map `company.mjs`); no `len(code) == 4` / `isdigit()` checks.
- **Missing financial items are `None`, never `0`**: `data_processor` (`_round_or_none`, `_margin`); financial companies have no gross profit / operating income.
- **ROC (民國) dates**: internal data is always Gregorian `YYYY-MM-DD`; convert only at the boundary (reading TWSE/TPEx/MOPS data, building ROC query params) with `finance_tools/core/roc_date.py` (same rules as stock_map `scripts/lib/roc_date.py` / `roc-date.mjs`, cross-checked by stock_map's `roc-date.test.mjs`). Never write `± 1911`, and never write ROC dates into our own outputs (`punishments.json` is Gregorian).
- **Taipei date / time**: `finance_tools/core/timezone.py` (`taipei_now`, `taipei_today`, `TAIPEI`; same names as stock_map `scripts/lib/taipei_time.py`). CI runs in UTC, so never `date.today()`, a bare `datetime.now()`, `timedelta(hours=8)` or `ZoneInfo('Asia/Taipei')`. The cron Worker keeps its own `TAIWAN_OFFSET_MS` (it cannot import Python).
- **SES email (SigV4)**: `etf_Crawler/notify_mail.py` (`send_mail`, signing in `ses_headers`); workflow alert mail (health-check etc.) does `sys.path.insert(0, 'etf_Crawler')` and imports it. The only other copy is the cron Worker (`cron/src/index.ts`, cannot import Python); both are cross-checked against stock_map `src/shared/lib/ses.mjs` by stock_map's `ses.test.mjs`. Never write `AWS4-HMAC-SHA256` anywhere else (`finance_tools/tests/test_ses_mail.py`).

Before committing code changes run `/simplify` on the diff to catch rewritten helpers.

## Package Manager

This project uses `uv` (not pip). Always use `uv run` to execute Python scripts.

```bash
uv sync --all-extras --dev   # Install dependencies
uv run finance_tools/cli.py [COMMAND] [OPTIONS]
```

## Common Commands

```bash
# Income statement / revenue update (writes local financial JSON; not the former all-domain update)
uv run finance_tools/cli.py financials-update --code 2330

# Topic-based update
uv run finance_tools/cli.py update-marketcap-inst --topic bbu

# Batch processing (per-company jobs in CI — batch N of 4)
uv run finance_tools/cli.py update-marketcap-inst --batch 2/4

# Rerun companies that failed in previous run
uv run finance_tools/cli.py financials-update --rerun

# Force update (bypass "already updated today" guard)
uv run finance_tools/cli.py update-marketcap-inst --force

# Limit number of companies (for quick testing)
uv run finance_tools/cli.py update-revenue --limit 10

# 內部人持股（月頻全量，一次拿全市場再逐家併進 company-financials）
# CI 走獨立的 weekly-insider-holdings.yml，不可再併回 weekly-shareholder-update.yml（2026-10-03 曾拖垮大戶榜）
uv run finance_tools/cli.py update-insider-holdings --force

# 日期型歷史封存：主檔只留當年＋前一年，更舊的整年搬進 company-financials-archive/（gzip）
# daily-update 週一~週六會自動跑（週日沒新資料，2026-09-13 起不跑）；--dry-run 真的不寫任何檔
uv run finance_tools/cli.py archive-history --dry-run

# 下市清除：名單上沒有的公司刪主檔，連同封存一起刪
uv run finance_tools/cli.py prune-financials --dry-run

# Run tests
uv run pytest finance_tools/tests/

# Python lint（只擋未定義名稱、重複定義等多半是 bug 的規則，見 ruff.toml）
uvx ruff@0.14.0 check
```

程式檢查在本機 push 前跑（pre-push hook，新 clone 先 `sh scripts/setup-hooks.sh` 安裝），做法與 stock_map 一致，
GitHub 上沒有程式檢查 workflow。cron 一致性每次都跑；推的 commit 有改到程式時再跑 ruff、pytest、
Node 守門測試（`npm test`），改到 `cron/src` 再加 cron Worker 型別檢查，全部必過；只推資料或文件不跑。

These examples use current parser commands in `finance_tools/cli.py`; older `full-update`, `update-marketcap` and `update-institutional-investors` examples in legacy guides are not executable instructions. `financials-update` does not mean “all domains”.

Update commands fetch external data and write local JSON / queues; they are not validation. `check-quality` also writes queues. The `generate-chip-topic` / `generate-disposition-forecast` commands can push outputs into stock_map; their `--dry-run` writes temporary outputs while skipping that push, not zero filesystem effects. CI commit/push can publish data; news crawlers can write remote D1. Inspect the exact task before running it, and never run updates or remote writes merely to verify instructions.

## Architecture

### Data Flow

```
FinMind API / TDCC API / voidful
        ↓
finance_tools/domains/       (domain-specific fetchers and tasks)
        ↓
finance_tools/orchestration/ (orchestration, batching)
        ↓
src/data/layer3/company-financials/{code}.json   (one file per company)
        ↓
GitHub Pages (public static JSON API)
```

### finance_tools/ Structure

- **cli.py** — Entry point; dispatches to task modules
- **core/** — Shared abstractions: `api_client.py` (FinMind quota management), `file_manager.py` (atomic JSON writes), `data_processor.py`, `merge_policy.py`, `timezone.py`, `trading_day.py`, `exceptions.py`
  - `merge_policy.py` — **合併規則與保留上限的唯一宣告處**（`merge_by_key`）。11 支程式都會寫
    `company-financials/{code}.json`，規則散在各處時曾長出兩套互斥的月營收政策。
    欄位歸誰管見 stock_map `docs/features/platform/財報檔欄位歸屬.md`。
  - `file_manager.load_financial_data()` 有**三種回傳值**：`{}`＝檔案不存在、`None`＝**檔案壞掉**、
    dict＝正常。看到 `None` 的寫入者一律跳過（不得拿片段覆寫）。壞檔**留在原地**。
  - `market_fetch.py` — **財報類資料（損益表、月營收、資產負債表、現金流量表）一律全市場抓取**：
    不帶 data_id，每一季／每一個月各一次請求拿回全部公司，再依代號分組逐家合併，不打逐家 API、不 sleep。
    FinMind 不帶 data_id 時只認單一日期（帶區間回空）。每次都抓完整視窗（`config.*_YEARS`），
    新公司、壞檔、新欄位都在下一輪補齊；任何一期抓失敗整輪停下、不寫任何檔。
    `financials-update` 約 20 秒、`update-balance-sheet` 約 40 秒（2026-10-22 實測）。
  - `data_processor.normalize_item_name()` — FinMind 科目名稱的括號有半形／全形兩種寫法且依年度而異，
    比對前一律正規化。漏掉會讓整年的營業現金流對不上（2021 年曾因此缺 823 家）。
- **domains/** — 一個資料領域一個資料夾，內含 `fetcher.py`（抓＋正規化）與 `tasks.py`（CLI 任務）。
  財報類（financials／revenue／balance_sheet）沒有 fetcher.py，抓取統一走 `core/market_fetch.py`。
  現有：`balance_sheet`、`company_info`、`company_roster`（上市櫃公司基本資料 t187ap03 CSV：兩個 repo 唯一的抓取入口，品質檢查、處置股預測與給 stock_map 名冊的原樣快照都用它）、`dividends`、`financials`、`insider`、
  `institutional_investors`、`margin_open_data`（證交所／櫃買融資開放資料：兩個 repo 唯一的抓取入口，市場情緒、處置股預測與給 stock_map 的融資快照都用它）、`margin_trading`、`market_sentiment`、`revenue`、`revenue_announcements`（月營收公布日，觀測站彙總表＋月中開放資料核對）、
  `securities_lending`、`shareholder`、`valuation`
- **orchestration/** — `company_processor.py`（逐家組裝）、`data_assembler.py`（把各領域的結果併進
  `company-financials/{code}.json`，一個領域一個 `merge_*`）、`fetch_orchestrator.py`（批次協調）、
  `check_quality.py`（資料品質＋下市殘留偵測）、`financials_update.py`、`marketcap_inst_update.py`
- **disposition/** — 處置股預測（獨立於 domains，自成一套流程）
- **market_events/** — 台股市場事件（內部人申報轉讓、停券、暫停交易與股東會、經營權異動、除權息預告），
  `update-market-events`，`market-events.yml` 台北 09:00／19:00。輸出 `src/data/market/events/` 本身就是累積狀態
  （內部人申報、停券的端點只回最新一天），**不可刪、不可整份覆寫**。stock_map 09:15／19:15 讀取後發布到 `/live`，
  所以欄位是 `/live` 已發布契約：只能新增，不改名、不刪、不改型別
- **us_financials/** — 美日韓財報，與台股走不同管線，輸出 `company-financials-{us,jp,kr}`。美股交 10-K／10-Q 的公司
  季報、年報以 SEC XBRL 為主（`sec_facts.py`，約 10 年；User-Agent 信箱固定用使用者指定的那個），Yahoo 補 SEC 沒有的欄位、
  市值、本益比、下次財報日；外國公司（20-F／40-F）、OTC ADR 與日韓只用 Yahoo。**名單讀 companies-all.json 的美日韓代號**
  （＝有題材分析的美股），不讀任何手寫清單：2026-09-11 以前讀 `us-tickers.json`（5/27 的 198 檔），
  之後新增分析的 432 家從來沒抓過財報。不在名單上的檔會被清掉（上限 max(20, 2%)）。
  金額一律存報表原幣（`financialCurrency`），不換匯；市值是交易幣別（`tradeCurrency`）。每週排程只抓到期的（`is_due`：新公司、
  財報日已到、最新一季季末超過 95 天），每月第一個週一全量
- **utils/** — `company_list_loader.py` (resolve --code/--topic to list), `rerun_manager.py` (track failures), `quality_report.py`, `finmind.py`（FinMind 共用取數）

### CI/CD Pipeline (GitHub Actions)

Three-stage reusable workflow (`.github/workflows/_reusable-data-job.yml`):
1. **Setup** — Determine batch matrix（`batch_count`，預設 4；全市場抓取的財報兩支設 1）
2. **Run** — parallel batches, each with a dedicated FinMind API token
3. **Merge** — Combine artifacts, validate JSON, commit, trigger rerun if failures remain

**財報檔的合併**：六個 workflow 都推 `company-financials/`，推送前是 `git pull --rebase -X ours`。
`.gitattributes` 把這些檔導到 `finance_tools/scripts/json_merge_driver.py`（JSON 結構三方合併），
**每個 workflow 還要自己 `git config merge.company-json.driver ...`**（config 不隨 repo 走），
漏了就退回逐行合併：可能拼出壞 JSON，或讓 `-X ours` 把這次寫的資料整段丟掉（2026-09-11 實測重現）。
新增會推財報檔的 workflow 時，`test_json_merge_driver.py` 會擋。

**Rerun mechanism**: Workflows self-chain via `gh workflow run` up to `MAX_RERUN_ROUNDS=4` times with a 65-minute delay (API quota reset window). Permanent failures (where failure count doesn't decrease) are written to `permanent_failures_<type>.txt` and excluded from future retries.

**Schedules**: read `cron/wrangler.toml`, `cron/src/index.ts` and the dispatched workflows. Previous timetable prose here was stale; it is not an operational authority. Deployed Worker versions / enabled schedules require production verification; do not deploy to verify this file.

### API Token Management

Four FinMind API tokens stored in `FINMIND_API_TOKENS` (comma-separated secret). Each CI batch uses a distinct token to maximize throughput. Token index = batch number - 1.

### Web Crawlers (Web_Crawler/)

- **mops_scraper.py** — HTTP-based MOPS (公開資訊觀測站) crawler
- **cloudflare_d1_client.py** — Writes MOPS announcements to Cloudflare D1

MOPS announcements go to Cloudflare D1; financial data goes to JSON files committed to the repo.
個股新聞不在本 repo：由 stock_map 的 `/api/cron/news-ingest` 從 FinMind 匯入（2026-09-30 起取代經濟日報爬蟲）。

### Key Data Files

- `src/data/layer3/companies/companies-all.json` — Stock code ↔ company name lookup (synced from `stock_map`)
- `src/data/layer3/company-topics/index.json` — Stock code → topic IDs (synced from `stock_map`)
- `src/data/layer3/company-financials/{code}.json` — Per-company financial data (~2,300+ files)
  - `insiderHoldingsRecent` / `insiderHoldingsHistory` — 內部人持股（董監、經理人、大股東）。
    **明細只留當期、歷史只留兩組合計**，與 `shareholderDataRecent` / `shareholderDataHistory` 同一個拆法：
    一家最多 250 人，每期都留明細會讓檔案幾個月就翻倍。
    對外顯示的質押比用 `boardTotals`（只算董監事本人）而不是 `totals`（全體內部人）——
    市場慣稱的「董監持股質押比」不含經理人與大股東，用錯會跟其他網站對不起來。
- `src/data/layer3/company-financials-archive/{year}/{code}.json.gz` — 日期型歷史（三大法人、融資融券、借券、大戶）
  超過「當年＋前一年」的部分。**是搬不是刪**；按整年切，某一年封存後就不再變動（git 只存一次）。
  gzip 壓縮比約 13x。App 不讀，是保存不是服務。
- `rerun_queue_<type>.txt` — Failed companies pending retry (committed)
- `permanent_failures_<type>.txt` — Companies with unrecoverable failures (committed)

### Config Constants (finance_tools/config.py)

- `MAX_RETRIES=3` — Per-API-call retry limit
- `MAX_RERUN_ROUNDS=4` — Max CI self-chain reruns