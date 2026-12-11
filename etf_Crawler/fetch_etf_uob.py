#!/usr/bin/env python3
"""
大華銀投信 ETF 持股爬蟲（被動式）

支援 ETF（PASSIVE_ETFS，代號 → 官網 8 碼基金編號）：
  00918   大華優利高填息30         88329556
  00959B  大華投等美債15Y+（債券）  00515073
  009815  大華美國MAG7+（海外）     00648622
  009829  大華韓國KOSPI50（海外）   00719554

資料來源：GET https://www.uobam.com.tw/api/WebSite/pcfexcel/{8碼}/{YYYYMMDD}
  申購買回清單 Excel（xlsx，但網址沒有副檔名），不需登入。網址日期是「清單日」；
  查還沒公布的日期（例如下一交易日）會回最近一份已公布的清單，所以從下一交易日開始查，
  一次就拿到最新。回應壞掉或沒有持股才往前一個交易日再查，最多往回 3 個交易日。

  Excel 內容（工作表一張，分段）：
    「YYYY/MM/DD 基金凈資產價值(元)」那列的日期＝持股日（台股型清單日是下一交易日；
      海外型早兩個交易日，清單 12/10 的資產日是 12/08）。一律以這個資產日為準，不另換算：
      2026-12-11 實測 009815 清單 12/07（資產日 12/03）30 檔權重與 CMoney 標 12-03 的逐筆相同。
    「股票代號 / 股票名稱 / 佔基金淨資產之權重(%) / 股數 / 金額(元)」股票表；
      台股代號存成數字（2603）、股數是帶逗號的字串
    「債券代號 / 債券名稱 / 持股權重(%) / 面額 / 市值(元)」債券表（00959B）：代號是 ISIN → foreignCode，
      shares 放面額
    「期貨代號 / 期貨名稱 / 契約年月 / 持股權重(%) / 口數 / 金額(元)」期貨表（有持有才出現）
    現金、保證金在「項目 / 金額(元)」表，不收。

憑證：www.uobam.com.tw 不送中繼憑證，Python 會 CERTIFICATE_VERIFY_FAILED。
  中繼憑證自備在 finance_tools/assets/certs/cht_gcc_r46_ov_tls_ca_2025.pem，
  經 finance_tools/utils/tls.py 併進 CA bundle（import etf_utils 時就已生效）。仍完整驗證憑證。

編號怎麼查：官網 ETF 商品頁「申購買回清單」下載 Excel 的網址 /api/WebSite/pcfexcel/{8碼}/... 。

用法：
  uv run python etf_Crawler/fetch_etf_uob.py           # 全部，只印結果不寫檔
  uv run python etf_Crawler/fetch_etf_uob.py 00918     # 指定
"""

import io
import re
import sys
import time
from datetime import timedelta

import openpyxl

from etf_utils import classify_holding_code, clean_holding_name, create_session, futures_holding, is_non_stock, parse_number
from finance_tools.core.timezone import taipei_today  # etf_utils 已把 repo root 放進 sys.path
from finance_tools.core.trading_day import is_tw_trading_day, prev_trading_day

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號
PASSIVE_ETFS = {"00918": "88329556", "00959B": "00515073", "009815": "00648622", "009829": "00719554"}
# 海外型：持股標海外收盤日，可能比台股型晚一個交易日才出（run_passive_etf.py 據此把應有日期往前一天）
PASSIVE_LAGGED = {"00959B", "009815", "009829"}

PCF_URL = "https://www.uobam.com.tw/api/WebSite/pcfexcel/{fund_id}/{ymd}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.uobam.com.tw/",
}
REQUEST_GAP = 1.5  # 同一官網兩次請求至少間隔（秒）
MAX_LOOKBACK = 3   # 下一交易日查不到時，最多再往回幾個交易日

_SECTIONS = {"股票代號": "stock", "債券代號": "bond", "期貨代號": "future"}
NAV_DATE_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})\s*基金[凈淨]資產價值")

session = create_session()
_last_request = 0.0


def _next_trading_day(d) -> str:
    cur = d + timedelta(days=1)
    while not is_tw_trading_day(cur):
        cur += timedelta(days=1)
    return cur.isoformat()


def _candidate_list_dates() -> list:
    """清單日候選：下一交易日，再往回 MAX_LOOKBACK 個交易日。"""
    out = [_next_trading_day(taipei_today())]
    for _ in range(MAX_LOOKBACK):
        out.append(prev_trading_day(out[-1]))
    return out


def _download(fund_id: str, list_date: str) -> bytes:
    global _last_request
    wait = REQUEST_GAP - (time.monotonic() - _last_request)
    if wait > 0:
        time.sleep(wait)
    try:
        resp = session.get(PCF_URL.format(fund_id=fund_id, ymd=list_date.replace("-", "")),
                           headers=HEADERS, timeout=45)
    finally:
        _last_request = time.monotonic()
    resp.raise_for_status()
    return resp.content


def _tw_code(v) -> str:
    """Excel 把台股代號存成數字：補回 4 碼（0050 會變成 50）。"""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(int(v)).zfill(4)
    return str(v or "").strip()


def _parse(etf_code: str, content: bytes) -> tuple:
    """Excel → (holdings, 持股日)。"""
    ws = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True).worksheets[0]
    holdings, holdings_date = [], None
    section, cols = None, {}
    for raw in ws.iter_rows(values_only=True):
        row = [c for c in raw if c is not None and str(c).strip() != ""]
        if not row:
            continue
        first = str(row[0]).replace("\xa0", " ").strip()

        m = NAV_DATE_RE.match(first)
        if m and holdings_date is None:
            holdings_date = "-".join(m.groups())
            continue

        if first in _SECTIONS:
            section = _SECTIONS[first]
            cols = {str(c).strip(): i for i, c in enumerate(row)}
            continue
        if section is None:
            continue
        if len(row) < len(cols):  # 表格結束（註腳、下一段標題）
            section = None
            continue

        try:
            if section == "stock":
                weight = round(parse_number(row[cols["佔基金淨資產之權重(%)"]]), 2)
                shares = int(parse_number(row[cols["股數"]]))
                if weight == 0:
                    continue
                name = clean_holding_name(row[cols["股票名稱"]])
                entry = {"name": name, "weight": weight, "shares": shares}
                tw_code, foreign_code = classify_holding_code(_tw_code(row[cols["股票代號"]]), name)
                if tw_code:
                    entry["code"] = tw_code
                elif foreign_code:
                    entry["foreignCode"] = foreign_code
                holdings.append(entry)
            elif section == "bond":
                weight = round(parse_number(row[cols["持股權重(%)"]]), 2)
                if weight == 0:
                    continue
                holdings.append({"name": clean_holding_name(row[cols["債券名稱"]]), "weight": weight,
                                 "shares": int(parse_number(row[cols["面額"]])),
                                 "foreignCode": str(row[cols["債券代號"]]).strip()})
            else:
                ym = str(row[cols["契約年月"]]).replace("/", "").strip()
                h = futures_holding(etf_code, row[cols["期貨名稱"]], parse_number(row[cols["持股權重(%)"]]),
                                    parse_number(row[cols["口數"]]), f"{ym}{str(row[cols['期貨代號']]).strip().upper()}")
                if h:
                    holdings.append(h)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return holdings, holdings_date


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    fund_id = PASSIVE_ETFS.get(etf_code)
    if not fund_id:
        return [], None
    for list_date in _candidate_list_dates():
        try:
            holdings, holdings_date = _parse(etf_code, _download(fund_id, list_date))
        except Exception as e:  # noqa: BLE001
            print(f"  {etf_code} 大華銀 清單日 {list_date} 抓取失敗：{e}")
            continue
        if holdings and holdings_date:
            return holdings, holdings_date
        print(f"  {etf_code} 大華銀 清單日 {list_date} 沒有持股或持股日，往前一個交易日")
    return [], None


if __name__ == "__main__":
    for code in sys.argv[1:] or list(PASSIVE_ETFS):
        h, d = fetch_passive(code)
        futs = [x for x in h if is_non_stock(x)]
        print(f"{code} 持股日 {d}：{len(h) - len(futs)} 檔股票、{len(futs)} 筆期貨")
        for x in h[:5] + futs:
            print("   ", x)
