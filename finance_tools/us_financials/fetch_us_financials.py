#!/usr/bin/env python3
"""
Fetch US / JP / KR stock financial data from Yahoo Finance (yfinance).
Outputs to src/data/layer3/company-financials-{us,jp,kr}/{CODE}.json（代號用 stock_map 的寫法：NVDA、7203.JP、000660.KS）
Same schema as company-financials/{code}.json. Monetary fields are raw USD.

Non-USD companies (e.g. ASML/EUR): the reporting-currency figures are kept in each
record's `native`, and the USD fields are recomputed from them on every run with
that run's rate (`fxRateToUSD`) — all years at once, so old years never keep a stale rate.
If the rate can't be fetched, that company is skipped and its file left untouched.
Companies whose financialCurrency is TWD are skipped (already in company-financials/).

Usage:
    uv run finance_tools/us_financials/fetch_us_financials.py ARM NVDA AAPL
    uv run finance_tools/us_financials/fetch_us_financials.py --all-topics            # 美日韓全部
    uv run finance_tools/us_financials/fetch_us_financials.py --all-topics --market jp
    uv run finance_tools/us_financials/fetch_us_financials.py --all-topics --due-only   # 只抓該更新的（每週）
    uv run finance_tools/us_financials/fetch_us_financials.py 7203.JP 000660.KS
    uv run finance_tools/us_financials/fetch_us_financials.py --delay 2.0 ARM NVDA
"""

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import yfinance as yf

PROJECT_ROOT = Path(__file__).parent.parent.parent
# 這支是用 `uv run finance_tools/us_financials/fetch_us_financials.py` 直接執行的，
# sys.path[0] 是它自己的目錄，不是 repo root——不補這行就 import 不到 finance_tools。
sys.path.insert(0, str(PROJECT_ROOT))

from finance_tools.core import merge_policy  # noqa: E402
from finance_tools.core.file_manager import resolve_companies_all_path  # noqa: E402
from finance_tools.us_financials import sec_facts  # noqa: E402
LAYER3 = PROJECT_ROOT / "src" / "data" / "layer3"
OUTPUT_DIR = LAYER3 / "company-financials-us"

#: 美股代號：大寫字母，允許一段連字號（BRK-B）。台股是 4 碼數字、日韓帶 .JP／.KS／.KQ。
US_CODE_RE = re.compile(r"[A-Z]+(?:-[A-Z]+)?")
#: 日股：4 碼，新式代號第 4 碼可以是字母（285A.JP）。韓股：6 碼，可含字母（0126Z0.KS）。
JP_CODE_RE = re.compile(r"[0-9]{3}[0-9A-Z]\.JP")
KR_CODE_RE = re.compile(r"[0-9A-Z]{6}\.K[SQ]")
#: 美股名單下界（2026-09-11 實測 631）。低於此視為抓到殘缺名單——寧可整批失敗，
#: 也不要拿半份名單去跑，更不能拿它去清檔。
ROSTER_MIN_US = 400

#: 各市場：代號格式、輸出目錄、名單下界（2026-12-08 實測 jp 244、kr 218，下界約六成）。
#: 美股的輸出目錄由 `OUTPUT_DIR` 決定（測試會換掉它）。
MARKETS = {
    "us": {"re": US_CODE_RE, "dir": None, "min": ROSTER_MIN_US},
    "jp": {"re": JP_CODE_RE, "dir": LAYER3 / "company-financials-jp", "min": 150},
    "kr": {"re": KR_CODE_RE, "dir": LAYER3 / "company-financials-kr", "min": 130},
}


def output_dir(market: str) -> Path:
    return MARKETS[market]["dir"] or OUTPUT_DIR


def market_of(code: str):
    """stock_map 代號 → 市場；不是美日韓（台股、指數）回 None。"""
    for market, spec in MARKETS.items():
        if spec["re"].fullmatch(code):
            return market
    return None


def yahoo_tickers(code: str):
    """stock_map 代號 → 要試的 Yahoo 代號（同 stock_map `yahooTickers`）。韓股 KS／KQ 標錯時換另一個試。"""
    if code.endswith(".JP"):
        return [f"{code[:-3]}.T"]
    if code.endswith(".KS"):
        return [code, f"{code[:-3]}.KQ"]
    if code.endswith(".KQ"):
        return [code, f"{code[:-3]}.KS"]
    return [code]
#: 清孤兒檔的上限，與台股 `prune_financials` 同一套：單次最多 max(20, 2%)，超過視為名單殘缺。
PRUNE_MAX_RATIO = 0.02
PRUNE_MIN_ABS = 20
#: 失敗（例外）超過名單的這個比例就回非零——少數幾檔抓不到是常態，大批抓不到是出事了。
MAX_ERROR_RATIO = 0.10

# Companies that report in TWD are already covered by the Taiwan stock pipeline
SKIP_FINANCIAL_CURRENCIES = {"TWD"}

# Exchange rate cache: { "EUR": 1.08, ... }
_fx_cache: dict = {}


def write_json_atomic(path: Path, data) -> None:
    """先寫暫存檔再 os.replace，與台股 `FileManager.save_financial_data` 同一個保證：
    寫到一半失敗時，原本那份已發布的 JSON 不會被截成半個檔。
    這些檔案會發到 GitHub Pages 給 App 讀，截斷等於下游直接解析失敗。"""
    fd, temp_path = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}_", suffix=".json.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    except Exception:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise


def get_fx_rate(from_currency: str) -> float:
    """1 單位 from_currency 等於多少 USD。取不到就 **raise**，不可以當成 1。

    舊版取不到時回 1.0：日圓就被當成美元存進去（Sony 營收會變成 13 兆美元），
    而且畫面上看不出來。現在所有年度每次都用這個匯率重算，當成 1 的傷害會擴及整份檔，
    所以寧可這一家這次不更新（舊檔原封不動，下一次再試）。
    """
    if from_currency == "USD":
        return 1.0
    if from_currency in _fx_cache:
        return _fx_cache[from_currency]
    rate = yf.Ticker(f"{from_currency}USD=X").info.get("regularMarketPrice")
    if not rate or rate <= 0:
        raise RuntimeError(f"{from_currency}→USD 匯率取不到")
    _fx_cache[from_currency] = float(rate)
    return float(rate)


def _v(col, row: str):
    """Get scalar from a DataFrame column (Series), None if missing/NaN."""
    if row not in col.index:
        return None
    val = col.loc[row]
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return None
    return float(val)


def _r2(val):
    if val is None:
        return None
    return round(val, 2)


def _first_present(*values):
    """第一個「不是 None」的值。與 `or` 的差別在於 0 會被當成有效值留下來。"""
    for v in values:
        if v is not None:
            return v
    return None


def _to_usd(val, fx: float = 1.0):
    """Raw value × fx_rate → raw USD (same unit as TW financials use for NTD)."""
    if val is None:
        return None
    return round(val * fx)


#: 金額欄位。**原幣**存在每筆紀錄的 `native` 裡、永遠不動；同名的美元欄位每次執行都用
#: 當次匯率從原幣重算（`apply_fx`），**所有年度一起算**。
#:
#: 為什麼不直接只存原幣：App 顯示金額時只有「億／兆」，沒有幣別；已上架的舊版 App 又改不到，
#: 日圓直接存進去會被讀成美元（Sony 營收 13 兆日圓 → 畫面上的「13 兆」）。
#: 為什麼不只存美元：累積合併後，掉出 yfinance 4 年視窗的舊年度會停在當時的匯率，
#: 跟新年度的匯率不同，長期圖表就會出現「匯率造成的假成長」。兩份都存，兩個問題都沒有。
#: EPS 與各項 margin 不在這裡：EPS 一直是原幣（每股）、margin 是比率，都跟匯率無關。
MONEY_FIELDS = ("revenue", "grossProfit", "operatingIncome", "netIncome")

#: 2026-12-08 起多抓的金額欄位（同樣原幣在 `native`、美元每次重算）。來源沒給就**不寫這個鍵**，
#: 不補 null，舊檔與沒資料的公司長相不變。
#: **名稱、正負號、定義跟台股 `company-financials` 同名欄位一致**（stock_map `QuarterlyFinancialData`），
#: 前端成長品質、財務健康等同一份元件四個市場共用，不另寫海外版：
#:   capex 支出為負數、fcf＝ocf＋capex、incomeTax 費用為正數、inventory／accountsReceivable 是期末餘額。
#: 台股沒有的三個（研發、期末現金、有息負債）用新名稱。
EXTRA_MONEY_FIELDS = (
    "preTaxIncome", "incomeTax", "researchAndDevelopment",  # 損益表
    "ocf", "capex", "fcf",  # 現金流量表
    "accountsReceivable", "inventory", "cashAndEquivalents", "totalDebt",  # 資產負債表（期末餘額）
)
#: 比率欄位（跟匯率無關，不在 native）：流動比率、負債比率（％，同台股）、存貨天數
EXTRA_RATIO_FIELDS = ("currentRatio", "debtRatio", "inventoryDays")


def _round(val):
    return None if val is None else round(val)


def _income_row(col):
    """一個期別的損益 → 紀錄（美元欄位先留空，由 `apply_fx` 填）。沒有營收就回 None。"""
    # 2026-12-08 起 Yahoo 多數公司不再給 "Total Revenue"。退路順序：
    #   1. 毛利＋營業成本——跟 SEC 申報的總營收一致（HLT、SNAP、TEAM、SEDG 實測）
    #   2. "Operating Revenue"——**只是部分營收**：HLT 只有管理費 12.9 億，總營收 33.2 億；
    #      直接拿它當營收，毛利率會算成超過 80%。只在沒有毛利或成本時才用
    gross_profit = _v(col, "Gross Profit")
    cost = _v(col, "Cost Of Revenue")
    revenue = _first_present(
        _v(col, "Total Revenue"),
        gross_profit + cost if gross_profit is not None and cost is not None else None,
        _v(col, "Operating Revenue"))
    if revenue is None:
        return None
    op_income = _v(col, "Operating Income")
    net_income = _v(col, "Net Income")
    eps = _first_present(_v(col, "Diluted EPS"), _v(col, "Basic EPS"))
    return _finish_row(revenue, gross_profit, op_income, net_income, eps)


def _finish_row(revenue, gross_profit, op_income, net_income, eps):
    """一期損益 → 紀錄（Yahoo、SEC 共用）。美元欄位先留空，由 `apply_fx` 填。"""
    native = {"revenue": revenue, "grossProfit": gross_profit,
              "operatingIncome": op_income, "netIncome": net_income}
    return {
        **{f: None for f in MONEY_FIELDS},   # 先佔位，維持既有檔案的欄位順序
        "eps": _r2(eps),                     # 原幣（每股），幣別見檔案頂層 financialCurrency
        "grossMargin": _r2(gross_profit / revenue * 100) if gross_profit and revenue else None,
        "operatingMargin": _r2(op_income / revenue * 100) if op_income and revenue else None,
        "netMargin": _r2(net_income / revenue * 100) if net_income and revenue else None,
        "native": {f: _round(v) for f, v in native.items()},
    }


def apply_fx(rows, fx: float):
    """用同一個匯率把每筆的原幣金額換成美元，寫進同名欄位。回傳 rows 本身。

    沒有 `native` 的紀錄（2026-09-11 以前寫入的）無從重算，原樣保留。
    """
    for row in rows or []:
        native = row.get("native")
        if not native:
            continue
        for field in MONEY_FIELDS:
            row[field] = _to_usd(native.get(field), fx)
        for field in EXTRA_MONEY_FIELDS:
            if native.get(field) is not None:
                row[field] = _to_usd(native[field], fx)
    return rows


def _col_for(df, date):
    """在另一張報表裡找同一個期末日的欄；沒有回 None。"""
    if df is None or getattr(df, "empty", True):
        return None
    for col in df.columns:
        if col.date() == date.date():
            return df[col]
    return None


def _ratio(num, den):
    return round(num / den * 100, 2) if num is not None and den else None


def add_extras(row, date, income_col, cash_df, balance_df, period_days: float):
    """把稅前淨利、所得稅、研發、現金流、資產負債表欄位補進一筆紀錄的 `native`，並算比率。"""
    native = row["native"]
    cf = _col_for(cash_df, date)
    bs = _col_for(balance_df, date)
    cv = (lambda k: _v(cf, k)) if cf is not None else (lambda k: None)
    bv = (lambda k: _v(bs, k)) if bs is not None else (lambda k: None)
    ocf = cv("Operating Cash Flow")
    capex = cv("Capital Expenditure")
    if capex is not None:
        capex = -abs(capex)  # 支出為負數，同台股
    found = {
        "preTaxIncome": _v(income_col, "Pretax Income"),
        "incomeTax": _v(income_col, "Tax Provision"),
        "researchAndDevelopment": _v(income_col, "Research And Development"),
        "ocf": ocf,
        "capex": capex,
        # 同台股定義 ocf＋capex；兩個有缺才退回 Yahoo 自己算的
        "fcf": ocf + capex if ocf is not None and capex is not None else cv("Free Cash Flow"),
        "accountsReceivable": _first_present(bv("Accounts Receivable"), bv("Receivables")),
        "inventory": bv("Inventory"),
        "cashAndEquivalents": _first_present(
            bv("Cash And Cash Equivalents"), bv("Cash Cash Equivalents And Short Term Investments")),
        "totalDebt": bv("Total Debt"),
    }
    for field, val in found.items():
        if val is not None:
            native[field] = _round(val)
    ratios = {
        "currentRatio": _ratio(bv("Current Assets"), bv("Current Liabilities")),  # 銀行沒有流動資產負債，不寫
        "debtRatio": _ratio(bv("Total Liabilities Net Minority Interest"), bv("Total Assets")),
    }
    cost = _v(income_col, "Cost Of Revenue")
    if native.get("inventory") and cost and cost > 0:
        ratios["inventoryDays"] = round(native["inventory"] / cost * period_days, 1)
    for field, val in ratios.items():
        if val is not None:
            row[field] = val
    return row


def _statement(ticker_obj, name):
    """取報表；抓不到（例外）當作沒有，不讓附加欄位拖垮整家。"""
    try:
        return getattr(ticker_obj, name)
    except Exception:
        return None


#: 期別標示的基準。`fiscal`＝公司自己的會計年度／季度（NVDA 2026/7 那季是 FY2027 Q2）。
#: 2026-10-12 以前用期末日的**西元年與西元季**（同一季標成 2026 Q3），跟財報、法說會對不上，
#: 而且會計年度不在 12 月結束的公司，「年度」與「該年的四季」湊不起來。舊檔沒有這個標記，
#: 合併時舊的季度紀錄直接丟掉重建（見 `merge_us_output`）。
PERIOD_BASIS = "fiscal"


def _month_end_of(date):
    """期末日 → 所屬月份 (year, month)。52／53 週制的期末會落在下個月初
    （AVGO 2025-11-02、NVDA 有幾年是 2 月初），月初 7 日內算前一個月。"""
    year, month = date.year, date.month
    if date.day <= 7:
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return year, month


def fiscal_year_end_month(info, annual_df=None) -> int:
    """會計年度結束月份。優先用 info 的 lastFiscalYearEnd，其次用年報欄位的期末日，都沒有就當 12 月。"""
    ts = (info or {}).get("lastFiscalYearEnd")
    if ts:
        try:
            return _month_end_of(datetime.fromtimestamp(int(ts), tz=timezone.utc))[1]
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    if annual_df is not None and not annual_df.empty:
        return _month_end_of(annual_df.columns[0])[1]
    return 12


def fiscal_period(date, fye_month: int):
    """期末日 → (會計年度, 會計季度)。會計年度以「結束那年」命名（NVDA 2026/1 結束的是 FY2026）。"""
    year, month = _month_end_of(date)
    fiscal_year = year if month <= fye_month else year + 1
    months_to_fye = (fye_month - month) % 12
    return fiscal_year, 4 - months_to_fye // 3


def _period_end(date) -> str:
    return date.strftime("%Y-%m-%d")


def build_annual(ticker_obj, fye_month: int = 12):
    df = ticker_obj.income_stmt
    if df is None or df.empty:
        return []
    cash_df, balance_df = _statement(ticker_obj, "cashflow"), _statement(ticker_obj, "balance_sheet")

    rows = []
    for col in df.columns:
        row = _income_row(df[col])
        if row is not None:
            add_extras(row, col, df[col], cash_df, balance_df, 365)
            rows.append({"year": fiscal_period(col, fye_month)[0], "periodEnd": _period_end(col), **row})

    rows.sort(key=lambda x: x["year"], reverse=True)
    return fill_revenue_yoy(rows)


def fill_revenue_yoy(annual):
    """年營收年增率：用**原幣**、只跟**前一個年度**比（中間缺年就不算）。

    合併後也要再跑一次：yfinance 只給 4 年，最舊那年在抓取當下沒有前一年可比；
    累積下來之後前一年就在檔裡了，這時才補得出來。沒有原幣的舊紀錄維持原值。
    """
    by_year = {a["year"]: a for a in annual or []}
    for row in annual or []:
        prev = by_year.get(row["year"] - 1)
        cur_rev = (row.get("native") or {}).get("revenue")
        prev_rev = ((prev or {}).get("native") or {}).get("revenue")
        if cur_rev and prev_rev:
            row["revenueYoY"] = round((cur_rev / prev_rev - 1) * 100, 1)
    return annual


def build_quarterly(ticker_obj, fye_month: int = 12):
    df = ticker_obj.quarterly_income_stmt
    if df is None or df.empty:
        return []
    cash_df = _statement(ticker_obj, "quarterly_cashflow")
    balance_df = _statement(ticker_obj, "quarterly_balance_sheet")

    rows = []
    for col in df.columns:
        row = _income_row(df[col])
        if row is not None:
            add_extras(row, col, df[col], cash_df, balance_df, 91.25)
            fiscal_year, fiscal_quarter = fiscal_period(col, fye_month)
            rows.append({"year": fiscal_year, "quarter": fiscal_quarter, "periodEnd": _period_end(col), **row})

    rows.sort(key=lambda x: (x["year"], x["quarter"]), reverse=True)
    return fill_quarterly_yoy(rows)


def fill_quarterly_yoy(quarterly):
    """單季營收年增率：跟**去年同一個會計季度**比、用原幣（匯率變動不算成長）。"""
    by_key = {(q["year"], q["quarter"]): q for q in quarterly or []}
    for row in quarterly or []:
        prev = by_key.get((row["year"] - 1, row["quarter"]))
        cur_rev = (row.get("native") or {}).get("revenue")
        prev_rev = ((prev or {}).get("native") or {}).get("revenue")
        if cur_rev and prev_rev:
            row["revenueYoY"] = round((cur_rev / prev_rev - 1) * 100, 1)
    return quarterly


#: SEC 與 Yahoo 同一季營收差超過這個比例就在 log 記一筆（`SEC_DIFF`），供人工抽查。
#: **只記不換**：SEC 是官方申報，Yahoo 錯的機會更大（HLT 只給管理費當營收）
SEC_REVENUE_TOLERANCE = 0.03


def _sec_row(raw, fye_month: int, quarter: bool):
    """sec_facts 的一期原始數字 → 跟 Yahoo 同格式的紀錄（欄位、正負號、比率同 `add_extras`）。"""
    end = datetime.strptime(raw["end"], "%Y-%m-%d")
    revenue = raw["revenue"]
    cost = raw.get("costOfRevenue")
    gross = raw.get("grossProfit", revenue - cost if cost is not None else None)
    row = _finish_row(revenue, gross, raw.get("operatingIncome"), raw.get("netIncome"), raw.get("eps"))
    native = row["native"]
    capex = -abs(raw["capex"]) if raw.get("capex") is not None else None
    found = {
        "preTaxIncome": raw.get("preTaxIncome"), "incomeTax": raw.get("incomeTax"),
        "researchAndDevelopment": raw.get("researchAndDevelopment"),
        "ocf": raw.get("ocf"), "capex": capex,
        "fcf": raw["ocf"] + capex if raw.get("ocf") is not None and capex is not None else None,
        "accountsReceivable": raw.get("accountsReceivable"), "inventory": raw.get("inventory"),
        "cashAndEquivalents": raw.get("cashAndEquivalents"),
    }
    for field, val in found.items():
        if val is not None:
            native[field] = _round(val)
    ratios = {
        "currentRatio": _ratio(raw.get("assetsCurrent"), raw.get("liabilitiesCurrent")),
        "debtRatio": _ratio(raw.get("liabilities"), raw.get("assets")),
    }
    if native.get("inventory") and cost and cost > 0:
        ratios["inventoryDays"] = round(native["inventory"] / cost * (91.25 if quarter else 365), 1)
    for field, val in ratios.items():
        if val is not None:
            row[field] = val
    year, q = fiscal_period(end, fye_month)
    head = {"year": year, "quarter": q} if quarter else {"year": year}
    return {**head, "periodEnd": raw["end"], **row}


def _fill_from(rows, other, key):
    """SEC 沒有的欄位（有息負債、部分公司的研發等）用 Yahoo 同一期的補上。"""
    by_key = {key(r): r for r in other or []}
    for row in rows:
        o = by_key.get(key(row))
        if not o:
            continue
        native, o_native = row["native"], o.get("native") or {}
        for field in (*MONEY_FIELDS, *EXTRA_MONEY_FIELDS):
            if native.get(field) is None and o_native.get(field) is not None:
                native[field] = o_native[field]
        for field in (*EXTRA_RATIO_FIELDS, "eps"):
            if row.get(field) is None and o.get(field) is not None:
                row[field] = o[field]
        # 補進來的毛利、營業利益要重算比率（分母一律用 SEC 的營收）
        rev = native.get("revenue")
        for margin, field in (("grossMargin", "grossProfit"), ("operatingMargin", "operatingIncome"),
                              ("netMargin", "netIncome")):
            if row.get(margin) is None and native.get(field) and rev:
                row[margin] = _r2(native[field] / rev * 100)
    return rows


def overlay_sec(sec_periods, annual, quarterly, fye_month: int):
    """SEC 的季報、年報當主體，Yahoo 補缺欄位。回傳 (annual, quarterly, 用了 SEC 沒有, note)；
    沒有 SEC 資料時原樣回傳 Yahoo。與 Yahoo 最新同一季營收差太多只記在 note，照用 SEC。
    """
    if not sec_periods:
        return annual, quarterly, False, ""
    sec_annual = [_sec_row(r, fye_month, quarter=False) for r in sec_periods[0]]
    sec_quarterly = [_sec_row(r, fye_month, quarter=True) for r in sec_periods[1]]
    if not sec_quarterly:
        return annual, quarterly, False, ""
    qkey = lambda r: (r["year"], r["quarter"])  # noqa: E731
    sec_by_key = {qkey(r): r for r in sec_quarterly}
    diff_note = ""
    for yq in quarterly:  # 新→舊，第一個兩邊都有的季拿來對
        sq = sec_by_key.get(qkey(yq))
        y_rev, s_rev = (yq.get("native") or {}).get("revenue"), sq and sq["native"].get("revenue")
        if sq and y_rev and s_rev:
            if abs(s_rev - y_rev) > abs(y_rev) * SEC_REVENUE_TOLERANCE:
                diff_note = (f" [SEC_DIFF FY{yq['year']}Q{yq['quarter']} 營收 SEC {s_rev/1e8:,.1f} 億、"
                             f"Yahoo {y_rev/1e8:,.1f} 億，以 SEC 為準]")
            break
    # Yahoo 比 SEC 新的季（SEC 還沒進來）保留
    sec_keys = set(sec_by_key)
    newer = [r for r in quarterly if qkey(r) not in sec_keys and qkey(r) > max(sec_keys)]
    quarterly = newer + _fill_from(sec_quarterly, quarterly, qkey)
    annual = _fill_from(sec_annual, annual, lambda r: r["year"]) or annual
    apply_fx(annual, 1.0)
    apply_fx(quarterly, 1.0)
    return (fill_revenue_yoy(annual), fill_quarterly_yoy(quarterly), True,
            f" [SEC {len(sec_quarterly)} 季]{diff_note}")


def sec_periods_for(code: str):
    """美股代號 → sec_facts 的 (年度, 單季)；不是 SEC 定期申報者或抓不到回 None（照舊 Yahoo）。"""
    cik = sec_facts.cik_of(code)
    if not cik:
        return None
    return sec_facts.periods_from_facts(sec_facts.fetch_facts(cik), datetime.now(tz=timezone.utc).date())


def build_output(code: str, ticker_obj, sec_periods=None):
    info = ticker_obj.info or {}
    fin_currency = info.get("financialCurrency") or "USD"

    if fin_currency in SKIP_FINANCIAL_CURRENCIES:
        return None, f"skip ({fin_currency} covered by TW pipeline)"

    fx = get_fx_rate(fin_currency)
    fx_note = f" [fx {fin_currency}→USD={fx:.4f}]" if fin_currency != "USD" else ""

    fye_month = fiscal_year_end_month(info, ticker_obj.income_stmt)
    annual = apply_fx(build_annual(ticker_obj, fye_month), fx)
    quarterly = apply_fx(build_quarterly(ticker_obj, fye_month), fx)

    if not annual and not quarterly:
        return None, "no financial data"

    # 美股 10-K／10-Q 申報者：季報、年報以 SEC 為主（長歷史、官方數字），只有報表幣別是美元時才疊
    used_sec, sec_note = False, ""
    if sec_periods and fin_currency == "USD":
        annual, quarterly, used_sec, sec_note = overlay_sec(sec_periods, annual, quarterly, fye_month)
    fx_note += sec_note

    # 「最新財務概況」的每個數字都取**同一個期別**：有季報就是最新一季，沒有才退回最新年度。
    # 2026-10-12 以前混用三種期別——單季營收、年度年增率、info 的近四季（TTM）毛利率——
    # 畫面標題寫「單季」，讀者會以為全部是同一季。
    period = quarterly[0] if quarterly else annual[0]

    # marketCap 是交易幣別（美股 USD、日股 JPY、韓股 KRW），跟報表幣別不一定相同
    trade_currency = info.get("currency") or "USD"
    market_cap = _to_usd(info.get("marketCap"),
                         fx if trade_currency == fin_currency else get_fx_rate(trade_currency))

    latest = {
        "year": period.get("year"),
        "quarter": period.get("quarter"),
        "revenue": period.get("revenue"),
        "yoy": period.get("revenueYoY"),
        "grossMargin": period.get("grossMargin"),
        "operatingMargin": period.get("operatingMargin"),
        "netMargin": period.get("netMargin"),
        "eps": period.get("eps"),
        "pe": _r2(info.get("trailingPE")),
        "pb": _r2(info.get("priceToBook")),
        "marketCap": market_cap,
    }

    result = {
        "companyCode": code,
        "companyName": info.get("longName") or info.get("shortName") or code,
        "latest": latest,
        "historical": {
            "annual": annual,
            "quarterly": quarterly,
        },
        "lastUpdated": datetime.now(tz=timezone.utc).strftime("%Y-%m-%d"),
        "dataQuality": "medium",
        "dataSource": "sec-edgar+yahoo-finance" if used_sec else "yahoo-finance",
        "periodBasis": PERIOD_BASIS,
        "fiscalYearEndMonth": fye_month,
        # 報表幣別要存下來。累積合併之後，若某公司改了報表幣別（例如 EUR→USD），
        # 舊年度是用舊匯率換算的，跟新年度併在一起就是兩種幣別混在同一個檔裡，
        # 而且看不出來。存了才擋得掉——見 `merge_us_output`。
        "financialCurrency": fin_currency,
        # 這次換算用的匯率（1 單位 financialCurrency = ? USD）。合併時用它把舊年度一起重算。
        "fxRateToUSD": fx,
    }
    next_earnings = next_earnings_date(ticker_obj)
    if next_earnings:
        result["nextEarningsDate"] = next_earnings
    return result, fx_note


def next_earnings_date(ticker_obj):
    """Yahoo 行事曆上的下次財報日（YYYY-MM-DD）；沒有或抓不到回 None。

    Yahoo 給的多半是預估日（公司還沒宣布時用去年同期推），只能當「大約何時」看。
    """
    try:
        cal = ticker_obj.calendar
        dates = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if dates:
            return min(dates).strftime("%Y-%m-%d")
    except Exception:
        pass
    return None


def merge_us_output(existing, fresh):
    """把這次抓到的併進既有檔案，而不是整檔覆寫。

    2026-09-10 之前是覆寫：yfinance 給幾年就是幾年（實測 201 檔**全部**恰好
    4 年年報、5 個季度），而且來源只回半套（有 annual、沒 quarterly）時，
    既有的 quarterly 會被清空。改成與台股同一套 `merge_by_key`：
    同期間取新、視窗外的舊期間保留、這次沒抓到就原樣留著。

    合併完再用這次的匯率把**所有年度**從原幣重算成美元（`apply_fx`），
    所以留下來的舊年度不會停在當年抓取時的匯率。
    """
    if not existing:
        return fresh

    old_currency = existing.get("financialCurrency")
    new_currency = fresh.get("financialCurrency")
    if old_currency and new_currency and old_currency != new_currency:
        # 幣別換了就不能併——舊年度的原幣是另一種貨幣，用新幣別的匯率重算會錯。
        # 整份重建（就是 2026-09-10 以前的行為），讓所有年度回到同一個幣別。
        print(f" [報表幣別 {old_currency}→{new_currency}，整份重建]", end="")
        return fresh

    merged = dict(existing)
    merged.update({k: v for k, v in fresh.items() if k != "historical"})

    old_hist = existing.get("historical") or {}
    if existing.get("periodBasis") != fresh.get("periodBasis"):
        # 舊檔的季度是西元季（NVDA FY27 Q2 存成 2026 Q3），跟新標示合併會變成同一季兩筆。
        # 舊紀錄沒存期末日，無從換算，季度整段丟掉以這次抓到的為準（yfinance 本來就給 5 季，
        # 舊檔多半也只有 5～6 季）。年報的年度兩種標示只在 52／53 週制的邊界才不同，一併重建。
        print(" [期別改為會計年度，季度與年度重建]", end="")
        old_hist = {}
    new_hist = fresh.get("historical") or {}
    merged["historical"] = {
        "annual": merge_policy.merge_by_key(
            old_hist.get("annual"), new_hist.get("annual"), key=lambda a: a["year"]),
        "quarterly": merge_policy.merge_by_key(
            old_hist.get("quarterly"), new_hist.get("quarterly"),
            key=lambda q: (q["year"], q["quarter"])),
    }
    _carry_extras(old_hist.get("annual"), merged["historical"]["annual"], lambda a: a["year"])
    _carry_extras(old_hist.get("quarterly"), merged["historical"]["quarterly"],
                  lambda q: (q["year"], q["quarter"]))
    if "nextEarningsDate" not in fresh:
        # 這次沒抓到就拿掉舊的，不留可能已經過去的日期
        merged.pop("nextEarningsDate", None)
    fx = fresh.get("fxRateToUSD")
    if fx:
        apply_fx(merged["historical"]["annual"], fx)
        apply_fx(merged["historical"]["quarterly"], fx)
    fill_revenue_yoy(merged["historical"]["annual"])
    fill_quarterly_yoy(merged["historical"]["quarterly"])
    return merged


def _carry_extras(old_rows, merged_rows, key):
    """同一期這次沒抓到的附加欄位（現金流、資產負債表晚出或這次失敗），沿用舊紀錄的。"""
    old_by_key = {key(r): r for r in old_rows or []}
    for row in merged_rows or []:
        old = old_by_key.get(key(row))
        if not old or old is row:
            continue
        native, old_native = row.get("native"), old.get("native") or {}
        if native is None:
            continue
        for field in EXTRA_MONEY_FIELDS:
            if field not in native and old_native.get(field) is not None:
                native[field] = old_native[field]
        for field in EXTRA_RATIO_FIELDS:
            if field not in row and field in old:
                row[field] = old[field]


def load_existing(path: Path):
    """讀既有檔；不存在或讀不回來（損壞）都回 `{}`，也就是整檔重建。

    與台股不同，這裡損壞就直接重建：美股只有這一支寫入者，沒有「其他人要退開」的問題；
    代價是視窗外累積的舊年度會跟著壞檔一起丟失（要救就從 git 拿上一版）。
    """
    if not path.exists():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        print(f" [既有檔損壞 {e}；改為整檔重建]", end="")
        return {}


def load_roster(market: str):
    """一個市場的名單：stock_map `companies-all.json` 裡該市場的代號（不含 ETF）。規則同 `load_us_roster`。"""
    if market == "us":
        return load_us_roster()
    spec = MARKETS[market]
    path = resolve_companies_all_path()
    if path is None:
        raise RuntimeError("找不到 companies-all.json。CI 應先執行 .github/actions/fetch-roster。")
    with open(path, encoding="utf-8") as f:
        roster = json.load(f)
    codes = sorted(c for c, d in roster.items()
                   if spec["re"].fullmatch(c) and not (d or {}).get("isETF"))
    if len(codes) < spec["min"]:
        raise RuntimeError(f"companies-all.json {market} 只有 {len(codes)} 檔（下界 {spec['min']}），"
                           "疑似抓到殘缺檔，本次不處理任何公司。")
    return codes


def load_us_roster():
    """美股名單：stock_map `companies-all.json` 裡的美股代號（＝有題材分析的美股）。

    **2026-09-11 以前讀的是 `us-tickers.json`**——5/27 建爬蟲時手寫的 198 檔，之後沒人維護。
    後來陸續新增分析的 **432 家美股從來沒抓過財報**：公司頁財報分頁、AI 分析的基本面、
    持股健檢全部是「無資料」，而且沒有任何錯誤訊息。台股 2026-09-09 踩過同一個坑
    （掃目錄當名單），規則一樣：**名單一律讀 stock_map，儲存目錄不是名單，手寫清單也不是。**

    名單缺席或殘缺時直接拋出，不退回任何備用清單——那等於把病根接回去。
    """
    path = resolve_companies_all_path()
    if path is None:
        raise RuntimeError("找不到 companies-all.json。CI 應先執行 .github/actions/fetch-roster。")
    with open(path, encoding="utf-8") as f:
        roster = json.load(f)
    codes = sorted(c for c, d in roster.items()
                   if US_CODE_RE.fullmatch(c) and not (d or {}).get("isETF"))
    if len(codes) < ROSTER_MIN_US:
        raise RuntimeError(f"companies-all.json 美股只有 {len(codes)} 檔（下界 {ROSTER_MIN_US}），"
                           "疑似抓到殘缺檔，本次不處理任何公司。")
    return codes


def prune_orphans(roster_codes, dry_run: bool = False, out_dir: Path = None):
    """刪掉不在名單上的財報檔（下市、移出所有題材、當初誤建的測試檔）。回傳被刪的代號。
    `out_dir` 是該市場的目錄，預設美股。

    與台股 `prune_financials` 同一個政策：不留墓碑、單次上限 max(20, 2%)，超過就整批不刪。
    """
    out_dir = out_dir or OUTPUT_DIR
    on_disk = {p.name[:-5] for p in out_dir.glob("*.json")}
    orphans = sorted(on_disk - set(roster_codes))
    cap = max(PRUNE_MIN_ABS, int(len(on_disk) * PRUNE_MAX_RATIO))
    if len(orphans) > cap:
        print(f"[prune] 不在名單上的有 {len(orphans)} 檔，超過單次上限 {cap}，疑似名單殘缺，本次不刪")
        return []
    for code in orphans:
        if not dry_run:
            (out_dir / f"{code}.json").unlink()
        print(f"[prune] {'(dry-run) 會刪' if dry_run else '刪除'} {code}（不在 companies-all.json）")
    return orphans


def fetch_one(code: str):
    """抓一家；韓股 KS／KQ 標錯時換另一個試。回傳 (result, note, SEC 這次失敗沒有)。"""
    tickers = yahoo_tickers(code)
    sec_periods, sec_failed = None, False
    if market_of(code) == "us":
        try:
            sec_periods = sec_periods_for(code)
        except Exception as e:  # SEC 失敗不擋 Yahoo；由 run_market 決定要不要保留上次的 SEC 歷史
            sec_failed = True
            sec_err = f" [SEC 失敗 {str(e)[:60]}]"
    result, note = None, "no financial data"
    for yt in tickers:
        result, note = build_output(code, yf.Ticker(yt), sec_periods)
        if result is not None or note != "no financial data":
            break
    if sec_failed:
        note += sec_err
    return result, note, sec_failed


def keep_sec_history(existing, fresh):
    """SEC 這次連不上、既有檔是 SEC 來源：季報年報**原樣保留**，只更新 Yahoo 負責的估值與財報日。

    不這樣做的話，最近幾季會被 Yahoo 的數字蓋掉，同一份檔混兩種來源，下週 SEC 好了又換回來。
    """
    merged = dict(existing)
    fresh_latest = fresh.get("latest") or {}
    merged["latest"] = {**(existing.get("latest") or {}),
                        **{k: fresh_latest.get(k) for k in ("pe", "pb", "marketCap")}}
    if fresh.get("nextEarningsDate"):
        merged["nextEarningsDate"] = fresh["nextEarningsDate"]
    else:
        merged.pop("nextEarningsDate", None)
    merged["lastUpdated"] = fresh.get("lastUpdated", existing.get("lastUpdated"))
    return merged


#: 最新一季的季末超過這麼多天、還沒有下一季，就算「該抓了」。一季約 91 天，
#: 沒有公司會在新一季結束 4 天內就公布，所以 95 天前不會白抓；之後到新一季進來前每週都抓。
STALE_QUARTER_DAYS = 95
#: 只有年報的公司（部分半年報、年報制的海外公司）：年度結束超過這麼多天才算該抓。
STALE_ANNUAL_DAYS = 365 + 95


def _days_since(date_str, today) -> int:
    try:
        return (today - datetime.strptime(date_str, "%Y-%m-%d").date()).days
    except (TypeError, ValueError):
        return 10**6  # 沒有日期或格式壞了：當成很久以前，抓


def is_due(path: Path, today) -> tuple[bool, str]:
    """這家這週該不該抓（`--due-only`）。回傳 (要不要, 原因)。

    該抓：沒有檔、檔讀不回來、Yahoo 行事曆上的財報日已經到了、最新一季的季末已超過
    `STALE_QUARTER_DAYS`（下一季該出了還沒進來）。其餘這週不抓，等每月全量重抓更新市值與本益比。
    """
    if not path.exists():
        return True, "新公司"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return True, "檔案讀不回來"
    next_date = data.get("nextEarningsDate")
    if next_date and _days_since(next_date, today) >= 0:
        return True, f"財報日 {next_date} 已到"
    hist = data.get("historical") or {}
    quarterly = hist.get("quarterly") or []
    if quarterly:
        latest_end = max((q.get("periodEnd") or "") for q in quarterly)
        if _days_since(latest_end, today) > STALE_QUARTER_DAYS:
            return True, f"最新一季 {latest_end} 之後還沒進來"
        return False, ""
    annual = hist.get("annual") or []
    latest_end = max(((a.get("periodEnd") or "") for a in annual), default="")
    if _days_since(latest_end, today) > STALE_ANNUAL_DAYS:
        return True, f"最新年度 {latest_end or '—'} 之後還沒進來"
    return False, ""


def due_codes(codes, out_dir: Path, today):
    """名單裡這週該抓的；印出各原因的家數。"""
    picked, reasons = [], {}
    for code in codes:
        due, why = is_due(out_dir / f"{code}.json", today)
        if due:
            picked.append(code)
            key = why.split(" ")[0] if why.startswith(("財報日", "最新")) else why
            reasons[key] = reasons.get(key, 0) + 1
    print(f"  到期 {len(picked)}/{len(codes)} 檔：" + ("、".join(f"{k} {v}" for k, v in reasons.items()) or "無"))
    return picked


def run_market(market: str, codes, delay: float, all_topics: bool, roster=None) -> int:
    """抓 `codes`；`roster` 是完整名單（清孤兒用，只抓到期的時候 codes 只是其中一部分）。"""
    out_dir = output_dir(market)
    out_dir.mkdir(parents=True, exist_ok=True)

    ok = skipped = errors = 0
    for i, code in enumerate(codes):
        print(f"[{market} {i+1}/{len(codes)}] {code} ...", end="", flush=True)
        try:
            result, note, sec_failed = fetch_one(code)

            if result is None:
                print(f" SKIP {note}")
                skipped += 1
            else:
                out = out_dir / f"{code}.json"
                existing = load_existing(out)
                if sec_failed and str(existing.get("dataSource", "")).startswith("sec"):
                    write_json_atomic(out, keep_sec_history(existing, result))
                    note += " [保留上次的 SEC 季報年報]"
                else:
                    write_json_atomic(out, merge_us_output(existing, result))
                rev = result["latest"].get("revenue")
                gm = result["latest"].get("grossMargin")
                n = len(result["historical"]["annual"])
                rev_b = round(rev / 1e9, 2) if rev else None
                print(f" OK  rev={rev_b}B USD  gm={gm}%  {n}yr{note}")
                ok += 1

        except Exception as e:
            print(f" ERROR: {e}")
            errors += 1

        if i + 1 < len(codes):
            time.sleep(delay)

    print(f"\nDone [{market}]: {ok} saved, {skipped} skipped, {errors} errors → {out_dir}")

    # 一檔都沒寫成卻回報成功，等於 CI 永遠綠燈、沒有人會知道資料停更了。
    # `skipped` 是正常的（TWD 報表由台股管線負責、或該檔真的沒有財報），
    # 所以判準是「有東西要處理，卻一個都沒成功」。
    if codes and ok == 0:
        print(f"FAILED [{market}]: {len(codes)} 檔都沒有寫入（skipped {skipped} / errors {errors}）")
        return 1

    # 名單模式才清孤兒：手動指定幾檔時，其餘的檔不在 codes 裡是正常的。
    # 放在「至少有寫成」之後——整批失敗時不動任何既有檔。
    if all_topics:
        prune_orphans(roster if roster is not None else codes, out_dir=out_dir)

    if errors > len(codes) * MAX_ERROR_RATIO:
        print(f"FAILED [{market}]: {errors}/{len(codes)} 檔抓取失敗，超過 {MAX_ERROR_RATIO:.0%}"
              "（已成功的照常寫入，但這不是正常的零星失敗）")
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description="Fetch US / JP / KR financials → JSON")
    parser.add_argument("codes", nargs="*", help="stock_map 代號（NVDA、7203.JP、000660.KS）")
    parser.add_argument("--all-topics", action="store_true",
                        help="名單上所有公司（stock_map companies-all.json），並清掉不在名單上的舊檔")
    parser.add_argument("--market", choices=sorted(MARKETS), action="append",
                        help="只跑這些市場（可重複）；預設美日韓全部。只對 --all-topics 有效")
    parser.add_argument("--due-only", action="store_true",
                        help="只抓該更新的（新公司、財報日已到、最新一季過期），見 is_due。只對 --all-topics 有效")
    parser.add_argument("--delay", type=float, default=1.5, help="Delay between requests (s)")
    args = parser.parse_args()

    status = 0
    rosters = {}
    if args.all_topics:
        # 一個市場名單殘缺只停那個市場，其他市場照跑；最後回非零
        by_market = {}
        for m in args.market or list(MARKETS):
            try:
                rosters[m] = load_roster(m)
                print(f"名單：companies-all.json {m} {len(rosters[m])} 檔")
                by_market[m] = (due_codes(rosters[m], output_dir(m), datetime.now(tz=timezone.utc).date())
                                if args.due_only else rosters[m])
            except RuntimeError as e:
                print(f"FAILED [{m}]: {e}")
                status = 1
    elif args.codes:
        by_market = {}
        for raw in args.codes:
            code = raw.upper()
            market = market_of(code)
            if market is None:
                print(f"略過 {code}：不是美日韓代號")
                continue
            by_market.setdefault(market, []).append(code)
    else:
        parser.print_help()
        return

    # 一個市場失敗不擋其他市場；最後有任何一個失敗就回非零
    for market, codes in by_market.items():
        status |= run_market(market, codes, args.delay, args.all_topics, rosters.get(market))
    return status


if __name__ == "__main__":
    sys.exit(main() or 0)
