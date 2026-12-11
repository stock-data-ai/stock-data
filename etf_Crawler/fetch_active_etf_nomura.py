# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
# ]
# ///
"""
fetch_active_etf_nomura.py

從野村投信官網 API 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。

支援 ETF：
  00980A  野村臺灣優選成長主動式ETF基金
  00985A  野村台灣50主動式ETF基金
  00999A  野村臺灣高息主動式ETF基金

API：POST https://www.nomurafunds.com.tw/API/ETFAPI/api/Fund/GetFundAssets
     Body: {"FundID": "<code>", "SearchDate": null | "YYYY-MM-DD"}

被動式（fetch_passive，由 run_passive_etf.py 呼叫，不寫檔）：
  PASSIVE_ETFS 列的台股、海外股型（FundID 就是代號）。
  Table 的「股票」表（009812 是「ETF」表）＋「期貨」表；代號原樣保留（AAPL US、4502 JP）。期貨表只有商品代碼（TX）沒有契約月份，
  月份以持股日推算近月合約（_front_month，見該函式說明）。

用法：
    uv run etf_Crawler/fetch_active_etf_nomura.py                        # 更新全部（最新）
    uv run etf_Crawler/fetch_active_etf_nomura.py 00980A                 # 更新指定（最新）
    uv run etf_Crawler/fetch_active_etf_nomura.py --date 2026-04-08      # 指定日期
    uv run etf_Crawler/fetch_active_etf_nomura.py --backfill 7           # 補過去 N 天歷史
    uv run etf_Crawler/fetch_active_etf_nomura.py 00985A --backfill 7    # 指定 ETF 補歷史
"""

import json
import sys
import time
from datetime import date, timedelta
from etf_utils import create_session, write_github_output, write_holdings_update, classify_holding_code
from etf_utils import clean_holding_name, futures_holding, parse_number
from finance_tools.core.trading_day import is_tw_trading_day  # noqa: E402
from finance_tools.core.timezone import taipei_today  # noqa: E402
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    print("缺少依賴，請先執行：uv add requests")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

API_URL = "https://www.nomurafunds.com.tw/API/ETFAPI/api/Fund/GetFundAssets"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Referer": "https://www.nomurafunds.com.tw/ETFWEB/",
}

NOMURA_ACTIVE_ETFS = [
    "00980A",  # 野村臺灣優選成長主動式ETF基金
    "00985A",  # 野村台灣50主動式ETF基金
    "00999A",  # 野村臺灣高息主動式ETF基金
]

# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號（野村的 API 直接用代號）
PASSIVE_ETFS = {
    "00935": "00935",    # 野村臺灣新科技50
    "00944": "00944",    # 野村趨勢動能高息
    "00960": "00960",    # 野村全球航運龍頭（台股＋海外股）
    "00971": "00971",    # 野村美國研發龍頭
    "00972": "00972",    # 野村日本動能高息
    "009812": "009812",  # 野村日本東證（「ETF」表＋TOPIX 期貨）
    "009821": "009821",  # 野村稀土關鍵資源
}

# 持股標海外收盤日的被動式（比台股晚一個交易日公布）：run_passive_etf.py 據此把應有日期往前一天。
# 官網 NavDate 本身就與 CMoney 舊資料同一套標法（00971、00960 的 2026-12-03 逐筆等於 CMoney 12-03），不換算。
PASSIVE_LAGGED = {"00960", "00971", "009821"}

# 被動式要收的持股表（另有「期貨」表與無標題的現金／保證金彙總表）
_PASSIVE_STOCK_TABLES = ("股票", "ETF")

STATUS_NO_DATA = 5  # API 回傳「此搜尋條件尚無相關資料」

session = create_session()


def _parse_date(nav_date: str) -> Optional[str]:
    """將 '2026/04/09' 轉為 '2026-04-09'。"""
    try:
        parts = nav_date.split("/")
        return f"{parts[0]}-{parts[1].zfill(2)}-{parts[2].zfill(2)}"
    except Exception:
        return None

def fetch_holdings(etf_code: str, search_date: Optional[str] = None) -> tuple:
    """
    回傳 (holdings, tran_date_str)
    search_date: "YYYY-MM-DD" 或 None（最新）
    非交易日回傳 ([], None)
    """
    label = search_date or "最新"
    print(f"  抓取 {etf_code} [{label}]", end=" ... ", flush=True)

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.post(
                API_URL,
                headers=HEADERS,
                json={"FundID": etf_code, "SearchDate": search_date},
                timeout=45,
            )
            resp.raise_for_status()
            data = resp.json()

            if data.get("StatusCode") == STATUS_NO_DATA:
                print("無資料（非交易日）")
                return [], None

            entries = data.get("Entries", {})
            fund_data = entries.get("Data", {})
            fund_asset = fund_data.get("FundAsset", {}) or {}
            tables = fund_data.get("Table", [])

            tran_date = _parse_date(fund_asset.get("NavDate", ""))

            stock_table = next(
                (t for t in tables if t.get("TableTitle") == "股票"), None
            )
            if not stock_table or not stock_table.get("Rows"):
                print(f"無股票持股資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return [], None

            holdings = []
            for row in stock_table["Rows"]:
                if len(row) < 4:
                    continue
                code_raw = str(row[0]).strip()
                name = str(row[1]).strip()
                shares_raw = row[2]
                weight_raw = row[3]

                try:
                    weight = round(float(weight_raw), 2)
                except (ValueError, TypeError):
                    continue
                if weight <= 0:
                    continue

                try:
                    shares = int(str(shares_raw).replace(",", ""))
                except (ValueError, TypeError):
                    shares = None

                entry: dict = {"name": name, "weight": weight, "shares": shares}
                tw_code, _ = classify_holding_code(code_raw, entry["name"])  # 只收台股
                if tw_code:
                    entry["code"] = tw_code

                holdings.append(entry)

            print(f"{len(holdings)} 筆，日期 {tran_date}")
            return holdings, tran_date

        except Exception as e:
            print(f"失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return [], None


# ─── 被動式 ────────────────────────────────────────────────────────────────────

# 季月合約（3／6／9／12 月）的商品 → 最後結算日是該月第幾個星期五（TOPIX 是第二個星期五 SQ 日，
# 美國指數期貨是第三個星期五）。不在這裡的當台指期（每月合約、第三個星期三）。
_QUARTERLY_FRIDAY = {"TP": 2, "NQ": 3, "ES": 3, "YM": 3}


def _front_month(holdings_date: str, product: str = "TX") -> str:
    """持股日所持有的期貨近月合約年月（YYYYMM）。

    野村期貨表沒有契約月份。台指期最後交易日是每月第三個星期三（遇休市順延到下一個交易日），
    當天收盤後到期合約已結算，所以持股日在最後交易日當天或之後就是下個月的合約。
    季月商品（_QUARTERLY_FRIDAY：009812、00972 的 TOPIX，00971 的那斯達克）持股日在結算日當天
    或之後就是下一季合約（不看外國假日，結算日遇假日的那季會差一天）。
    假設基金持有近月合約；若提前轉倉，這裡會晚一期。
    """
    d = date.fromisoformat(holdings_date)
    first = d.replace(day=1)
    if product in _QUARTERLY_FRIDAY:
        while True:
            if first.month % 3 == 0:
                settle = first + timedelta(days=(4 - first.weekday()) % 7 + 7 * (_QUARTERLY_FRIDAY[product] - 1))
                if d < settle:
                    return f"{first.year}{first.month:02d}"
            first = (first + timedelta(days=32)).replace(day=1)
    last_trading = first + timedelta(days=(2 - first.weekday()) % 7 + 14)   # 第三個星期三
    while not is_tw_trading_day(last_trading):
        last_trading += timedelta(days=1)
    if d >= last_trading:
        first = (first + timedelta(days=32)).replace(day=1)
    return f"{first.year}{first.month:02d}"


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    fund_id = PASSIVE_ETFS.get(etf_code)
    if not fund_id:
        print(f"  [ERROR] 不支援的被動式 ETF：{etf_code}")
        return [], None
    try:
        resp = session.post(API_URL, headers=HEADERS, json={"FundID": fund_id, "SearchDate": None}, timeout=45)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f"  [ERROR] {etf_code} 抓取失敗：{e}")
        return [], None
    if data.get("StatusCode") == STATUS_NO_DATA:
        print(f"  [WARN] {etf_code} 官網無資料")
        return [], None

    fund_data = (data.get("Entries") or {}).get("Data") or {}
    holdings_date = _parse_date((fund_data.get("FundAsset") or {}).get("NavDate", ""))
    tables = {t.get("TableTitle"): t.get("Rows") or [] for t in fund_data.get("Table") or []}
    stock_rows = [row for title in _PASSIVE_STOCK_TABLES for row in tables.get(title, [])]
    if not holdings_date or not stock_rows:
        print(f"  [ERROR] {etf_code} 沒有日期或股票表")
        return [], None
    unknown = [t for t, rows in tables.items() if t and rows and t not in _PASSIVE_STOCK_TABLES and t != "期貨"]
    if unknown:
        print(f"  [WARN] {etf_code} 有沒處理的持股表：{'、'.join(unknown)}")

    holdings: list = []
    for row in stock_rows:              # 代號（2603、AAPL US、1306 JP）、名稱、股數、權重(%)
        if len(row) < 4:
            continue
        weight, shares = parse_number(row[3]), parse_number(row[2])
        if weight is None or round(weight, 2) <= 0:
            continue
        entry: dict = {"name": clean_holding_name(row[1]), "weight": round(weight, 2),
                       "shares": int(shares) if shares is not None else None}
        tw_code, foreign_code = classify_holding_code(row[0], entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code
        holdings.append(entry)

    for row in tables.get("期貨", []):  # 期貨代碼、期貨名稱、口數、權重(%)
        if len(row) < 4:
            continue
        product = str(row[0]).strip().upper()
        if not product:
            continue
        h = futures_holding(etf_code, row[1], parse_number(row[3]), parse_number(row[2]),
                            f"{_front_month(holdings_date, product)}{product}")
        if h:
            holdings.append(h)
    return holdings, holdings_date


def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str],
                    history_only: bool = False) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
        history_only=history_only,
    )



def _has_shares(etf_code: str, dt: str) -> bool:
    """檢查指定日期的 holdingsHistory 是否含有張數資料。"""
    json_path = ETF_DATA_DIR / f"{etf_code}.json"
    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
        snap = data.get("holdingsHistory", {}).get(dt, [])
        return any(h.get("shares") is not None for h in snap)
    except Exception:
        return False


def run_backfill(targets: list, days: int, force: bool = False) -> None:
    """補過去 N 天的 holdingsHistory。
    force=True 時：即使日期已存在，若無張數資料也重新抓取覆蓋。
    """
    today = taipei_today()
    dates = [
        (today - timedelta(days=i)).isoformat()
        for i in range(days, 0, -1)  # 由舊到新
    ]

    print(f"\n補歷史模式：過去 {days} 天（{dates[0]} ～ {dates[-1]}）{'[強制覆蓋無張數資料]' if force else ''}")

    for etf_code in targets:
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
                if force and not _has_shares(etf_code, d):
                    print(f"  {d} — 已有資料但無張數，重新抓取")
                else:
                    print(f"  {d} — 已有資料，跳過")
                    skipped += 1
                    continue

            holdings, tran_date = fetch_holdings(etf_code, search_date=d)
            if holdings:
                update_etf_json(etf_code, holdings, tran_date, history_only=True)
                filled += 1
            time.sleep(0.5)

        print(f"  補完：{filled} 天新增，{skipped} 天已存在")


def _parse_args():
    """解析 sys.argv，回傳 (targets, search_date, backfill_days)。"""
    args = sys.argv[1:]
    search_date = None
    backfill_days = None
    etf_codes = []

    force = False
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
        elif args[i] == "--force":
            force = True
            i += 1
        elif args[i].startswith("--"):
            print(f"[ERROR] 未知選項：{args[i]}")
            sys.exit(1)
        else:
            etf_codes.append(args[i])
            i += 1

    targets = etf_codes if etf_codes else list(NOMURA_ACTIVE_ETFS)
    unknown = [t for t in targets if t not in NOMURA_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(NOMURA_ACTIVE_ETFS)}")
        sys.exit(1)

    return targets, search_date, backfill_days, force


def main():
    targets, search_date, backfill_days, force = _parse_args()

    if backfill_days is not None:
        run_backfill(targets, backfill_days, force=force)
        return

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        print(f"\n[{i+1}/{len(targets)}] {etf_code}")
        holdings, tran_date = fetch_holdings(etf_code, search_date=search_date)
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
    print(f"\n野村投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
