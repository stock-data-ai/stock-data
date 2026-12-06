"""
Finance Tools - Unified Command Line Interface (CLI)

Usage:
  uv run finance_tools/cli.py [COMMAND] [OPTIONS]

Commands:
  update-marketcap-inst - 每日更新：市值估值 + 三大法人（皆為 TWSE/TPEx 批次）。
  financials-update     - 財務報表更新：損益表、月營收。
  update-revenue        - 僅更新月營收。
  revenue-monthly       - 月營收排程入口：1～13 號收集公布、15～20 號月中核對（依日期自動判斷）。
  update-revenue-announcements - 收集：比對觀測站彙總表，記下公布日並補進財報檔。
  verify-revenue-announcements - 核對：用證交所／櫃買開放資料核對月營收並寄信。
  import-historical-dividends - 【一次性】從 CSV 匯入 2021–2024 歷史股利。
  update-dividends      - 【定期】從 MOPS 更新 2025+ 股利。
  update-etf-dividends  - 【定期】從 FinMind 更新 ETF 配息紀錄。
  update-balance-sheet  - 【定期】更新資產負債表 + 現金流量表（ROE/ROA/比率/OCF/FCF）。
  fetch-shareholder-data- 擷取 TDCC 股東分配資料。
  update-company-info   - 更新上市公司基本資訊。
  update-margin         - 更新融資融券資料。
  update-lending        - 更新借券賣出餘額資料。
  check-quality         - 檢查資料品質。
  compute-big-holders   - 計算大戶加碼排行並輸出 weekly_big_holders.json。
  prune-financials      - 刪掉已不在 companies-all.json 名單上的財報檔（下市清除）。
  archive-history       - 把舊年度的三大法人／大戶明細搬進 archive，主檔只留當年＋前一年。
  update-market-events  - 市場事件（內部人申報、停券、暫停交易與股東會、經營權異動、除權息），早晚兩班。
  update-margin-snapshot - 融資快照（證交所／櫃買開放資料），給 stock_map 融資維持率。
  update-company-roster - 名冊快照（上市／上櫃／興櫃公司基本資料 CSV），給 stock_map 名冊與英文名。

Common Options:
  --code CODE           - 處理單一公司（股票代碼）。
  --topic TOPIC         - 處理特定主題的所有公司。
  --limit LIMIT         - 限制處理公司數（測試用）。
  --batch N/M           - 批次處理，例如 2/4。
  --force               - 強制更新（忽略今日已更新檢查）。
  --rerun               - 從失敗佇列重新執行。
"""
from dotenv import load_dotenv
load_dotenv() # take environment variables from .env.

import argparse
import logging
import sys
import os

# Add the project root to sys.path to allow absolute imports of finance_tools
current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

# Configure logging globally
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

# Import the run functions from the newly created task modules
from finance_tools.orchestration.financials_update import run_financials_update
from finance_tools.orchestration.marketcap_inst_update import run_update_marketcap_inst
from finance_tools.domains.dividends.tasks import run_import_historical_dividends, run_update_mops_dividends
from finance_tools.domains.dividends.finmind_backfill import run_backfill_finmind_dividends
from finance_tools.domains.dividends.etf_dividends import run_update_etf_dividends
from finance_tools.domains.revenue.tasks import run_update_revenue
from finance_tools.domains.revenue_announcements.tasks import (
    run_revenue_monthly, run_update_revenue_announcements, run_verify_revenue_announcements,
)
from finance_tools.domains.balance_sheet.tasks import run_update_balance_sheet
from finance_tools.orchestration.check_quality import run_check_quality
from finance_tools.domains.shareholder.tasks import run_fetch_shareholder_data
from finance_tools.domains.insider.tasks import run_update_insider_holdings
from finance_tools.domains.margin_trading.tasks import run_update_margin_trading
from finance_tools.domains.securities_lending.tasks import run_update_securities_lending
from finance_tools.domains.institutional_investors.shares_backfill import run_backfill_foreign_shares
from finance_tools.domains.market_sentiment.tasks import (
    run_update_margin_history,
    run_update_market_sentiment,
)
from finance_tools.scripts.compute_weekly_big_holders import run as run_compute_big_holders
from finance_tools.scripts.prune_financials import run as run_prune_financials
from finance_tools.scripts.archive_historical_data import main as run_archive_history
from finance_tools.scripts.generate_chip_topic import run as run_generate_chip_topic
from finance_tools.scripts.generate_disposition_forecast import run as run_generate_disposition_forecast
from finance_tools.market_events.run import run as run_market_events
from finance_tools.domains.margin_open_data.tasks import run_update_margin_snapshot
from finance_tools.domains.company_roster.tasks import run_update_company_roster

def add_common_arguments(parser, include_force=False, include_rerun=False):
    """Adds common filtering arguments to a subparser."""
    parser.add_argument("--code", type=str, help="依股票代碼處理單一公司。")
    parser.add_argument("--topic", type=str, help="處理特定主題中的所有公司。")
    parser.add_argument("--limit", type=int, help="限制要處理的公司數量。")
    parser.add_argument("--batch", type=str, help="批次 N/M：處理 M 個總批次中的第 N 批 (例如 2/4)。")
    if include_force:
        parser.add_argument("--force", action="store_true", help="強制更新現有檔案。")
    if include_rerun:
        parser.add_argument("--rerun", action="store_true", help="從佇列中重新執行失敗的公司。")

def main():
    """Main function: Parses arguments and dispatches to the correct task."""
    parser = argparse.ArgumentParser(
        description="財經工具 CLI",
        formatter_class=argparse.RawTextHelpFormatter
    )
    
    subparsers = parser.add_subparsers(dest="command", required=True, help="可用的指令")

    # --- 'update-marketcap-inst' command ---
    parser_daily = subparsers.add_parser("update-marketcap-inst", help="每日更新：市值估值 + 三大法人（皆為 TWSE/TPEx 批次），單次 load/save。")
    add_common_arguments(parser_daily, include_force=True, include_rerun=True)
    parser_daily.add_argument("--date", type=str, help="指定日期 (YYYYMMDD 或 YYYY-MM-DD)，預設為今天。")
    parser_daily.set_defaults(func=run_update_marketcap_inst)

    # --- 'financials-update' command ---
    parser_full = subparsers.add_parser("financials-update", help="更新損益表、月營收。")
    add_common_arguments(parser_full, include_force=True, include_rerun=True)
    parser_full.set_defaults(func=run_financials_update)

    # --- 'import-historical-dividends' command (one-time) ---
    parser_hist_div = subparsers.add_parser("import-historical-dividends", help="【一次性】從 CSV 匯入 2021–2025 年度合計股利（涵蓋所有 CSV 公司）。")
    parser_hist_div.set_defaults(func=run_import_historical_dividends)

    # --- 'update-dividends' command (ongoing via GitHub Actions) ---
    parser_mops_div = subparsers.add_parser("update-dividends", help="【定期】從 MOPS 抓取 2025+ 股利並 merge 至 JSON。")
    parser_mops_div.set_defaults(func=run_update_mops_dividends)

    # --- 'update-etf-dividends' command (ongoing via GitHub Actions, 週六股利班) ---
    parser_etf_div = subparsers.add_parser("update-etf-dividends", help="【定期】從 FinMind 除權息結果更新 ETF 配息紀錄（src/data/etf/dividends/）。")
    parser_etf_div.add_argument("--code", type=str, help="只處理這一檔 ETF。")
    parser_etf_div.add_argument("--limit", type=int, help="只處理前 N 檔（測試用）。")
    parser_etf_div.set_defaults(func=run_update_etf_dividends)

    # --- 'backfill-dividends' command (one-time) ---
    parser_backfill = subparsers.add_parser("backfill-dividends", help="【一次性】從 FinMind 補齊季配/半年配公司 2021-2025 每期明細，取代 CSV 年度合計。")
    parser_backfill.set_defaults(func=run_backfill_finmind_dividends)

    # --- 'update-balance-sheet' command ---
    parser_bs = subparsers.add_parser("update-balance-sheet", help="【定期】從 FinMind 抓取資產負債表 + 現金流量表，計算 ROE/ROA/流動比率/負債比率/OCF/FCF。")
    add_common_arguments(parser_bs, include_force=True, include_rerun=True)
    parser_bs.set_defaults(func=run_update_balance_sheet)

    # --- 'update-revenue' command ---
    parser_revenue = subparsers.add_parser("update-revenue", help="僅更新月營收資料。")
    add_common_arguments(parser_revenue, include_force=True, include_rerun=True)
    parser_revenue.set_defaults(func=run_update_revenue)

    # --- 月營收公布日（行事曆）與財報檔月營收 ---
    parser_rev_monthly = subparsers.add_parser(
        "revenue-monthly", help="排程入口：1～13 號收集公布、15～20 號月中核對，依日期自動判斷。")
    parser_rev_monthly.set_defaults(func=run_revenue_monthly)
    parser_rev_ann = subparsers.add_parser(
        "update-revenue-announcements", help="比對觀測站月營收彙總表，記下當月新公布的公司與公布日。")
    parser_rev_ann.set_defaults(func=run_update_revenue_announcements)
    parser_rev_verify = subparsers.add_parser(
        "verify-revenue-announcements", help="用證交所／櫃買開放資料核對上個月的月營收公布紀錄，寄結果信。")
    parser_rev_verify.set_defaults(func=run_verify_revenue_announcements)
    
    # --- 'check-quality' command ---
    parser_quality = subparsers.add_parser("check-quality", help="檢查資料品質並產生失敗佇列。")
    parser_quality.set_defaults(func=run_check_quality)

    # --- 'fetch-shareholder-data' command ---
    parser_shareholder = subparsers.add_parser("fetch-shareholder-data", help="擷取 TDCC 股東分配資料。")
    add_common_arguments(parser_shareholder, include_force=True, include_rerun=True)
    parser_shareholder.set_defaults(func=run_fetch_shareholder_data)

    # --- 'update-insider-holdings' command ---
    # 與 fetch-shareholder-data 同型：一次拿全市場、再逐家併進 company-financials。
    # 資料是**月頻**，但排程照樣每天跑——端點只回最新一期，用「內容沒變就不會有 diff」
    # 判斷有沒有換月，比自己算月初日期可靠（新一期上架的日子每月不同）。
    parser_insider = subparsers.add_parser("update-insider-holdings", help="更新內部人持股餘額（董監、經理人、大股東）。")
    add_common_arguments(parser_insider, include_force=True)
    parser_insider.set_defaults(func=run_update_insider_holdings)

    # --- 'update-margin' command ---
    parser_margin = subparsers.add_parser("update-margin", help="更新融資融券資料。")
    add_common_arguments(parser_margin, include_force=True)
    parser_margin.add_argument("--date", type=str, help="指定單日 (YYYYMMDD 或 YYYY-MM-DD)。")
    parser_margin.add_argument("--backfill-from", type=str, dest="backfill_from", help="補齊歷史：從此日起到昨天 (YYYYMMDD 或 YYYY-MM-DD)。")
    parser_margin.set_defaults(func=run_update_margin_trading)

    # --- 'update-lending' command ---
    # 獨立成一個指令、但與 update-margin 排在同一個 workflow（平日融資券資料到齊時那班）：
    # 兩支 FinMind 資料集的發布時點相同、也都寫進 company-financials，沒有理由拆成兩班。
    # 指令分開是為了失敗歸因與各自補歷史——兩者單位不同（融資融券是張、借券餘額是股），
    # 混在同一個任務裡遲早會有人換算錯。
    parser_lending = subparsers.add_parser("update-lending", help="更新借券賣出餘額資料。")
    add_common_arguments(parser_lending, include_force=True)
    parser_lending.add_argument("--date", type=str, help="指定單日 (YYYYMMDD 或 YYYY-MM-DD)。")
    parser_lending.add_argument("--backfill-from", type=str, dest="backfill_from", help="補齊歷史：從此日起到昨天 (YYYYMMDD 或 YYYY-MM-DD)。")
    parser_lending.set_defaults(func=run_update_securities_lending)

    # --- 'backfill-foreign-shares' command（一次性） ---
    parser_fs = subparsers.add_parser("backfill-foreign-shares", help="【一次性】回補外資持股張數。")
    add_common_arguments(parser_fs)
    parser_fs.add_argument("--backfill-from", type=str, dest="backfill_from", required=True, help="從此日起 (YYYYMMDD)。")
    parser_fs.set_defaults(func=run_backfill_foreign_shares)

    # --- 'update-market-sentiment' command ---
    parser_sentiment = subparsers.add_parser(
        "update-market-sentiment",
        help="更新整體市場情緒：三大法人買賣超 + 融資融券加總。",
    )
    parser_sentiment.add_argument("--date", type=str, help="指定日期 (YYYYMMDD)。")
    parser_sentiment.set_defaults(func=run_update_market_sentiment)

    # --- 'update-margin-history' command ---
    parser_margin_history = subparsers.add_parser(
        "update-margin-history",
        help="重建融資水位／三大法人長序列（回補／修復用；平時由 update-market-sentiment 自動帶）。",
    )
    parser_margin_history.set_defaults(func=run_update_margin_history)

    # --- 'compute-big-holders' command ---
    parser_big_holders = subparsers.add_parser(
        "compute-big-holders",
        help="從 TDCC 股權分散表計算大戶加碼排行，輸出 weekly_big_holders.json。",
    )
    parser_big_holders.set_defaults(func=lambda args: run_compute_big_holders())

    # --- 'prune-financials' command ---
    parser_prune = subparsers.add_parser(
        "prune-financials",
        help="刪掉已不在 companies-all.json 名單上的財報檔（下市／終止興櫃／併購完成）。排程每天跑一次。",
    )
    parser_prune.add_argument("--dry-run", action="store_true", help="只列出會刪哪些，不真的刪。")
    parser_prune.set_defaults(func=lambda args: run_prune_financials(dry_run=args.dry_run))

    # --- 'archive-history' command ---
    parser_archive = subparsers.add_parser(
        "archive-history",
        help="把舊年度的三大法人／大戶明細搬進 company-financials-archive（gzip），主檔只留當年＋前一年。冪等。",
    )
    parser_archive.add_argument("--dry-run", action="store_true", help="只統計會搬哪些，不寫任何檔。")
    parser_archive.add_argument("--limit", type=int, default=None, help="只處理前 N 家（測試用）。")
    parser_archive.set_defaults(
        func=lambda args: sys.exit(run_archive_history(dry_run=args.dry_run, limit=args.limit))
    )

    # --- 'generate-chip-topic' command ---
    parser_chip = subparsers.add_parser(
        "generate-chip-topic",
        help="聚合三大法人 + 大股東持股訊號，輸出 chip-topic.json 並推送至 stock_map。",
    )
    parser_chip.add_argument("--dry-run", action="store_true", help="產出至 /tmp 但不推送至 stock_map。")
    parser_chip.set_defaults(func=lambda args: run_generate_chip_topic(dry_run=args.dry_run))

    # --- 'generate-disposition-forecast' command ---
    parser_disp = subparsers.add_parser(
        "generate-disposition-forecast",
        help="處置股預警：回測近30日+摺算狀態機，輸出 disposition-forecast.json 並推送至 stock_map。",
    )
    parser_disp.add_argument("--dry-run", action="store_true", help="產出至 /tmp 但不推送至 stock_map。")
    parser_disp.set_defaults(func=lambda args: run_generate_disposition_forecast(dry_run=args.dry_run))

    # --- 'update-market-events' command ---
    parser_events = subparsers.add_parser(
        "update-market-events",
        help="台股市場事件：內部人申報、停券、暫停交易與股東會、經營權異動、除權息（依台北時間分早晚班）。",
    )
    parser_events.add_argument("--dry-run", action="store_true", help="只印結果，不寫檔。")
    parser_events.add_argument("--only", nargs="+", metavar="NAME",
                               help="只跑這幾項（insider-transfers short-cover-events corporate-events control-changes exright-calendar）。")
    parser_events.add_argument("--refetch-rss", action="store_true", help="股東會 RSS 的公告全文全部重抓（改了解析規則時用）。")
    parser_events.add_argument("--force", action="store_true", help="除權息：未來筆數驟減的體檢擋下時手動放行。")
    parser_events.set_defaults(func=lambda args: sys.exit(run_market_events(args)))

    # --- 'update-margin-snapshot' command ---
    parser_msnap = subparsers.add_parser(
        "update-margin-snapshot",
        help="融資快照：證交所／櫃買個股融資＋上櫃月平均（開放資料）→ margin-open-data.json，給 stock_map 融資維持率。",
    )
    parser_msnap.add_argument("--dry-run", action="store_true", help="只印結果，不寫檔。")
    parser_msnap.set_defaults(func=lambda args: sys.exit(run_update_margin_snapshot(args)))

    # --- 'update-company-roster' command ---
    parser_roster = subparsers.add_parser(
        "update-company-roster",
        help="名冊快照：上市／上櫃／興櫃公司基本資料 CSV 原樣存進 src/data/market/tw-company-roster/，給 stock_map 名冊。",
    )
    parser_roster.add_argument("--dry-run", action="store_true", help="只印結果，不寫檔。")
    parser_roster.set_defaults(func=lambda args: sys.exit(run_update_company_roster(args)))

    args = parser.parse_args()
    
    # Execute the function assigned to the command
    if hasattr(args, 'func'):
        args.func(args)
    else:
        parser.print_help()

if __name__ == "__main__":
    main()
