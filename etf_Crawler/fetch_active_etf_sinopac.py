#!/usr/bin/env python3
"""
永豐投信主動型 ETF 持股爬蟲
另有被動式入口 fetch_passive()（PASSIVE_ETFS，由 run_passive_etf.py 呼叫）。

支援 ETF：
  主動式 00410A  主動永豐科技趨勢
  被動式 見 PASSIVE_ETFS

被動式收股票與債券（債券型 00857B 是「債券」區：ISIN、面額）。申購買回清單頁沒有期貨（2026-12-10 看過
006204／00888／00901／00907／00930；CMoney 12/04 的 00888 有台指期 4.45%，官網這頁看不到）。

資料來源：GET https://sitc.sinopac.com/SinopacEtfs/Etfs/Pcf/{code}
  伺服器端產生的申購買回清單 HTML，不需登入／token。（www.sitc.sinopac.com 解析不到，要用不帶 www 的網域。）
  指定日期要 POST 同一網址 fundId=&hDate=&op=1，hDate 是清單日不是持股日；GET 帶 ?hDate= 會被忽略。

日期：標題「（證劵代碼：00410A）YYYY/MM/DD」是申購買回清單日（下一交易日），
持股日取 <p class="cash_p">資料日期：YYYY/MM/DD</p>。2026-10-01 對過：清單 09-30 那份
（資料日期 09/29）與 CMoney 09-29 存檔 29 筆股數、權重完全相同。

更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。

用法：
  uv run etf_Crawler/fetch_active_etf_sinopac.py           # 全部
  uv run etf_Crawler/fetch_active_etf_sinopac.py 00410A    # 指定
"""

import html as html_lib
import re
import sys
import time
from pathlib import Path
from typing import Optional

from etf_utils import (classify_holding_code, clean_holding_name, create_session, parse_number, pcf_to_holdings_date,
                       prev_trading_day, write_github_output, write_holdings_update)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

PAGE_URL = "https://sitc.sinopac.com/SinopacEtfs/Etfs/Pcf/{code}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
}

SINOPAC_ACTIVE_ETFS = ["00410A"]  # 主動永豐科技趨勢

DATA_DATE_RE = re.compile(r"資料日期：\s*(\d{4}/\d{2}/\d{2})")
PCF_DATE_RE = re.compile(r"證劵代碼：\w+）\s*(\d{4}/\d{2}/\d{2})")
# 第一個 tab_sh-w 是桌機版表格；後面的 tab_sh-m 是手機版，每檔一張表、內容重複
STOCK_TABLE_RE = re.compile(r'cash_title-s">股票</div>.*?<table class="tab_sh tab_sh-w[^>]*>(.*?)</table>', re.S)

session = create_session()


def _strip_tags(s: str) -> str:
    return html_lib.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _holdings_date(page: str) -> Optional[str]:
    m = DATA_DATE_RE.search(page)
    if m:
        return m.group(1).replace("/", "-")
    p = PCF_DATE_RE.search(page)
    return pcf_to_holdings_date(p.group(1).replace("/", "-")) if p else None


def _stock_rows(page: str) -> list:
    """股票表（桌機版）→ [(代號, 名稱, 股數, 權重)]。"""
    rows = []
    t = STOCK_TABLE_RE.search(page)
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", t.group(1) if t else "", re.S):
        tds = [_strip_tags(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) < 4:
            continue
        code, name = tds[0], tds[1].replace(" ", "")
        try:
            shares = int(float(tds[2].replace(",", "")))
            weight = round(float(tds[-1].replace("%", "")), 2)
        except ValueError:
            continue
        rows.append((code, name, shares, weight))
    return rows


def _active_entries(rows: list) -> list:
    holdings = []
    for code, name, shares, weight in rows:
        if weight <= 0 and shares <= 0:
            continue
        entry = {"name": name, "weight": weight, "shares": shares if shares > 0 else None}
        tw_code, _ = classify_holding_code(code, entry["name"])  # 只收台股
        if tw_code:
            entry["code"] = tw_code
        holdings.append(entry)
    return holdings


# 被動式：股票表與債券表（桌機版）。00887 股票表裡代號尾碼 CNH、USD 的列是幣別／現金，不收。
BOND_TABLE_RE = re.compile(r'cash_title-s">債券</div>.*?<table class="tab_sh tab_sh-w[^>]*>(.*?)</table>', re.S)
_CASH_CODE_SUFFIXES = ("CNH", "USD")


def _table_cells(table_html: str) -> list:
    return [[_strip_tags(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", table_html, re.S)]


def _passive_entries(page: str) -> list:
    """股票（代號原樣分台股／海外）＋債券（ISIN、面額）→ holdings。"""
    holdings = []
    for table_re, is_bond in ((STOCK_TABLE_RE, False), (BOND_TABLE_RE, True)):
        t = table_re.search(page)
        for tds in _table_cells(t.group(1) if t else ""):
            if len(tds) < 4:
                continue
            code_raw = tds[0].strip()
            if not is_bond and code_raw.upper().endswith(_CASH_CODE_SUFFIXES):
                continue
            weight, qty = parse_number(tds[-1]), parse_number(tds[2])
            if weight is None or round(weight, 2) <= 0:
                continue
            entry = {"name": clean_holding_name(tds[1]), "weight": round(weight, 2),
                     "shares": int(round(qty)) if qty is not None else None}
            if is_bond:
                if code_raw:
                    entry["foreignCode"] = code_raw
            else:
                tw_code, foreign_code = classify_holding_code(code_raw, entry["name"])
                if tw_code:
                    entry["code"] = tw_code
                elif foreign_code:
                    entry["foreignCode"] = foreign_code
            holdings.append(entry)
    return holdings


def fetch_holdings(etf_code: str, build=None) -> tuple:
    """回傳 (holdings, tran_date_str)。build：頁面 HTML → holdings（預設主動式：股票表、只收台股代號）。"""
    url = PAGE_URL.format(code=etf_code)
    print(f"  抓取 {url}", end=" ... ", flush=True)

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=45)
            resp.raise_for_status()
            page = resp.text

            tran_date = _holdings_date(page)
            holdings = build(page) if build else _active_entries(_stock_rows(page))

            if not holdings:
                print(f"找不到持股表格（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], tran_date

            print(f"{len(holdings)} 筆，日期 {tran_date}")
            return holdings, tran_date

        except Exception as e:
            print(f"失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None


# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號（網址直接帶代號）
PASSIVE_ETFS = {
    "006204": "006204",  # 永豐臺灣加權
    "00888": "00888",    # 永豐台灣ESG
    "00901": "00901",    # 永豐智能車供應鏈
    "00907": "00907",    # 永豐優息存股
    "00930": "00930",    # 永豐ESG低碳高息
    "00857B": "00857B",  # 永豐20年美公債
    "00858": "00858",    # 永豐美國500大
    "00887": "00887",    # 永豐中國科技50大
}

# 持股標海外收盤日的（與 CMoney 時期同一套標法）：官網「資料日期」是台灣日期，往前一個交易日。
PASSIVE_LAGGED = {"00857B", "00858", "00887"}


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。股票、債券（官網這頁沒有期貨）。"""
    holdings, tran_date = fetch_holdings(PASSIVE_ETFS[etf_code], build=_passive_entries)
    if not holdings:
        return [], None
    if etf_code in PASSIVE_LAGGED and tran_date:
        tran_date = prev_trading_day(tran_date)
    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings, tran_date


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(ETF_DATA_DIR / f"{etf_code}.json", etf_code, holdings, tran_date)


def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(SINOPAC_ACTIVE_ETFS)

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        if etf_code not in SINOPAC_ACTIVE_ETFS:
            print(f"  [SKIP] 不支援的 ETF：{etf_code}")
            continue

        print(f"\n[{i+1}/{len(targets)}] {etf_code}")
        holdings, tran_date = fetch_holdings(etf_code)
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
    print(f"\n永豐投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
