"""內部人持股轉讓事前申報的滾動累積（一年）→ events/insider-transfers.json（stock_map `/live/insider-transfers.json`）。

董監事、經理人、大股東要賣股票**之前**必須先申報。證交所／櫃買把它開成開放資料，
但**只給最新一天、沒有任何查詢參數**——實測 `?date=` / `?dtDate=` 全部被忽略，
永遠回同一批。所以歷史拿不到，只能從接上去那天開始每天累積，這支就是那個累積器。

> [!WARNING]
> **上市與上櫃的欄位名不一樣，連中文都差一個字。**
> 上市：`出表日期` / `公司代號` / `公司名稱` / 申**報**人身分
> 上櫃：`Date`   / `SecuritiesCompanyCode` / `CompanyName` / 申**請**人身分
> 不做正規化就會整批漏掉上櫃。

**真正的訊號是 `pctOfHolding`（轉讓股數 ÷ 目前持股），不是股數。**
原始資料沒有這一欄，是這裡算的。2026-09-04 實測：凱基金兩位經理人各申報轉讓
125 張與 500 張——聽起來不多，但分別是他們持股的 33.3% 與 35.7%。

授權：兩支都在《政府資料開放授權條款》底下（openapi.twse.com.tw、www.tpex.org.tw
/openapi），明文允許商業利用與再散布，只需標示來源。**逐筆明細可以原樣呈現**。
見 stock_map docs/features/platform/資料來源與授權.md。
"""
from datetime import date, timedelta

from finance_tools.core.roc_date import roc_to_iso
from finance_tools.core.timezone import taipei_now, taipei_today
from finance_tools.market_events.common import OUT_DIR, fetch, load, write

OUT = OUT_DIR / 'insider-transfers.json'

# 保留視窗：申報的有效轉讓期間只有一個月，但**過期的申報本身就是資訊**——
# 「這位大股東半年內第三次申報轉讓」是看單一筆看不出來的。前端把過期的收合起來、不佔版面
# （stock_map InsiderTransferCard，畫面寫「近一年」）。公司頁「公司派總覽」股價圖最長看一年，所以留 366 天
# ——2026-11-09 從 180 天放寬。
# 大小：2026-11 實測全市場每月約 190 筆、每筆約 250 bytes → 一年約 570 KB、gzip 後約 70 KB。
WINDOW_DAYS = 366

SOURCES = [
    ("twse", "https://openapi.twse.com.tw/v1/opendata/t187ap12_L"),
    ("tpex", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap12_O"),
]

# 上市欄位名 → 上櫃欄位名。取值時依序試，第一個非空的算數。
FIELD_ALIASES = {
    "date": ("出表日期", "Date"),
    "code": ("公司代號", "SecuritiesCompanyCode"),
    "name": ("公司名稱", "CompanyName"),
    "role": ("申報人身分", "申請人身分"),
    "person": ("姓名",),
    "method": ("預定轉讓方式及股數-轉讓方式",),
    # 「預定轉讓方式及股數-轉讓股數」只有一般交易（盤中／盤後／鉅額）才填，
    # 贈與、信託、洽特定人一律空白，股數只寫在「預定轉讓總股數」。2026-09-17 發現只讀前者時，
    # 累積檔 33 筆有 19 筆記成 0 張（暉盛-創董事洽特定人 1,200 張、佔持股 45% 顯示成 0 張 0%）。
    # 所以先讀該方式的股數，空白才退到總股數——同一人一次申報多種方式時，總股數是合計，
    # 每筆都讀總股數會重複計算。總股數分「自有持股」與「保留運用決定權信託股數」兩格，要相加。
    "shares_by_method": ("預定轉讓方式及股數-轉讓股數",),
    "total_own": ("預定轉讓總股數-自有持股",),
    "total_trust": ("預定轉讓總股數-保留運用決定權信託股數",),
    "holding": ("目前持有股數-自有持股",),
    "holding_trust": ("目前持有股數-保留運用決定權信託股數",),
    "period": ("有效轉讓期間",),
}


def pick(row: dict, key: str) -> str:
    for alias in FIELD_ALIASES[key]:
        v = row.get(alias)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def to_int(v: str) -> int:
    try:
        return int(str(v).replace(",", "").strip() or 0)
    except ValueError:
        return 0


def normalize(row: dict, market: str) -> dict | None:
    day = roc_to_iso(pick(row, "date"))
    code = pick(row, "code")
    if not day or not code:
        return None

    shares = to_int(pick(row, "shares_by_method")) or (
        to_int(pick(row, "total_own")) + to_int(pick(row, "total_trust")))
    holding = to_int(pick(row, "holding")) + to_int(pick(row, "holding_trust"))
    # 有效轉讓期間格式 "1150907~1151006"；缺漏或格式不符時留 None，不要猜。
    period = pick(row, "period").split("~")
    valid_from = roc_to_iso(period[0]) if len(period) == 2 else None
    valid_to = roc_to_iso(period[1]) if len(period) == 2 else None

    return {
        "date": day,
        "code": code,
        "name": pick(row, "name"),
        "market": market,
        "role": pick(row, "role"),
        "person": pick(row, "person"),
        "method": pick(row, "method"),
        "shares": shares,
        "holding": holding,
        # 持股為 0 時比例無意義（申報後全數轉讓完畢等情形），留 None 而不是 0 或 inf——
        # 前端據此顯示「—」，不要畫成「賣 0%」。
        "pctOfHolding": round(shares / holding * 100, 2) if holding > 0 else None,
        "validFrom": valid_from,
        "validTo": valid_to,
    }


def is_no_filing_day(rows) -> bool:
    """當天沒人申報時，兩個端點都只回一筆「有出表日期、公司代號空白」的空白列（2026-12-02 實際如此）。"""
    return (isinstance(rows, list) and bool(rows)
            and all(not pick(r, "code") and pick(r, "date") for r in rows))


def dedup_key(t: dict) -> tuple:
    """同一人同一天可能申報多筆（不同轉讓方式），方式與股數都要進 key。"""
    return (t["date"], t["code"], t["person"], t["method"], t["shares"])


def accumulate(existing: dict, fetched: list[dict], today: date, now_iso: str) -> tuple[dict, dict]:
    """併進上一版。回傳 (輸出, 統計)。純函式，測試直接呼叫。"""
    known = {dedup_key(t): t for t in existing.get("transfers", [])}
    added = corrected = 0
    for t in fetched:
        # 讀錯欄那段時間存下的 0 張，端點還在回同一筆時就換成正確數字，不要兩筆並存
        stale = (t["date"], t["code"], t["person"], t["method"], 0)
        if t["shares"] and stale in known:
            del known[stale]
            corrected += 1
        if dedup_key(t) not in known:
            known[dedup_key(t)] = t
            added += 1

    new_days = sorted({t["date"] for t in fetched})
    prev = existing.get("lastUpdated")
    cutoff = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    kept = sorted(
        (t for t in known.values() if t["date"] >= cutoff),
        key=lambda t: (t["date"], t["code"], t["person"]),
    )
    # lastUpdated 是「抓到的最新申報日」＝資料日，沒有新申報就沿用舊值，因此不能拿它
    # 判斷這份快照是不是今天跑出來的。generatedAt 記的是執行時間（台北），20:30 的事件
    # 推播用它分辨「今天真的沒人申報」與「這班掛了、這是昨天的檔」。
    out = {
        "lastUpdated": max(new_days) if new_days else prev,
        "generatedAt": now_iso,
        "windowDays": WINDOW_DAYS,
        "transfers": kept,
    }
    stats = dict(added=added, corrected=corrected, dropped=len(known) - len(kept), prev=prev, new_days=new_days)
    return out, stats


def run(dry_run: bool = False) -> int:
    fetched: list[dict] = []
    failed = []
    for market, url in SOURCES:
        try:
            rows = fetch(url)
        except Exception as e:
            # 單邊失敗不中止：另一邊照樣累積，缺的那天下次跑會補不回來（端點沒有歷史），
            # 但硬中止會連能拿的都拿不到。結尾回傳失敗讓 workflow 變紅。
            print(f"⚠️  {market} 抓取失敗：{e}")
            failed.append(market)
            continue
        ok = [t for t in (normalize(r, market) for r in rows) if t]
        print(f"  {market}：{len(rows)} 筆 → 正規化 {len(ok)} 筆")
        if not ok and not is_no_filing_day(rows):
            # 空陣列或欄位對不上：不是「當天沒人申報」，是來源出問題
            print(f"⚠️  {market} 回應沒有可用的申報，也不是「查無申報」的空白列")
            failed.append(market)
        fetched.extend(ok)

    if failed and not fetched:
        print("❌ 兩邊都沒有資料，不寫檔")
        return 1
    if not fetched:
        # 照常寫檔：generatedAt 更新，20:30 推播才分得出「今天沒人申報」與「這班掛了」
        print("  兩邊當天都沒有人申報轉讓（端點只回出表日期的空白列）")

    existing = load(OUT, {"lastUpdated": None, "windowDays": WINDOW_DAYS, "transfers": []})
    today = taipei_today()
    out, s = accumulate(existing, fetched, today, taipei_now().isoformat(timespec="seconds"))
    if s["corrected"]:
        print(f"  更正先前記成 0 張的申報 {s['corrected']} 筆")
    # 連續性檢查：端點沒有歷史，漏掉的那天就永遠補不回來，一定要吵出來。
    if s["prev"] and s["new_days"]:
        gap = (date.fromisoformat(s["new_days"][-1]) - date.fromisoformat(s["prev"])).days
        if gap > 4:  # 連假最長約 4 天
            print(f"⚠️  上次累積到 {s['prev']}，這次是 {s['new_days'][-1]}，中間 {gap} 天的申報已永久遺失")

    kept = out["transfers"]
    print(f"新增 {s['added']} 筆｜滾出視窗 {s['dropped']} 筆｜"
          f"目前 {len(kept)} 筆、涵蓋 {len({t['code'] for t in kept})} 家公司")
    active = [t for t in kept if t["validTo"] and t["validTo"] >= today.isoformat()]
    print(f"其中仍在有效轉讓期間內：{len(active)} 筆、{len({t['code'] for t in active})} 家")

    if dry_run:
        for t in sorted(fetched, key=lambda x: -(x["pctOfHolding"] or 0))[:10]:
            pct = f"{t['pctOfHolding']:.1f}%" if t["pctOfHolding"] is not None else "—"
            print(f"    {t['code']} {t['name']} {t['role']} {t['shares'] // 1000:,} 張 佔持股 {pct}")
        return 0
    write(OUT, out)
    # 單邊失敗仍寫入另一邊，但這班要算失敗
    return 1 if failed else 0
