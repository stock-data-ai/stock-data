# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_active_etf_cathay.py

從國泰投信官網 API 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。
另有被動式入口 fetch_passive()（PASSIVE_ETFS，由 run_passive_etf.py 呼叫：台股、海外股、債券、
槓桿／反向期貨；PASSIVE_LAGGED 列的海外收盤日型持股日往前一個交易日）。

支援 ETF：
  主動式 00400A (fundCode=EA) 國泰台股動能高息主動式ETF基金
  被動式 見 PASSIVE_ETFS

API：GET https://cwapi.cathaysite.com.tw/api/ETF/GetIndexStockWeights?fundCode={fundCode}（主動式）
     被動式走 GetETFAssets／GetETFDetailStockList／GetETFDetailFutureList／GetETFDetailBondList，見 fetch_passive

用法：
    uv run etf_Crawler/fetch_active_etf_cathay.py                   # 更新全部
    uv run etf_Crawler/fetch_active_etf_cathay.py 00400A            # 更新指定
"""

import json
import sys
import time
from datetime import date
from etf_utils import create_session, write_github_output, write_holdings_update, classify_holding_code
from etf_utils import clean_holding_name, futures_holding, parse_number, prev_trading_day
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    print("缺少依賴，請先執行：uv add requests")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

API_BASE = "https://cwapi.cathaysite.com.tw/api/ETF/GetIndexStockWeights"
# 權重那支沒有股數；官網「持股權重概覽」（?tab=etf3）的股數來自這支，必須帶 searchDate，
# 不帶回「查無資料」。日期用 GetIndexStockWeights 回的那天，兩邊才是同一份。
SHARES_API = "https://cwapi.cathaysite.com.tw/api/ETF/GetETFDetailStockList"
BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.cathaysite.com.tw/",
}

# 國泰投信主動型 ETF 對照表：ETF代號 → fundCode
CATHAY_ACTIVE_ETFS = {
    "00400A": "EA",  # 國泰台股動能高息主動式ETF基金
}

session = create_session()


def _fetch_shares(fund_code: str, raw_date: str) -> dict:
    """{代號: 股數}。抓不到回空 dict——只少了股數，權重照寫，不讓整檔失敗。

    2026-10-01 以前只抓權重，00400A 換到官網來源的第一天 shares 全是空的，
    加減碼股數整批變 0（CMoney 那段時間是有股數的）。
    """
    try:
        resp = session.get(SHARES_API, params={"fundCode": fund_code, "searchDate": raw_date},
                           headers=BASE_HEADERS, timeout=45)
        resp.raise_for_status()
        data = resp.json()
        out = {}
        for r in data.get("result") or []:
            code = str(r.get("stockCode", "")).strip()
            shares = parse_number(r.get("volumn"))
            if shares is not None:
                out[code] = int(shares)
        if not out:
            print(f"  [WARN] 股數 API 無資料（{data.get('returnMessage')}），本次只有權重")
        return out
    except Exception as e:                                     # noqa: BLE001
        print(f"  [WARN] 股數 API 失敗（{e}），本次只有權重")
        return {}


def fetch_holdings(etf_code: str, fund_code: str) -> tuple:
    """
    回傳 (holdings, date_str)
    holdings: [{"name": ..., "weight": ..., "code": ...}, ...]
    date_str: "2026-05-12" 或 None
    """
    url = f"{API_BASE}?fundCode={fund_code}"
    print(f"  抓取 {url}")

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=BASE_HEADERS, timeout=45)
            resp.raise_for_status()
            data = resp.json()

            if not data.get("success"):
                print(f"  [WARN] API 回應失敗: {data.get('returnMessage')}（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            result = data.get("result", {})
            stocks = result.get("stockWeights", [])
            if not stocks:
                print(f"  [WARN] 無持股資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            raw_date = result.get("date", "")
            tran_date = raw_date.replace("/", "-") if raw_date else None

            shares_map = _fetch_shares(fund_code, raw_date) if raw_date else {}

            holdings = []
            for s in stocks:
                code_raw = str(s.get("stockCode", "")).strip()
                name = clean_holding_name(str(s.get("stockName", "")))
                weight_raw = s.get("weights")

                if weight_raw is None:
                    continue
                try:
                    weight = round(float(weight_raw), 2)
                except (ValueError, TypeError):
                    continue
                if weight <= 0:
                    continue

                entry: dict = {"name": name, "weight": weight}
                if code_raw in shares_map:
                    entry["shares"] = shares_map[code_raw]
                tw_code, _ = classify_holding_code(code_raw, entry["name"])  # 只收台股
                if tw_code:
                    entry["code"] = tw_code

                holdings.append(entry)

            return holdings, tran_date

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None


# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網 fundCode
# （對照來源：cwapi GetETFList?FundType=&Keyword=&CurrentPage=1&PerPageCount=100 的 stockCode → fundCode）
PASSIVE_ETFS = {
    "00701": "AD",   # 國泰股利精選30
    "00878": "CN",   # 國泰永續高股息
    "00881": "CR",   # 國泰台灣5G+
    "00922": "DO",   # 國泰台灣領袖50
}

# 國泰海外／槓反／債券型：程式已寫好，但 2026-12-11 國泰明細 API 暫時封鎖本機（Akamai 403）沒能實測，
# 舊資料（CMoney）也還沒整理成官網名稱。實測＋整理後再併進 PASSIVE_ETFS，才會進排程。
PASSIVE_ETFS_PENDING = {
    # 海外股票（含少量期貨）
    "00636": "66",   # 國泰中國A50
    "00657": "84",   # 國泰日經225
    "00668": "93",   # 國泰美國道瓊
    "00702": "AE",   # 國泰標普低波高息
    "00735": "AW",   # 國泰臺韓科技
    "00736": "AU",   # 國泰新興市場
    "00737": "AV",   # 國泰AI機器人
    "00770": "BH",   # 國泰北美科技
    "00830": "BO",   # 國泰費城半導體
    "00875": "CC",   # 國泰網路資安
    "00893": "CW",   # 國泰智能電動車
    "00898": "D6",   # 國泰基因免疫革命
    "00909": "DD",   # 國泰數位支付服務
    "00916": "DF",   # 國泰全球品牌50
    "009817": "E9",  # 國泰大和日本不動產收息（持有日本 REIT ETF）
    # 槓桿／反向（期貨）
    "00655L": "82",  # 國泰中國A50正2
    "00656R": "83",  # 國泰中國A50反1
    "00663L": "87",  # 國泰臺灣加權正2
    "00664R": "88",  # 國泰臺灣加權反1
    "00669R": "94",  # 國泰美國道瓊反1
    "00688L": "A9",  # 國泰20年美債正2
    "00689R": "AA",  # 國泰20年美債反1
    "00852L": "C2",  # 國泰美國道瓊正2
    # 債券
    "00687B": "A8",  # 國泰20年美債
    "00725B": "AJ",  # 國泰投資級公司債
    "00865B": "CB",  # 國泰US短期公債
    "00933B": "DT",  # 國泰10Y+金融債
}
# 持股標海外收盤日的被動式（CMoney 時期就比台股晚一個交易日）。官網 preDate 是台灣日期，
# fetch_passive 對這些往前一個交易日；run_passive_etf.py 也據此把應有日期往前一天。
PASSIVE_LAGGED = {
    "00668", "00669R", "00688L", "00689R", "00702", "00736", "00737", "00770", "00830", "00852L",
    "00865B", "00875", "00893", "00898", "00909", "00916", "00687B", "00725B", "00933B",
}
DETAIL_API = "https://cwapi.cathaysite.com.tw/api/ETF/"
PASSIVE_GAP = 4  # 同站兩次請求間隔（秒）。國泰防火牆對連續請求很敏感（2026-12-11 兩度 403），寧可慢


def _passive_get(endpoint: str, **params):
    """官網 cwapi 的 result；失敗（success=false，如「查無資料」）回 None。"""
    resp = session.get(DETAIL_API + endpoint, params=params, headers=BASE_HEADERS, timeout=45)
    resp.raise_for_status()
    time.sleep(PASSIVE_GAP)
    data = resp.json()
    return data.get("result") if data.get("success") else None


_assets_blocked = False


def _passive_date(fund_code: str) -> Optional[str]:
    """最新淨值日（持股日，YYYY/MM/DD）。

    先問 GetETFAssets.preDate；國泰防火牆會單獨擋這支（2026-12-11 本機整晚 403，其他 API 照常），
    擋了就改用主動式也在用的 GetIndexStockWeights 的 result.date（同一天；債券型 stockWeights 是空的但日期有值）。
    """
    global _assets_blocked
    if not _assets_blocked:
        try:
            d = (_passive_get("GetETFAssets", fundCode=fund_code) or {}).get("preDate")
            if d:
                return d
        except requests.HTTPError as e:
            # 同一輪不再碰它：被擋的請求越多，封鎖越久
            _assets_blocked = True
            print(f"  [WARN] GetETFAssets 失敗（{e.response.status_code if e.response is not None else '?'}），"
                  f"這一輪改用 GetIndexStockWeights 的日期")
    resp = session.get(API_BASE, params={"fundCode": fund_code}, headers=BASE_HEADERS, timeout=45)
    resp.raise_for_status()
    time.sleep(PASSIVE_GAP)
    return (resp.json().get("result") or {}).get("date") or None


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。

    主動式用的 GetIndexStockWeights 只有股票權重、沒有期貨與股數，被動式改用
    官網「持股權重概覽」的明細：GetETFAssets.preDate＝最新淨值日（持股日），再帶這天
    （YYYY/MM/DD，必帶，不帶回「查無資料」）查明細：
      債券型（代號 B 結尾）GetETFDetailBondList：bondNo（Bloomberg BBG…，與 CMoney 舊資料同）、
        bondName、parValue 面額、ntMkval 權重
      其他 GetETFDetailStockList（股票與子 ETF；stockCode 海外帶交易所 AAPL.US）＋
        GetETFDetailFutureList（ftNo、ftName、ntMkval 曝險%、volumn 口數、ftDate YYYY/MM）
    現金、保證金（GetETFDetailBalList）與貨幣基金（GetETFDetailFundList）不抓。
    """
    fund_code = {**PASSIVE_ETFS, **PASSIVE_ETFS_PENDING}[etf_code]
    raw_date = _passive_date(fund_code)
    if not raw_date:
        print(f"  [WARN] {etf_code} 官網沒有淨值日")
        return [], None

    holdings = []
    if etf_code.endswith("B"):
        for b in _passive_get("GetETFDetailBondList", fundCode=fund_code, searchDate=raw_date) or []:
            weight = round(parse_number(b.get("ntMkval")) or 0, 2)
            if weight <= 0:
                continue
            face = parse_number(b.get("parValue"))
            entry: dict = {"name": clean_holding_name(b.get("bondName")), "weight": weight,
                           "shares": int(face) if face is not None else None}
            bond_code = str(b.get("bondNo") or "").strip()
            if bond_code:
                entry["foreignCode"] = bond_code
            holdings.append(entry)
    else:
        for s in _passive_get("GetETFDetailStockList", fundCode=fund_code, searchDate=raw_date) or []:
            weight = round(parse_number(s.get("weights")) or 0, 2)
            if weight <= 0:
                continue
            name = clean_holding_name(str(s.get("stockName", "")))
            entry = {"name": name, "weight": weight}
            shares = parse_number(s.get("volumn"))
            if shares is not None:
                entry["shares"] = int(shares)
            tw_code, foreign_code = classify_holding_code(str(s.get("stockCode", "")).strip(), name)
            if tw_code:
                entry["code"] = tw_code
            elif foreign_code:
                entry["foreignCode"] = foreign_code
            holdings.append(entry)

        for f in _passive_get("GetETFDetailFutureList", fundCode=fund_code, searchDate=raw_date) or []:
            h = futures_holding(etf_code, f.get("ftName"), parse_number(f.get("ntMkval")),
                                parse_number(f.get("volumn")),
                                f"{str(f.get('ftDate') or '').replace('/', '')}{str(f.get('ftNo', '')).strip()}")
            if h:
                holdings.append(h)

    holdings.sort(key=lambda h: h["weight"], reverse=True)
    holdings_date = raw_date.replace("/", "-")
    if etf_code in PASSIVE_LAGGED:
        holdings_date = prev_trading_day(holdings_date)
    return holdings, holdings_date


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(CATHAY_ACTIVE_ETFS.keys())
    unknown = [t for t in targets if t not in CATHAY_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(CATHAY_ACTIVE_ETFS.keys())}")
        sys.exit(1)

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        fund_code = CATHAY_ACTIVE_ETFS[etf_code]
        print(f"\n[{i+1}/{len(targets)}] {etf_code} (fundCode={fund_code})")

        holdings, tran_date = fetch_holdings(etf_code, fund_code)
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
    print(f"\n國泰投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
