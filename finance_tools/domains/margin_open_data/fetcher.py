"""證交所／櫃買「融資融券」開放資料——兩個 repo 唯一的抓取與解析入口。

三個端點都是政府資料開放授權，只回**最新一個交易日**、沒有日期參數：

    上市  openapi.twse.com.tw/v1/exchangeReport/MI_MARGN                 個股融資融券（**沒有日期欄位**）
    上櫃  www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance        個股融資融券（有 Date）
    上櫃  www.tpex.org.tw/openapi/v1/tpex_margin_trading_marginspot       各券商月平均融資金額（有 Month）

使用者（各自的時間呼叫，不共用同一份下載結果，見 stock_map docs/features/market/融資維持率.md）：
- 市場情緒 `domains/market_sentiment`：上櫃加總成全市場融資融券。
- 處置股預測 `disposition/p1_reconcile.ref_data`：上市券資比、融資／融券使用率。
- 融資快照 `tasks.run_update_margin_snapshot` → `src/data/market/margin-open-data.json`，
  給 stock_map 的融資維持率模型（scripts/margin/update_daily.py）讀。

兩邊欄位名不同（上市是中文），一律正規化成 FIELDS 的英文鍵。**空白回 None，不是 0**：
上市當天沒有買賣時那格是空字串，要不要當 0 由呼叫端決定（流量可以當 0，餘額不行）。
TPEx 會重置機房 IP 的預設 Python UA，一定要帶瀏覽器 UA；證交所 CDN 會快取公布前的空回應，網址要加 bust。
"""
import time

from finance_tools.core.roc_date import roc_month_to_iso, roc_to_iso
from finance_tools.utils.http_fetch import get_json
from finance_tools.utils.twse_url import bust

TWSE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/MI_MARGN"
TPEX_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance"
TPEX_MONTH_URL = "https://www.tpex.org.tw/openapi/v1/tpex_margin_trading_marginspot"

# 正規化鍵 → (上市欄名, 上櫃欄名)。單位都是「張」；限額是可融資／融券的上限張數，0 代表停止信用交易。
FIELDS = {
    "prev": ("融資前日餘額", "MarginPurchaseBalancePreviousDay"),
    "buy": ("融資買進", "MarginPurchase"),
    "sell": ("融資賣出", "MarginSales"),
    "repay": ("融資現金償還", "CashRedemption"),
    "bal": ("融資今日餘額", "MarginPurchaseBalance"),
    "limit": ("融資限額", "MarginPurchaseQuota"),
    "shortPrev": ("融券前日餘額", "ShortSaleBalancePreviousDay"),
    "shortSell": ("融券賣出", "ShortSale"),          # 券賣＝融券建倉
    "shortBuy": ("融券買進", "ShortConvering"),       # 券買＝回補（櫃買官方欄名就是這個拼字）
    "shortRepay": ("融券現券償還", "StockRedemption"),
    "shortBal": ("融券今日餘額", "ShortSaleBalance"),
    "shortLimit": ("融券限額", "ShortSaleQuota"),
}
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"),
    "Accept": "application/json",
}


def num(v):
    """'1,157' → 1157.0；空白、None、非數字 → None。"""
    try:
        return float(str(v).replace(",", "").strip())
    except (ValueError, AttributeError):
        return None


def _rows(url):
    """暫時性錯誤重試三次（櫃買偶爾斷線、證交所偶爾回空）。回應不是陣列就是上游出事。"""
    for attempt in range(3):
        try:
            data = get_json(bust(url), headers=HEADERS, timeout=30)
            if not isinstance(data, list):
                raise ValueError(f"{url} 回應不是陣列（{type(data).__name__}）")
            return data
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 + attempt * 3)


def parse_twse(rows):
    """MI_MARGN → {代號: {正規化鍵: 值}}（含 ETF 等非個股）。"""
    out = {}
    for r in rows:
        code = str(r.get("股票代號", "")).strip()
        if code:
            out[code] = {k: num(r.get(twse)) for k, (twse, _) in FIELDS.items()}
    return out


def parse_tpex(rows):
    """tpex_mainboard_margin_balance → (交易日 ISO, {代號: {正規化鍵: 值}})。整份只會是同一天，不是就報錯。"""
    days = {str(r.get("Date", "")).strip() for r in rows}
    if len(days) != 1:
        raise ValueError(f"上櫃融資的日期不只一天或沒有：{sorted(days)[:5]}")
    day = roc_to_iso(days.pop())
    if day is None:
        raise ValueError("上櫃融資的日期格式不符")
    out = {}
    for r in rows:
        code = str(r.get("SecuritiesCompanyCode", "")).strip()
        if code:
            out[code] = {k: num(r.get(tpex)) for k, (_, tpex) in FIELDS.items()}
    return day, out


def parse_tpex_month(rows):
    """各券商月平均融資金額 → ("YYYY-MM", 全市場合計元)。整份不是同一個月或合計為 0 回 (None, None)。"""
    months = {str(r.get("Month", "")).strip() for r in rows}
    if len(months) != 1:
        return None, None
    month = roc_month_to_iso(months.pop())
    total = sum(num(r.get("MonthlyAverageMarginPurchaseBalance")) or 0 for r in rows)
    return (month, total) if month and total else (None, None)


def fetch_twse():
    return parse_twse(_rows(TWSE_URL))


def fetch_tpex():
    return parse_tpex(_rows(TPEX_URL))


def fetch_tpex_month():
    return parse_tpex_month(_rows(TPEX_MONTH_URL))
