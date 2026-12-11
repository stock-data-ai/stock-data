# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_active_etf_taishin.py

從台新投信官網爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。
另有被動式入口 fetch_passive()（PASSIVE_ETFS，由 run_passive_etf.py 呼叫，股票、債券、期貨）。

原理：
  持股資料直接內嵌於 HTML 頁面（無需另呼叫 API），
  解析 /ETF/Home/ETFSeriesDetail/{code} 的持股表格。
  同一頁另有期貨表（期貨名稱／契約年月／口數／持股權重），名稱是「台指202612」、沒有商品代碼，
  被動式依名稱對照表補代碼，產出與 CMoney 時期相同的 foreignCode（202612FTZ6）。

支援 ETF：
  主動式 00986A  台新全球龍頭成長主動式ETF基金
  主動式 00987A  台新台灣優勢成長主動式ETF基金
  主動式 00416A  台新臺灣中小主動式ETF基金
  被動式 見 PASSIVE_ETFS

用法：
    uv run etf_Crawler/fetch_active_etf_taishin.py          # 更新全部
    uv run etf_Crawler/fetch_active_etf_taishin.py 00987A   # 更新指定
    uv run etf_Crawler/fetch_active_etf_taishin.py 00986A 00987A  # 更新多檔
"""

import html as html_lib
import json
import re
import sys
import time
from datetime import date
from etf_utils import (classify_holding_code, clean_holding_name, create_session, futures_holding, parse_number,
                       pcf_to_holdings_date, write_github_output, write_holdings_update)
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    print("缺少依賴，請先執行：uv add requests")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

BASE_URL = "https://www.tsit.com.tw/ETF/Home/ETFSeriesDetail"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

TAISHIN_ACTIVE_ETFS = [
    "00986A",  # 台新全球龍頭成長主動式ETF基金
    "00987A",  # 台新台灣優勢成長主動式ETF基金
    "00416A",  # 台新臺灣中小主動式ETF基金
]

session = create_session()


def fetch_holdings(etf_code: str) -> tuple:
    """
    爬取持股頁面，回傳 (holdings, data_date)。
    holdings: [{"name": ..., "weight": ..., "code": ..., "shares": ...}, ...]
    data_date: "2026-04-30" 或 None
    """
    holdings, data_date, _ = _fetch(etf_code)
    return holdings, data_date


def _parse_active(html: str) -> list:
    """主動式：「代號／名稱／股數／持股權重」表 → holdings。"""
    idx = html.find('<th>代號</th>')
    section = html[idx:idx + 30000]

    rows = re.findall(
        r'<tr>\s*<td>([^<]+)</td>\s*<td>([^<]+)</td>\s*<td>([^<]+)</td>\s*<td>([^<]+)</td>\s*</tr>',
        section,
    )

    holdings = []
    for code_raw, name, shares_raw, weight_raw in rows:
        code_raw = code_raw.strip()
        name = name.strip()
        shares_raw = shares_raw.strip()
        weight_raw = weight_raw.strip()

        try:
            weight = round(float(weight_raw.rstrip("%").replace(",", "")), 2)
        except (ValueError, TypeError):
            continue
        if weight <= 0:
            continue

        try:
            shares = int(shares_raw.replace(",", ""))
        except (ValueError, TypeError):
            shares = None

        entry: dict = {"name": name, "weight": weight, "shares": shares}

        # 「2330 TT」才是台股；「6857 JP」以前只看前半段數字，會被當成台股
        tw_code, foreign_code = classify_holding_code(code_raw, entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code

        holdings.append(entry)
    return holdings


def _fetch(etf_code: str, parse=_parse_active) -> tuple:
    """fetch_holdings 的本體，多回傳頁面 HTML（被動式要再解析期貨表）：(holdings, data_date, html)。

    parse：頁面 HTML → holdings（預設主動式）。
    """
    url = f"{BASE_URL}/{etf_code}"
    print(f"  抓取 {url}", end=" ... ", flush=True)

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=45)
            resp.raise_for_status()
            html = resp.text

            m = re.search(r'id="PUB_DATE"[^>]+value="([^"]+)"', html)
            # PUB_DATE 是「申購買回清單公告」日（下一交易日），換回持股所屬交易日
            data_date = pcf_to_holdings_date(m.group(1) if m else None)

            if html.find('<th>代號</th>') == -1:
                print(f"找不到持股表格（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], data_date, html

            holdings = parse(html)
            print(f"{len(holdings)} 筆，日期 {data_date}")
            return holdings, data_date, html

        except Exception as e:
            print(f"失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None, None


# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號（網址直接帶代號）
PASSIVE_ETFS = {
    "00904": "00904",  # 新光臺灣半導體30
    "00936": "00936",  # 台新永續高息中小
    "00947": "00947",  # 台新臺灣IC設計
    "00962": "00962",  # 台新AI優息動能
    "00703": "00703",    # 台新MSCI中國
    "00851": "00851",    # 台新全球AI
    "00951": "00951",    # 台新日本半導體
    "009805": "009805",  # 新光美國電力基建
    "00775B": "00775B",  # 新光投等債15+
    "00942B": "00942B",  # 台新美A公司債20+
}

# 海外型：持股標海外收盤日（與 CMoney 時期同一套標法）。日期取隱藏欄 NAV_DATE（淨值日），
# 不用 PUB_DATE 往前一天——海外型的 PUB_DATE 比淨值日晚兩個交易日（12/11 公告 ↔ 12/09 淨值）。
PASSIVE_LAGGED = {"00703", "00851", "00951", "009805", "00775B", "00942B"}
_NAV_DATE_RE = re.compile(r'id="NAV_DATE"[^>]*value="(\d{4})/(\d{1,2})/(\d{1,2})')

# 官網期貨名稱（去掉尾端契約年月）→ 商品代碼，產出與 CMoney 時期相同的 foreignCode（202612FTZ6＝年月＋代碼＋
# 月份字母＋年尾數）；沒列到的名稱會警告並略過，看到再補。
_FUTURES_ROOTS = {
    "台指": "FT",
    "富時中國A50指數": "XU",
    "迷你納斯達克100指數": "NQ",
    "日經225期貨": "NK",
    "小型S＆P 500股價指數": "ES",
    "小型S&P 500股價指數": "ES",
}
_MONTH_LETTERS = "FGHJKMNQUVXZ"
_FUTURES_TABLE_RE = re.compile(r"<th>期貨名稱</th>.*?</thead>(.*?)</table>", re.S)
_TD4_RE = re.compile(r"<tr>\s*<td>([^<]+)</td>\s*<td>([^<]+)</td>\s*<td>([^<]+)</td>\s*<td>([^<]+)</td>\s*</tr>")
_TABLE_RE = re.compile(r"<table[^>]*>(.*?)</table>", re.S)
_TH_RE = re.compile(r"<th(?:\s[^>]*)?>(.*?)</th>", re.S)
_TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def _parse_futures(etf_code: str, html: str) -> list:
    m = _FUTURES_TABLE_RE.search(html or "")
    out = []
    for name_raw, ym, lots_raw, weight_raw in _TD4_RE.findall(m.group(1) if m else ""):
        ym = ym.strip()
        name = name_raw.strip()
        if name.endswith(ym):
            name = name[: -len(ym)].strip()
        root = _FUTURES_ROOTS.get(name)   # 沒對照到 → 代碼空白，futures_holding 會告警略過
        fc = f"{ym}{root}{_MONTH_LETTERS[int(ym[4:6]) - 1]}{ym[3]}" if root and len(ym) == 6 and ym.isdigit() else ""
        h = futures_holding(etf_code, name, parse_number(weight_raw), parse_number(lots_raw), fc)
        if h:
            out.append(h)
    return out


def _parse_passive(html: str) -> list:
    """股票表（代號／名稱／股數／持股權重）與債券表（代號／名稱／面額／市值／權重）→ holdings，整張表都讀。"""
    holdings = []
    for tbl in _TABLE_RE.findall(html):
        ths = [re.sub(r"\s+", "", html_lib.unescape(x)) for x in _TH_RE.findall(tbl)]
        if ths[:3] == ["代號", "名稱", "股數"]:
            is_bond = False
        elif ths[:3] == ["代號", "名稱", "面額"]:
            is_bond = True
        else:
            continue
        for tr in _TR_RE.findall(tbl):
            tds = [html_lib.unescape(re.sub(r"<[^>]+>", "", x)).strip() for x in _TD_RE.findall(tr)]
            if len(tds) < 4 or tds[0].endswith("合計"):
                continue
            weight, qty = parse_number(tds[-1]), parse_number(tds[2])
            if weight is None or round(weight, 2) <= 0:
                continue
            entry = {"name": clean_holding_name(tds[1]), "weight": round(weight, 2),
                     "shares": int(round(qty)) if qty is not None else None}
            if is_bond:
                if tds[0]:
                    entry["foreignCode"] = tds[0]
            else:
                tw_code, foreign_code = classify_holding_code(tds[0], entry["name"])
                if tw_code:
                    entry["code"] = tw_code
                elif foreign_code:
                    entry["foreignCode"] = foreign_code
            holdings.append(entry)
    return holdings


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。股票、債券、期貨。"""
    stocks, data_date, html = _fetch(PASSIVE_ETFS[etf_code], parse=_parse_passive)
    if not stocks:
        return [], None
    if etf_code in PASSIVE_LAGGED:
        m = _NAV_DATE_RE.search(html)
        data_date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None
    holdings = stocks + _parse_futures(etf_code, html)
    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings, data_date


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
        has_foreign_code=True,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(TAISHIN_ACTIVE_ETFS)
    unknown = [t for t in targets if t not in TAISHIN_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(TAISHIN_ACTIVE_ETFS)}")
        sys.exit(1)

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        print(f"\n[{i+1}/{len(targets)}] {etf_code}")
        holdings, data_date = fetch_holdings(etf_code)
        if holdings:
            result = update_etf_json(etf_code, holdings, data_date)
            if result is True:
                success += 1
                results[etf_code] = ("updated", data_date or "")
            elif result == "unchanged":
                unchanged += 1
                results[etf_code] = ("unchanged", data_date or "")
            else:
                failed.append(etf_code)
                results[etf_code] = ("failed", "")
        else:
            failed.append(etf_code)
            results[etf_code] = ("failed", "")

        if i < len(targets) - 1:
            time.sleep(1)

    write_github_output(results)
    print(f"\n台新投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
