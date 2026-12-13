# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
#   "pandas",
#   "beautifulsoup4",  # unused, kept for compatibility
#   "lxml",
#   "openpyxl",
# ]
# ///
"""
fetch_active_etf_fuhwa.py

從復華投信官網爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。

策略：HTML 取最新日期與 Excel 連結 → Excel API 取完整持股（非前10筆）。
      指定日期時直接組 Excel API URL，不需過 HTML。

支援 ETF：
  00991A (fundId=ETF23) 復華台灣未來50主動式ETF基金
  00998A (fundId=ETF24) 復華全球金融股息主動式ETF基金
  00409A (fundId=ETF26) 復華全球未來50主動式ETF基金

被動式（fetch_passive，由 run_passive_etf.py 呼叫，不寫檔）：PASSIVE_ETFS 列的台股、海外股、債券、
  槓桿／反向型。同一份 Excel：表頭前有「日期: YYYY/MM/DD」（持股日），股票表（表頭「證券代號」）
  或債券表（「證券代碼」＝ISIN、「面額」）後接期貨表（表頭「期貨代號」，代號 WTX202612 → foreignCode 202612WTX）。
  債券型的 Excel 日期是申購買回清單日，持股日往前一個交易日（_PCF_DATED）。

用法：
    uv run etf_Crawler/fetch_active_etf_fuhwa.py                       # 更新全部（最新）
    uv run etf_Crawler/fetch_active_etf_fuhwa.py 00991A                # 更新指定（最新）
    uv run etf_Crawler/fetch_active_etf_fuhwa.py --date 2026-04-28     # 指定日期
    uv run etf_Crawler/fetch_active_etf_fuhwa.py --backfill 7          # 補過去 N 天
    uv run etf_Crawler/fetch_active_etf_fuhwa.py 00998A --backfill 7   # 指定 ETF 補歷史
"""

import io
import json
import re
import sys
import time
from datetime import timedelta
from etf_utils import classify_holding_code, create_session, prev_trading_day, write_github_output, write_holdings_update
from etf_utils import clean_holding_name, futures_holding, parse_number, pcf_to_holdings_date
from finance_tools.core.timezone import taipei_today  # noqa: E402
from finance_tools.core.trading_day import is_tw_trading_day  # noqa: E402
from pathlib import Path
from typing import List, Optional, Tuple

try:
    import requests
    import pandas as pd
    from bs4 import BeautifulSoup
except ImportError:
    print("缺少依賴，請先執行：uv add requests pandas beautifulsoup4 lxml openpyxl")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

FUHWA_ACTIVE_ETFS = {
    "00991A": "ETF23",  # 復華台灣未來50主動式ETF基金
    "00998A": "ETF24",  # 復華全球金融股息主動式ETF基金
    "00409A": "ETF26",  # 復華全球未來50主動式ETF基金
}

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號（完整對照見 https://www.fhtrust.com.tw/ETF/etf_list，
# /ETF/ 首頁只列熱門卡片）
PASSIVE_ETFS = {
    "00731": "ETF08",   # 復華富時台灣高股息低波動
    "00929": "ETF21",   # 復華台灣科技優息
    "006207": "ETF01",  # 復華滬深（陸股＋A50 期貨）
    "00650L": "ETF03",  # 復華香港正2（恆指期貨）
    "00651R": "ETF04",  # 復華香港反1（恆指期貨空單）
    "00710B": "ETF05",  # 復華彭博非投等債
    "00711B": "ETF06",  # 復華彭博新興債
    "00712": "ETF07",   # 復華富時不動產（美股 REITs）
    "00877": "ETF19",   # 復華中國5G
    "00924": "ETF20",   # 復華S&P500成長
    "00949": "ETF22",   # 復華日本龍頭
}

# 持股標海外收盤日的被動式（比台股晚一個交易日）：run_passive_etf.py 據此把應有日期往前一天。
PASSIVE_LAGGED = {"00710B", "00711B", "00712", "00924"}
# 其中債券型的 Excel「日期」是申購買回清單日，比 CMoney 舊資料的持股日晚一個交易日
# （2026-12-04 的 Excel＝CMoney 12-03 的面額，逐筆相同），要往回換算；
# 股票型（00712、00924）的 Excel 日期本身就與 CMoney 相同（12-03 的 Excel＝CMoney 12-03），不換算。
_PCF_DATED = {"00710B", "00711B"}

BASE_URL = "https://www.fhtrust.com.tw/ETF/etf_detail/{fund_id}"
EXCEL_URL = "https://www.fhtrust.com.tw/api/assetsExcel/{fund_id}/{date_compact}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
}

session = create_session()

def _parse_excel(content: bytes) -> List[dict]:
    """從 Excel bytes 解析持股清單（跳過頁首、期貨段）。"""
    df_raw = pd.read_excel(io.BytesIO(content), header=None)

    header_row = None
    for i, row in df_raw.iterrows():
        if any(str(v).strip() == '證券代號' for v in row):
            header_row = i
            break

    if header_row is None:
        return []

    df_raw.columns = [str(v).strip() for v in df_raw.iloc[header_row]]
    df_stocks = df_raw.iloc[header_row + 1:].reset_index(drop=True)

    holdings = []
    for _, row in df_stocks.iterrows():
        code_raw = str(row.get('證券代號', '')).strip()
        name = str(row.get('證券名稱', '')).strip()
        weight = parse_number(row.get('權重(%)'))
        shares = parse_number(row.get('股數'))

        if not name or name in ('nan', '期貨名稱'):
            break

        if weight is None:
            continue
        weight = round(weight, 2)
        if weight <= 0:
            continue

        shares = int(shares) if shares is not None else None  # 空格（NaN）由 parse_number 回 None

        entry: dict = {"name": name, "weight": weight, "shares": shares}
        tw_code, foreign_code = classify_holding_code(code_raw, entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code  # 海外個股，如 "PLTR US"

        holdings.append(entry)

    return holdings


LOOKBACK_TRADING_DAYS = 5


def fetch_holdings(etf_code: str, fund_id: str, search_date: Optional[str] = None) -> Tuple[List[dict], Optional[str]]:
    """
    回傳 (holdings, tran_date_str)。
    search_date: "YYYY-MM-DD" 或 None（取最近一個有資料的交易日）。

    不指定日期時從台北今天往回找最多 LOOKBACK_TRADING_DAYS 個交易日。
    海外型（00998A）官網晚一天才發布，以前只查今天，永遠是空檔，整檔停在 CMoney 的舊資料。
    """
    if not search_date:
        d = taipei_today().isoformat()
        for _ in range(LOOKBACK_TRADING_DAYS + 1):
            holdings, tran_date = fetch_holdings(etf_code, fund_id, search_date=d)
            if holdings:
                return holdings, tran_date
            d = prev_trading_day(d)
        return [], None
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            date_compact = search_date.replace('-', '')
            tran_date = search_date
            print(f"  查詢日期: {tran_date}")

            excel_url = EXCEL_URL.format(fund_id=fund_id, date_compact=date_compact)
            print(f"  下載 {excel_url}")
            xresp = session.get(excel_url, headers=HEADERS, timeout=45)
            xresp.raise_for_status()

            if len(xresp.content) < 100:
                print(f"  [SKIP] {tran_date} 無資料（可能為假日）")
                return [], None

            holdings = _parse_excel(xresp.content)
            if not holdings:
                print(f"  [ERROR] Excel 中找不到持股表頭（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            print(f"  找到 {len(holdings)} 筆持股")
            return holdings, tran_date

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None


# ─── 被動式 ────────────────────────────────────────────────────────────────────

REQUEST_GAP_SEC = 1.5
_EXCEL_DATE_RE = re.compile(r"日期[:：]\s*(\d{4})/(\d{1,2})/(\d{1,2})")
_FUHWA_FUTURES_RE = re.compile(r"^([A-Z]+)(\d{6})$")   # WTX202612
_FACE_CCY_RE = re.compile(r"^\([A-Z]{3}\)")             # 債券面額「(USD)1,500,000」的幣別
_PASSIVE_HEADERS = ("證券代號", "證券代碼", "期貨代號")


def _parse_excel_passive(etf_code: str, content: bytes) -> Tuple[List[dict], Optional[str]]:
    """被動式：股票表（證券代號／股數）、債券表（證券代碼／面額）、期貨表都收，日期取 Excel 表頭前的「日期:」。

    債券的代碼是 ISIN（USU4434TAH42），放 foreignCode；面額放 shares。
    """
    df = pd.read_excel(io.BytesIO(content), header=None, dtype=str)
    holdings: List[dict] = []
    holdings_date, header = None, None
    for _, row in df.iterrows():
        cells = [str(v).strip() for v in row]
        filled = [c for c in cells if c and c != "nan"]
        if not filled:
            header = None
            continue
        m = _EXCEL_DATE_RE.match(filled[0])
        if m:
            holdings_date = f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}"
            continue
        if filled[0] in _PASSIVE_HEADERS:
            header = cells
            continue
        if not header:
            continue
        rec = dict(zip(header, cells))
        weight = parse_number(rec.get("權重(%)"))
        if weight is None or round(abs(weight), 2) <= 0:
            continue
        if header[0] == "期貨代號":
            fm = _FUHWA_FUTURES_RE.match(rec.get("期貨代號", ""))
            h = futures_holding(etf_code, rec.get("期貨名稱"), weight, parse_number(rec.get("口數")),
                                f"{fm[2]}{fm[1]}" if fm else rec.get("期貨代號", ""))
            if h:
                holdings.append(h)
            continue
        shares = parse_number(rec["股數"] if "股數" in rec else _FACE_CCY_RE.sub("", rec.get("面額", "")))
        entry: dict = {"name": clean_holding_name(rec.get("證券名稱")), "weight": round(weight, 2),
                       "shares": int(round(shares)) if shares is not None else None}
        tw_code, foreign_code = classify_holding_code(rec.get("證券代號") or rec.get("證券代碼"), entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code
        holdings.append(entry)
    return holdings, holdings_date


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。

    從台北今天（非交易日則前一交易日）往回找最多 LOOKBACK_TRADING_DAYS 個交易日，取第一份有資料的 Excel。
    官網維護時 Excel 網址回 HTML 公告頁（2026-12-12～13），直接回報，不再當 Excel 解析。
    """
    fund_id = PASSIVE_ETFS.get(etf_code)
    if not fund_id:
        print(f"  [ERROR] 不支援的被動式 ETF：{etf_code}")
        return [], None
    d = taipei_today().isoformat()
    if not is_tw_trading_day(d):
        d = prev_trading_day(d)
    for i in range(LOOKBACK_TRADING_DAYS + 1):
        if i:
            time.sleep(REQUEST_GAP_SEC)
        url = EXCEL_URL.format(fund_id=fund_id, date_compact=d.replace("-", ""))
        try:
            resp = session.get(url, headers=HEADERS, timeout=45)
            resp.raise_for_status()
        except Exception as e:
            print(f"  [ERROR] {etf_code} 下載失敗：{e}")
            return [], None
        if len(resp.content) >= 100:
            if "html" in resp.headers.get("Content-Type", "").lower():
                print(f"  [ERROR] {etf_code} 官網回傳網頁而不是 Excel（可能維護中）：{url}")
                return [], None
            holdings, holdings_date = _parse_excel_passive(etf_code, resp.content)
            if not holdings:
                print(f"  [ERROR] {etf_code} {d} Excel 解析不到持股")
                return [], None
            holdings_date = holdings_date or d
            if etf_code in _PCF_DATED:
                holdings_date = pcf_to_holdings_date(holdings_date)
            return holdings, holdings_date
        d = prev_trading_day(d)
    print(f"  [WARN] {etf_code} 近 {LOOKBACK_TRADING_DAYS} 個交易日都沒有 Excel")
    return [], None


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str],
                    history_only: bool = False) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
        has_foreign_code=True,
        history_only=history_only,
    )



def run_backfill(targets: list, days: int) -> None:
    today = taipei_today()
    dates = [
        (today - timedelta(days=i)).isoformat()
        for i in range(days, 0, -1)
    ]
    print(f"\n補歷史模式：過去 {days} 天（{dates[0]} ～ {dates[-1]}）")

    for etf_code in targets:
        fund_id = FUHWA_ACTIVE_ETFS[etf_code]
        print(f"\n【{etf_code}】")
        json_path = ETF_DATA_DIR / f"{etf_code}.json"
        if not json_path.exists():
            print(f"  [WARN] 找不到 {json_path.name}，跳過")
            continue

        with open(json_path, encoding="utf-8") as f:
            existing = json.load(f)
        existing_dates = set(existing.get("holdingsHistory", {}).keys())

        filled, skipped = 0, 0
        for d in dates:
            if d in existing_dates:
                print(f"  {d} — 已有資料，跳過")
                skipped += 1
                continue

            holdings, tran_date = fetch_holdings(etf_code, fund_id, search_date=d)
            if holdings:
                update_etf_json(etf_code, holdings, tran_date, history_only=True)
                filled += 1
            time.sleep(0.5)

        print(f"  補完：{filled} 天新增，{skipped} 天已存在")


def _parse_args():
    args = sys.argv[1:]
    search_date = None
    backfill_days = None
    etf_codes = []

    i = 0
    while i < len(args):
        if args[i] == "--date" and i + 1 < len(args):
            search_date = args[i + 1]
            i += 2
        elif args[i] == "--backfill" and i + 1 < len(args):
            try:
                backfill_days = int(args[i + 1])
            except ValueError:
                print(f"[ERROR] --backfill 需要整數，收到：{args[i+1]}")
                sys.exit(1)
            i += 2
        elif args[i].startswith("--"):
            print(f"[ERROR] 未知選項：{args[i]}")
            sys.exit(1)
        else:
            etf_codes.append(args[i])
            i += 1

    targets = etf_codes if etf_codes else list(FUHWA_ACTIVE_ETFS.keys())
    unknown = [t for t in targets if t not in FUHWA_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(FUHWA_ACTIVE_ETFS)}")
        sys.exit(1)

    return targets, search_date, backfill_days


def main():
    targets, search_date, backfill_days = _parse_args()

    if backfill_days is not None:
        run_backfill(targets, backfill_days)
        return

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        fund_id = FUHWA_ACTIVE_ETFS[etf_code]
        print(f"\n[{i+1}/{len(targets)}] {etf_code}")
        holdings, tran_date = fetch_holdings(etf_code, fund_id, search_date=search_date)
        if holdings:
            result = update_etf_json(etf_code, holdings, tran_date)
            if result is True:
                success += 1
                results[etf_code] = ("updated", tran_date or "")
            elif result == "unchanged":
                unchanged += 1
                results[etf_code] = ("unchanged", tran_date or "")
            else:
                failed.append(etf_code)
                results[etf_code] = ("failed", "")
        else:
            failed.append(etf_code)
            results[etf_code] = ("failed", "")

        if i < len(targets) - 1:
            time.sleep(1)

    write_github_output(results)
    print(f"\n復華投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
