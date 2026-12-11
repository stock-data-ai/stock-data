#!/usr/bin/env python3
"""
凱基投信主動型 ETF 持股爬蟲

支援 ETF：
  主動式 00407A  主動凱基台灣 (fundID: J024)
  被動式 見 PASSIVE_ETFS；入口 fetch_passive()（run_passive_etf.py 呼叫，股票＋期貨，
         先 html.unescape 再取淨值日、名稱只合併多餘空白；主動式路徑另行處理）

資料來源：POST https://www.kgifund.com.tw/Fund/RedemptionVC
  Body（form）：fundID=J024[&queryDate=YYYY/MM/DD]；不帶 queryDate 取最新一份。
  回傳現金申購買回清單的 HTML 片段（/Fund/RedemptionList 頁面自己 .load() 的那支）。

日期：頁面的 DataDate／標題是「申購買回清單公告日」（下一交易日），不是持股日。
持股日取「(YYYY/MM/DD)每受益權單位淨資產價值」括號裡的淨值日；2026-10-01 對過三組：
公告 10/02 ↔ 淨值 10/01、10/01 ↔ 09/30、09/30 ↔ 09/29，且淨值 09/30 那份的股數與權重
和 CMoney 09-30 存檔 50 筆完全相同。抓不到淨值日才退回 pcf_to_holdings_date(DataDate)。

更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。

用法：
  uv run etf_Crawler/fetch_active_etf_kgi.py           # 全部
  uv run etf_Crawler/fetch_active_etf_kgi.py 00407A    # 指定
"""

import html as html_lib
import re
import sys
import time
from pathlib import Path
from typing import Optional

from etf_utils import create_session, pcf_to_holdings_date, write_github_output, write_holdings_update, classify_holding_code
from etf_utils import clean_holding_name, futures_holding, parse_number

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

API_URL = "https://www.kgifund.com.tw/Fund/RedemptionVC"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.kgifund.com.tw/Fund/RedemptionList",
}

# 內部 ID 取自 /Fund/RedemptionList 的下拉選單
KGI_ACTIVE_ETFS = {
    "00407A": "J024",  # 主動凱基台灣
}

NAV_DATE_RE = re.compile(r"\((\d{4}/\d{2}/\d{2})\)每受益權單位淨資產價值")
PUB_DATE_RE = re.compile(r'id="DataDate"[^>]*value="(\d{4}/\d{2}/\d{2})"')

session = create_session()


def _strip_tags(s: str) -> str:
    return html_lib.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _holdings_date(page: str) -> Optional[str]:
    """已 html.unescape 的頁面 → 持股日：淨值日，抓不到才退回 pcf_to_holdings_date(DataDate)。

    回應的中文是 &#x…; 實體，沒 unescape 前「每受益權單位淨資產價值」永遠比對不到。
    """
    m = NAV_DATE_RE.search(page)
    if m:
        return m.group(1).replace("/", "-")
    p = PUB_DATE_RE.search(page)
    return pcf_to_holdings_date(p.group(1).replace("/", "-")) if p else None


_SECTION_RE = re.compile(r'<h4 class="redemption-rest__sub-title">(.*?)</h4>', re.S)
_TR_RE = re.compile(r'<tr name="content"[^>]*>(.*?)</tr>', re.S)
_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def _sections(page: str) -> list:
    """依 <h4> 標題分段 → [(標題, 該段 HTML)]（股票／期貨／債劵）。"""
    parts = _SECTION_RE.split(page)
    return [(title.strip(), body) for title, body in zip(parts[1::2], parts[2::2])]


def _cells(tr: str) -> list:
    return [" ".join(_strip_tags(td).split()) for td in _TD_RE.findall(tr)]


def fetch_holdings(etf_code: str) -> tuple:
    """回傳 (holdings, tran_date_str)。"""
    fund_id = KGI_ACTIVE_ETFS[etf_code]
    print(f"  抓取 {etf_code} (fundID={fund_id})", end=" ... ", flush=True)

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.post(API_URL, data={"fundID": fund_id}, headers=HEADERS, timeout=45)
            resp.raise_for_status()
            page = html_lib.unescape(resp.text)
            tran_date = _holdings_date(page)

            holdings = []
            rows = [_cells(tr) for title, body in _sections(page) if title == "股票" for tr in _TR_RE.findall(body)]
            for cols in rows:   # 只讀「股票」段：代號、名稱、股數、權重%
                if len(cols) < 4:
                    continue
                shares, weight = parse_number(cols[2]), parse_number(cols[3])
                if shares is None or weight is None:
                    continue
                shares, weight = int(shares), round(weight, 2)
                if weight <= 0 and shares <= 0:
                    continue
                entry = {"name": clean_holding_name(cols[1]), "weight": weight, "shares": shares if shares > 0 else None}
                tw_code, _ = classify_holding_code(cols[0], entry["name"])  # 只收台股
                if tw_code:
                    entry["code"] = tw_code
                holdings.append(entry)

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
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網 fundID
# 編號：/Fund/RedemptionList 的分頁資料 js-redemption-tab-data-{0,1,2}（股票／平衡／債券三個 tab）
PASSIVE_ETFS = {
    "00915": "J015",   # 凱基優選高股息30
    "00938": "J017",   # 凱基優選30
    "00952": "J020",   # 凱基台灣AI50
    "009816": "J023",  # 凱基台灣TOP50
    "00926": "J016",   # 凱基全球菁英55（海外股，代號 AAPL_US）
    "00945B": "J018",  # 凱基美國非投等債
    "00950B": "J019",  # 凱基A級公司債
    "00981T": "J022",  # 平衡凱基雙核收息（台股＋期貨＋債券）
}
# 持股標海外收盤日的被動式（比台股晚一個交易日）：run_passive_etf.py 據此把應有日期往前一天。
# 淨值日本身就是 CMoney 舊資料的標法，不換算。
PASSIVE_LAGGED = {"00926", "00945B", "00950B", "00981T"}
_LI_RE = re.compile(r'<li name="content"[^>]*>(.*?)</li>', re.S)
_SPAN_RE = re.compile(r"<span[^>]*>(.*?)</span>", re.S)
_BOND_TITLES = ("債券", "債劵")   # 官網寫「債劵」


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。

    同一支 RedemptionVC（一次請求、不重試）。回應整份是 HTML 實體編碼（&#x80A1;…），
    先 html.unescape 再解析：持股日取「(YYYY/MM/DD)每受益權單位淨資產價值」，抓不到才退回
    pcf_to_holdings_date(DataDate)。表格依 <h4> 分段：「股票」（代號、名稱、股數、權重%）、
    「期貨」（代號、名稱、口數、權重%、契約年月 YYYY/MM）、「債劵」（<li> 清單：Bloomberg ID、名稱、
    面額、市值、持債比例%；ID 放 foreignCode、面額放 shares）。名稱只合併多餘空白（英文名保留字間空白）。
    債券型的淨值日比 DataDate 早兩個交易日，所以一定要用淨值日。
    """
    resp = session.post(API_URL, data={"fundID": PASSIVE_ETFS[etf_code]}, headers=HEADERS, timeout=45)
    resp.raise_for_status()
    page = html_lib.unescape(resp.text)
    holdings_date = _holdings_date(page)

    holdings = []
    for title, body in _sections(page):
        if title in _BOND_TITLES:
            for li in _LI_RE.findall(body):
                cols = [" ".join(_strip_tags(sp).split()) for sp in _SPAN_RE.findall(li)]
                if len(cols) < 5:
                    continue
                weight, face = parse_number(cols[4]), parse_number(cols[2])
                if weight is None or round(weight, 2) <= 0:
                    continue
                entry = {"name": clean_holding_name(cols[1]), "weight": round(weight, 2),
                         "shares": int(round(face)) if face is not None else None}
                if cols[0]:
                    entry["foreignCode"] = cols[0]
                holdings.append(entry)
            continue
        for tr in _TR_RE.findall(body):
            cols = _cells(tr)
            if title == "股票" and len(cols) >= 4:
                code, name, shares, weight = cols[0], clean_holding_name(cols[1]), parse_number(cols[2]), parse_number(cols[3])
                if weight is None or round(weight, 2) <= 0:
                    continue
                entry: dict = {"name": name, "weight": round(weight, 2)}
                if shares is not None:
                    entry["shares"] = int(shares)
                tw_code, foreign_code = classify_holding_code(code, name)
                if tw_code:
                    entry["code"] = tw_code
                elif foreign_code:
                    entry["foreignCode"] = foreign_code
                holdings.append(entry)
            elif title == "期貨" and len(cols) >= 5:
                h = futures_holding(etf_code, cols[1], parse_number(cols[3]), parse_number(cols[2]),
                                    f"{cols[4].replace('/', '')}{cols[0]}")
                if h:
                    holdings.append(h)

    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings, (holdings_date if holdings else None)


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(ETF_DATA_DIR / f"{etf_code}.json", etf_code, holdings, tran_date)


def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(KGI_ACTIVE_ETFS.keys())

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        if etf_code not in KGI_ACTIVE_ETFS:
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
    print(f"\n凱基投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
