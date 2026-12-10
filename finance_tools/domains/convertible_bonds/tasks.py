"""可轉債現況：FinMind TaiwanStockConvertibleBondDailyOverview → src/data/market/convertible-bonds.json。

    uv run finance_tools/cli.py update-convertible-bonds            # 最近一個有資料的交易日
    uv run finance_tools/cli.py update-convertible-bonds --dry-run  # 只印不寫

給 stock_map 公司頁「基本資料 › 可轉債」卡（runtime 讀 GitHub Pages）。排在 market-events.yml 兩班（09:00／19:00）：
當天資料 19:00 不一定出來，隔天早班一定補上。只發布「每檔可轉債目前的條件與餘額」，不累積歷史。

> [!NOTE]
> - 全市場查詢一次只回 start_date 那一天（2026-12-10 實測給區間也一樣），所以逐日往回找。
> - 代號前 4 碼是標的股票代號（`23131`＝2313 第 1 次，`140201`＝1402 第 10 次第 1 檔），
>   ETN、權證不在這份。
> - 金額欄是浮點數，有 799900032 這種誤差；可轉債一張面額 10 萬，四捨五入到 10 萬。
> - 空字串日期、0 元價格是「沒有這項」，該欄不寫。DateOfDelisted 是**預定**終止上櫃日（到期、贖回、全數轉換），
>   這天以前照樣列出。

輸出（金額：元；價格：元，可轉債以面額 100 計；沒有的項目不寫該欄）：

    {"generatedAt", "date": 交易日, "count": 檔數,
     "bonds": {股票代號: [{"id","name","convPrice","issued","outstanding","price","stockPrice","coupon",
                         "convStart","convEnd","stopStart","stopEnd","putStart","putEnd","putPrice",
                         "callStart","callEnd","callPrice","delist",
                         "listedSeen","putSeen","callSeen"}]},
     "companies": {股票代號: {"name": 公司簡稱, "shares": 已發行普通股數}}}

`companies` 取自名冊快照（company-roster 班，上市＋上櫃 CSV），推播與信件要公司名、公司頁算全數轉換占股本要股數；
名冊沒有的代號（例如剛下市）就沒有這筆。

`*Seen` 是給 stock_map 20:30 推播、Email、持股健檢的「第一次出現」日期（台北執行日，不是資料交易日：
19:00 那班常抓不到當天，隔天早班才抓到，用執行日 20:30 才接得上）。比對上一份檔案得出：
新掛牌的可轉債記 `listedSeen`，已在檔內的可轉債新出現（或換了日期）的賣回期間、提前贖回記 `putSeen`／`callSeen`。
沒有上一份時全部當基準、不記（不然第一次跑會把 380 檔都當新事件）。只保留 SEEN_KEEP_DAYS 天。
"""
import csv
import json
from datetime import date, timedelta
from pathlib import Path

from finance_tools.core.timezone import taipei_now
from finance_tools.core.trading_day import is_tw_trading_day, prev_trading_day
from finance_tools.utils.finmind import fetch_finmind

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "src/data/market/convertible-bonds.json"
ROSTER_DIR = ROOT / "src/data/market/tw-company-roster"
DATASET = "TaiwanStockConvertibleBondDailyOverview"
# 往回找幾個交易日（連假＋FinMind 晚更新）
LOOKBACK_TRADING_DAYS = 5
# 全市場約 380 檔；少於這個數字視為抓到不完整的一天，不寫
MIN_ROWS = 200
FACE_UNIT = 100_000
SEEN_KEEP_DAYS = 14


def _date(s):
    return s or None


def _price(x):
    return round(float(x), 4) if x else None


def _amount(x):
    return int(round(float(x or 0) / FACE_UNIT)) * FACE_UNIT


def load_roster(roster_dir=ROSTER_DIR):
    """{代號: {"name","shares"}}；讀不到就空（卡片退回用市值估股本、推播用可轉債名稱）。"""
    out = {}
    for name in ("listed.csv", "otc.csv"):
        path = roster_dir / name
        if not path.exists():
            continue
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                code = (row.get("公司代號") or "").strip()
                share_key = next((k for k in row if k and k.startswith("已發行普通股數")), None)
                try:
                    shares = int(float((row.get(share_key) or "").replace(",", ""))) if share_key else 0
                except ValueError:
                    shares = 0
                if code:
                    out[code] = {"name": (row.get("公司簡稱") or "").strip(), **({"shares": shares} if shares else {})}
    return out


def _carry_seen(item, old, seen_day):
    """依上一份同一檔可轉債（old；None＝上一份沒有這檔）補上 *Seen。prev 整份不存在時不呼叫。"""
    keep_from = (date.fromisoformat(seen_day) - timedelta(days=SEEN_KEEP_DAYS)).isoformat()
    seen = {}
    if old is None:
        seen["listedSeen"] = seen_day
    else:
        if old.get("listedSeen"):
            seen["listedSeen"] = old["listedSeen"]
        for start, key in (("putStart", "putSeen"), ("callStart", "callSeen")):
            if not item.get(start):
                continue
            if old.get(start) != item[start]:
                seen[key] = seen_day
            elif old.get(key):
                seen[key] = old[key]
    item.update({k: v for k, v in seen.items() if v >= keep_from})


def build(rows, now_iso, prev=None, roster=None):
    """FinMind 單日列 → 輸出 dict。prev：上一份輸出（沒有就 None）；roster：load_roster()。純函式，測試直接呼叫。"""
    if len(rows) < MIN_ROWS:
        raise ValueError(f"只有 {len(rows)} 檔，少於 {MIN_ROWS}，疑似不完整")
    day = max(r["date"] for r in rows)
    seen_day = now_iso[:10]
    prev_bonds = None if prev is None else {b["id"]: b for items in prev.get("bonds", {}).values() for b in items}
    bonds = {}
    for r in rows:
        if r["date"] != day:
            continue
        cb_id = str(r["cb_id"]).strip()
        outstanding = _amount(r.get("OutstandingAmount"))
        delist = _date(r.get("DateOfDelisted"))
        if not outstanding or (delist and delist < day):
            continue
        item = {
            "id": cb_id,
            "name": str(r.get("cb_name") or "").strip(),
            "convPrice": _price(r.get("ConversionPrice")),
            "issued": _amount(r.get("IssuanceAmount")),
            "outstanding": outstanding,
            "price": _price(r.get("ReferencePrice")),
            "stockPrice": _price(r.get("PriceOfUnderlyingStock")),
            "coupon": float(r.get("CouponRate") or 0),
            "convStart": _date(r.get("InitialDateOfConversion")),
            "convEnd": _date(r.get("DueDateOfConversion")),
            "stopStart": _date(r.get("InitialDateOfStopConversion")),
            "stopEnd": _date(r.get("DueDateOfStopConversion")),
            "putStart": _date(r.get("LatestInitialDateOfPut")),
            "putEnd": _date(r.get("LatestDueDateOfPut")),
            "putPrice": _price(r.get("LatestPutPrice")),
            "callStart": _date(r.get("InitialDateOfEarlyRedemption")),
            "callEnd": _date(r.get("DueDateOfEarlyRedemption")),
            "callPrice": _price(r.get("EarlyRedemptionPrice")),
            "delist": delist,
        }
        if not item["putEnd"]:  # 沒有賣回期間時 FinMind 仍可能帶 100，不是有效條件
            item["putPrice"] = None
        # null 不寫（檔案小三成）；前端把缺欄位當沒有這項
        item = {k: v for k, v in item.items() if v is not None}
        if prev_bonds is not None:
            _carry_seen(item, prev_bonds.get(cb_id), seen_day)
        bonds.setdefault(cb_id[:4], []).append(item)
    for items in bonds.values():
        items.sort(key=lambda b: b["id"])
    return {
        "generatedAt": now_iso,
        "date": day,
        "count": sum(len(v) for v in bonds.values()),
        "bonds": dict(sorted(bonds.items())),
        "companies": {c: (roster or {})[c] for c in sorted(bonds) if c in (roster or {})},
    }


def fetch_latest(today):
    """從今天往回找最近一個有資料的交易日，回傳 rows 或 None。"""
    cur, tried = today, 0
    while tried < LOOKBACK_TRADING_DAYS:
        if is_tw_trading_day(cur):
            tried += 1
            d = cur.isoformat()
            rows = fetch_finmind(DATASET, d, d, retries=1, quiet=True)
            if rows:
                return rows
        cur -= timedelta(days=1)
    return None


def stale(data_day, today):
    """資料日早於上一個交易日＝停更（19:00 拿不到當天是正常，隔天早班仍是前天才算）。"""
    return data_day < prev_trading_day(today)


def run_update_convertible_bonds(args) -> int:
    now = taipei_now()
    rows = fetch_latest(now.date())
    if not rows:
        print(f"❌ FinMind {DATASET} 近 {LOOKBACK_TRADING_DAYS} 個交易日都沒有資料；保留上一份")
        return 1
    prev = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else None
    try:
        out = build(rows, now.isoformat(timespec="seconds"), prev, load_roster())
    except ValueError as e:
        print(f"❌ {e}；保留上一份")
        return 1
    fresh = [b for items in out["bonds"].values() for b in items
             if out["generatedAt"][:10] in (b.get("listedSeen"), b.get("putSeen"), b.get("callSeen"))]
    print(f"{out['date']}：{out['count']} 檔可轉債、{len(out['bonds'])} 家公司；今天新出現的事件 {len(fresh)} 檔")
    # 停更要讓 workflow 變紅（health-check 會寄信）；檔案照寫，網站顯示資料日
    status = 0
    if stale(out["date"], now.date()):
        print(f"❌ 資料日 {out['date']} 早於上一個交易日 {prev_trading_day(now.date())}，FinMind 可轉債停更")
        status = 1
    if args.dry_run:
        return status
    if prev and prev.get("date") == out["date"] and prev.get("bonds") == out["bonds"] \
            and prev.get("companies") == out["companies"]:
        print("與上一份相同，不寫")
        return status
    if prev and prev.get("date", "") > out["date"]:
        print(f"❌ 抓到的 {out['date']} 比上一份 {prev['date']} 舊；保留上一份")
        return 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    tmp.replace(OUT)
    print(f"→ {OUT.name}（{OUT.stat().st_size / 1024:.0f} KB）")
    return status
