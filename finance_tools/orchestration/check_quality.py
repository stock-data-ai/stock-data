import os
import logging
import json
import urllib.request
import finance_tools.config as config
from finance_tools.domains.company_roster.fetcher import SOURCES as ROSTER_SOURCES, fetch_rows as fetch_roster
from finance_tools.utils.rerun_manager import RerunManager
from finance_tools.core.tw_codes import is_tw_stock

logger = logging.getLogger(__name__)



def _report_delisted(output_dir):
    """列出「財報檔還在、但代號已不在官方三份名單上」的公司。

    只報告不刪檔：下市股的歷史資料可能還有人持有、還有引用，該不該清是人的判斷。
    任何一份名單抓失敗就整個跳過——名單不完整會把整批活著的公司誤判成下市。

    2026-09-06 首次執行抓到 18 個，其中 12 個的 `companyName` 已退化成代號本身
    （2867 三商壽、3454 晶睿、5371 中強光電、6806 森崴能源等）。
    """
    # 官方現存名單三份（上市／上櫃／興櫃），抓取只有 domains/company_roster 一個入口
    live = set()
    for board, _ in ROSTER_SOURCES:
        try:
            rows = fetch_roster(board)
        except Exception as e:
            logger.warning(f"下市殘留檢查：{board} 名單抓取失敗（{e}），本次跳過")
            return
        live.update(r["公司代號"] for r in rows if r["公司代號"])

    orphans = []
    for filename in sorted(os.listdir(output_dir)):
        if not filename.endswith(".json"):
            continue
        code = filename[:-5]
        # 只查台股個股：ETF 與外國股另有規則，不在這三份名單裡是正常的
        if not is_tw_stock(code) or code in live:
            continue
        try:
            with open(os.path.join(output_dir, filename), encoding="utf-8") as f:
                name = json.load(f).get("companyName") or ""
        except Exception:
            name = ""
        orphans.append((code, name))

    if not orphans:
        logger.info("下市殘留檢查：無殘留")
        return
    logger.warning(f"下市殘留：{len(orphans)} 個財報檔的代號已不在官方名單上（只報告、不刪檔）")
    for code, name in orphans:
        logger.warning(f"  - {code} {name}")

def run_check_quality(args):
    """
    處理數據品質檢查任務
    - 檢查 company-financials 目錄下的所有 JSON 檔案。
    - 找出 dataQuality 為 "low" 的公司。
    - 將這些公司的代碼寫入 rerun queue 以便後續處理。
    """
    OUTPUT_DIR = str(config.COMPANY_FINANCIALS_DIR)

    rerun_mgr = RerunManager("quality")

    logger.info("Checking data quality...")
    low_quality_companies = []

    if not os.path.exists(OUTPUT_DIR):
        logger.error(f"Output directory not found: {OUTPUT_DIR}")
        return

    _report_delisted(OUTPUT_DIR)

    for filename in os.listdir(OUTPUT_DIR):
        if filename.endswith(".json"):
            file_path = os.path.join(OUTPUT_DIR, filename)
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data.get("dataQuality") == "low":
                        low_quality_companies.append({
                            "code": data.get("companyCode"),
                            "name": data.get("companyName"),
                            "file": filename
                        })
            except Exception as e:
                logger.error(f"Error reading {filename}: {e}")

    if low_quality_companies:
        logger.warning("Companies with low data quality:")
        codes_to_rerun = []
        for company in low_quality_companies:
            logger.warning(f"- {company['code']} {company['name']} (File: {company['file']})")
            if company['code']:
                codes_to_rerun.append(company['code'])

        rerun_mgr.save(codes_to_rerun)
        logger.warning(f"\nFound {len(codes_to_rerun)} companies with issues. Their codes have been saved to '{rerun_mgr.file_path}' for the rerun process.")

    else:
        logger.info("All processed companies have high data quality.")
        rerun_mgr.clear()
