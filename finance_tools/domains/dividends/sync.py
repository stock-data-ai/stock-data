"""
台股股利——**唯一入口**，單一來源 FinMind TaiwanStockDividend（2026-12-09 統一）。

寫兩份：
  company-financials/{code}.json  historical.dividends[]、latest.dividendFrequency（個股；公司頁股利表、AI 助理）
  dividends/calendar.json         持股頁用的精簡索引：個股從上面那份財報檔取近兩年，ETF 直接用 FinMind（ETF 沒有財報檔）

一筆股利：{year, period, sequence, cashDividend, stockDividend, totalDividend, exDividendDate, payoutDate, exRightDate}
  year 是股利所屬的會計年度（「115年第2季」→ 2026），exDividendDate 是現金除息日，payoutDate 是現金股利發放日（入帳日），
  exRightDate 是股票股利除權日（有配股才有；常跟除息日不同，富邦金 113 年 7/1 除息、9/25 除權）。
  公司公告除息日之後 FinMind 才有那一筆；董事會決議、還沒定除息日的那段沒有（使用者決定不另接觀測站）。

2026-12-09 以前有 MOPS 開放資料、CSV 歷史檔、一次性 FinMind 補檔、財報排程內的死碼四套寫入，
MOPS 那份的 payoutDate 其實是董事會決議日（AI 助理當發放日回答）。全部刪除，舊欄位 status／periodRange 一併拿掉。

排程：
  市場事件早晚兩班（market-events.yml）  除權息行事曆前後 30 天內有除息的代號
  週六（weekly-dividend-update.yml）       全部、近 2 年，補漏
  第一次建檔                               --all --years 10
"""
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from finance_tools.core.file_manager import FileManager
from finance_tools.core.roc_date import roc_year_to_ad
from finance_tools.core.timezone import taipei_today
from finance_tools.domains.dividends.etf_dividends import DIV_DIR, FetchError, fetch_rows

logger = logging.getLogger(__name__)

DATASET = "TaiwanStockDividend"
WINDOW_DAYS = 30
INDEX_YEARS = 2
MAX_FAIL_RATIO = 0.2
#: 同時查 FinMind 幾檔。時間幾乎都在等網路；SponsorPro 每小時 20,000 次，10 檔並行 2,600 檔約 2～3 分鐘。
#: 只有查詢並行，寫檔仍在主執行緒依序寫（財報檔有多支程式在寫，不在這裡另開並行寫入）
FETCH_WORKERS = 10
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
INDEX_OUT = os.path.join(REPO_ROOT, "src", "data", "dividends", "calendar.json")
EXRIGHT_FILE = os.path.join(REPO_ROOT, "src", "data", "market", "events", "exright-calendar.json")
FIN_DIR = os.path.join(REPO_ROOT, "src", "data", "layer3", "company-financials")

#: FinMind year 後綴 → (期別, 序號)
_PERIODS = {"第1季": ("第1季", 1), "第2季": ("第2季", 2), "第3季": ("第3季", 3), "第4季": ("第4季", 4),
            "前半年度": ("上半年", 1), "後半年度": ("下半年", 2), "": ("年度", 1)}
_FREQ = {"第1季": "季", "第2季": "季", "第3季": "季", "第4季": "季", "上半年": "半年", "下半年": "半年", "年度": "年"}
_LABEL = {"第1季": "Q1", "第2季": "Q2", "第3季": "Q3", "第4季": "Q4", "上半年": "H1", "下半年": "H2", "年度": ""}
#: 舊寫入留下、已經不用的欄位
_LEGACY_FIELDS = ("status", "periodRange", "boardDate")


def parse_year(year_str: str) -> Optional[Tuple[int, str, int]]:
    """「115年第2季」→ (2026, "第2季", 2)；「114年」→ (2025, "年度", 1)。ETF 的「115」（沒有「年」）回 None。"""
    m = re.fullmatch(r"(\d+)年(.*)", str(year_str or "").strip())
    if not m or m.group(2) not in _PERIODS:
        return None
    period, seq = _PERIODS[m.group(2)]
    return roc_year_to_ad(int(m.group(1))), period, seq


def _day(value) -> Optional[str]:
    s = str(value or "").strip()[:10]
    return s if len(s) == 10 and s[4] == "-" else None


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _amounts(row: Dict) -> Tuple[float, float]:
    cash = round(_num(row.get("CashEarningsDistribution")) + _num(row.get("CashStatutorySurplus")), 4)
    stock = round(_num(row.get("StockEarningsDistribution")) + _num(row.get("StockStatutorySurplus")), 4)
    return cash, stock


def to_records(rows: List[Dict]) -> List[Dict]:
    """個股的 FinMind 列 → 財報檔的股利紀錄。同一 (年度, 期別) 只留一筆（以後出現的為準）。
    用期別不用序號：「年度」與「上半年」的序號都是 1。"""
    by_key: Dict[Tuple[int, str], Dict] = {}
    for r in rows:
        parsed = parse_year(r.get("year"))
        cash, stock = _amounts(r)
        if not parsed or (cash <= 0 and stock <= 0):
            continue
        year, period, seq = parsed
        rec = {"year": year, "period": period, "sequence": seq, "cashDividend": cash, "stockDividend": stock,
               "totalDividend": round(cash + stock, 4),
               "exDividendDate": _day(r.get("CashExDividendTradingDate")) if cash > 0 else None,
               "payoutDate": _day(r.get("CashDividendPaymentDate")) if cash > 0 else None}
        if stock > 0:
            rec["exRightDate"] = _day(r.get("StockExDividendTradingDate"))
        old = by_key.get((year, period))
        # 同一期現金、股票分兩列（富邦金 113 年：7/1 除息 4.25 元、9/25 除權配股）：合併成一筆。
        # 兩列都有現金是更正重報，取後面那列
        if old and (old["cashDividend"] > 0) != (cash > 0):
            cash_row, stock_row = (old, rec) if old["cashDividend"] > 0 else (rec, old)
            rec = {**cash_row, "cashDividend": old["cashDividend"] + cash,
                   "stockDividend": round(old["stockDividend"] + stock, 4),
                   "totalDividend": round(old["cashDividend"] + cash + old["stockDividend"] + stock, 4)}
            if stock_row.get("exRightDate"):
                rec["exRightDate"] = stock_row["exRightDate"]
        by_key[(year, period)] = rec
    return sorted(by_key.values(), key=lambda d: (d["year"], d["sequence"]), reverse=True)


def merge_records(existing: List[Dict], fresh: List[Dict]) -> List[Dict]:
    """同一 (年度, 期別) 以 FinMind 為準；其他舊紀錄留著，但拿掉舊欄位。
    舊 MOPS 紀錄（有 status／periodRange）的 payoutDate 是決議日，不是發放日，一併拿掉。"""
    keys = {(d["year"], d["period"]) for d in fresh}
    kept = []
    for d in existing or []:
        if (d.get("year"), d.get("period")) in keys:
            continue
        d = dict(d)
        if "status" in d or "periodRange" in d:
            d.pop("payoutDate", None)
        for f in _LEGACY_FIELDS:
            d.pop(f, None)
        kept.append(d)
    return sorted(fresh + kept, key=lambda d: (d.get("year", 0), d.get("sequence", 1)), reverse=True)


def frequency_from_records(records: List[Dict]) -> Optional[str]:
    return _FREQ.get(records[0].get("period")) if records else None


def etf_items(rows: List[Dict]) -> List[Dict]:
    """ETF 的 FinMind 列 → 索引項目（year 只有「115」看不出期別，標籤用除息年月）。"""
    items = []
    for r in rows:
        cash, _ = _amounts(r)
        ex = _day(r.get("CashExDividendTradingDate"))
        if cash > 0 and ex:
            items.append(_compact({"label": ex[:7], "cash": cash, "ex": ex, "pay": _day(r.get("CashDividendPaymentDate"))}))
    return sorted(items, key=lambda i: i["ex"], reverse=True)


def stock_items(records: List[Dict], since_year: int) -> List[Dict]:
    return [_compact({"label": f"{d['year']}{_LABEL.get(d.get('period'), '')}", "cash": d.get("cashDividend"),
                      "stock": d.get("stockDividend") or None, "ex": d.get("exDividendDate"), "pay": d.get("payoutDate"),
                      "exr": d.get("exRightDate")})
            for d in records if d.get("year", 0) >= since_year and ((d.get("cashDividend") or 0) > 0 or (d.get("stockDividend") or 0) > 0)]


def etf_frequency(items: List[Dict], today: date) -> Optional[str]:
    """近 365 天除息幾次 → 月／季／半年／年。"""
    since = (today - timedelta(days=365)).isoformat()
    n = sum(1 for i in items if i.get("ex", "") >= since)
    return None if n == 0 else "月" if n >= 10 else "季" if n >= 4 else "半年" if n >= 2 else "年"


def _compact(item: Dict) -> Dict:
    return {k: v for k, v in item.items() if v not in (None, "")}


def _window_codes(today: date) -> List[str]:
    try:
        with open(EXRIGHT_FILE, encoding="utf-8") as f:
            events = (json.load(f) or {}).get("events") or []
    except (OSError, json.JSONDecodeError):
        return []
    lo, hi = (today - timedelta(days=WINDOW_DAYS)).isoformat(), (today + timedelta(days=WINDOW_DAYS)).isoformat()
    return sorted({e["code"] for e in events if "息" in str(e.get("kind")) and lo <= str(e.get("date")) <= hi})


def _etf_codes() -> set:
    return {n[:-5] for n in os.listdir(DIV_DIR) if n.endswith(".json")}


def _all_codes() -> List[str]:
    stocks = {n[:-5] for n in os.listdir(FIN_DIR) if n.endswith(".json")}
    return sorted(stocks | _etf_codes())


def build_index(today: date, etf_entries: Dict[str, Dict]) -> Dict:
    """個股：讀全部財報檔（這次有沒有查都一樣，資料只有財報檔一份）；ETF：沿用＋這次查到的。"""
    since_year = today.year - INDEX_YEARS
    codes = {}
    for name in sorted(os.listdir(FIN_DIR)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(FIN_DIR, name), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        items = stock_items((data.get("historical") or {}).get("dividends") or [], since_year)
        if items:
            codes[name[:-5]] = {"freq": (data.get("latest") or {}).get("dividendFrequency"), "items": items}
    codes.update(etf_entries)
    return {"generatedAt": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"), "codes": codes}


def _old_etf_entries() -> Dict[str, Dict]:
    try:
        with open(INDEX_OUT, encoding="utf-8") as f:
            old = (json.load(f) or {}).get("codes") or {}
    except (OSError, json.JSONDecodeError):
        return {}
    etfs = _etf_codes()
    return {c: v for c, v in old.items() if c in etfs}


def run_update_dividends(args):
    today = taipei_today()
    years = int(getattr(args, "years", None) or INDEX_YEARS)
    codes = list(getattr(args, "codes", None) or []) or (_all_codes() if getattr(args, "all", False) else _window_codes(today))
    start, end = date(today.year - years, 1, 1).isoformat(), (today + timedelta(days=365)).isoformat()
    logger.info(f"股利：{len(codes)} 檔，FinMind 從 {start}")

    file_mgr = FileManager()
    etfs = _etf_codes()
    etf_entries = _old_etf_entries()
    written = failed = 0

    def fetch(code):
        try:
            return code, fetch_rows(code, start, end, dataset=DATASET), None
        except FetchError as err:
            return code, None, err

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        results = pool.map(fetch, codes)  # 照原順序回來，下面依序處理
        for i, (code, rows, err) in enumerate(results, 1):
            if err is not None:
                failed += 1
                logger.warning(f"  [{code}] FinMind 失敗：{err}")
                continue
            written += _apply(code, rows, file_mgr, etfs, etf_entries, today)
            if i % 200 == 0:
                logger.info(f"  {i}/{len(codes)}")

    _finish(codes, written, failed, today, etf_entries)


def _apply(code, rows, file_mgr, etfs, etf_entries, today) -> int:
    """一檔的 FinMind 列寫進財報檔（個股）或 ETF 索引項目。回傳寫了幾個檔。"""
    if code in etfs:
        items = etf_items(rows)
        if items:
            etf_entries[code] = {"freq": etf_frequency(items, today), "items": items}
        return 0
    records = to_records(rows)
    data = file_mgr.load_financial_data(code) if records else None
    if not data:
        return 0
    hist = data.setdefault("historical", {})
    hist["dividends"] = merge_records(hist.get("dividends"), records)
    data.setdefault("latest", {})["dividendFrequency"] = frequency_from_records(hist["dividends"])
    data["dividendsUpdated"] = today.isoformat()
    return 1 if file_mgr.save_financial_data(code, data) else 0


def _finish(codes, written, failed, today, etf_entries):
    index = build_index(today, etf_entries)
    os.makedirs(os.path.dirname(INDEX_OUT), exist_ok=True)
    with open(INDEX_OUT, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    logger.info(f"OK dividends: 查 {len(codes)}、寫入 {written}、失敗 {failed}；索引 {len(index['codes'])} 檔")
    if codes and failed > len(codes) * MAX_FAIL_RATIO:
        raise SystemExit(1)


def add_parser(subparsers):
    p = subparsers.add_parser(
        "update-dividends",
        help="台股股利（FinMind 單一來源）：預設除權息行事曆前後 30 天；--all 全部；--years 往回幾年（預設 2）。")
    p.add_argument("--all", action="store_true", help="全部個股與 ETF")
    p.add_argument("--years", type=int, help=f"往回幾年（預設 {INDEX_YEARS}；第一次建檔用 10）")
    p.add_argument("codes", nargs="*", help="只跑這些代號")
    p.set_defaults(func=run_update_dividends)
    return p
