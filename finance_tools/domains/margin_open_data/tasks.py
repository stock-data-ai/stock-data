"""融資快照：上市＋上櫃個股融資與上櫃月平均 → src/data/market/margin-open-data.json。

    uv run finance_tools/cli.py update-margin-snapshot            # 有新交易日才寫檔
    uv run finance_tools/cli.py update-margin-snapshot --dry-run  # 只印不寫

給 stock_map 的融資維持率模型讀（scripts/margin/update_daily.py，熱力圖每一班；正式推進在 06:10 早班），
所以排在台北 05:45（margin-open-data.yml）。融資約 21:30 公布、證交所開放資料更晚，早上一定齊了。

> [!IMPORTANT]
> **上市那份沒有日期，靠對帳判斷它是哪一天。**拿它的「融資前日餘額」跟上一份快照的「融資今日餘額」比：
> 大多數對得上＝它是上一份的下一天（日期用上櫃那份的 Date）；反而是「今日餘額」對得上＝它還停在
> 上一份那天，這次不寫。兩支都只回最新一筆，漏掉的日子補不回來，所以寧可這班不動，
> 也不要把同一天寫成兩天。對不上（漏跑過交易日）照寫，但標 `twseCheck: "gap"`，stock_map 會在摘要警告。

輸出欄位（數字單位：張；月平均：元；空白為 null）：

    {"generatedAt", "date": 交易日, "twseCheck": "next"|"gap"|"first", "twseMatch": 前日對上比例,
     "fields": ["prev","buy","sell","repay","bal","limit"],
     "twse": {代號: [6 個值]}, "tpex": {代號: [6 個值]}, "tpexMonth": {"month": "YYYY-MM", "total": 元} | null}

含 ETF 等非個股（上市官方融資總額含它們，stock_map 校準時要扣掉）。
"""
import json
from pathlib import Path

from finance_tools.core.timezone import taipei_now
from finance_tools.core.tw_codes import is_tw_stock
from finance_tools.domains.margin_open_data.fetcher import fetch_tpex, fetch_tpex_month, fetch_twse

OUT = Path(__file__).resolve().parents[3] / "src/data/market/margin-open-data.json"
FIELDS = ["prev", "buy", "sell", "repay", "bal", "limit"]
# 上市那份算「已是新的一天」的門檻：有餘額的股票裡，前日餘額對得上的比例。
FRESH_MATCH = 0.8
# 張數比對的容許誤差（交易所公布整數張）。
BAL_TOL = 0.5


def twse_freshness(new, old):
    """上市這份相對上一份快照是 ('next'|'same'|'gap', 前日對上比例)。只看兩份都有、上一份有餘額的個股。"""
    pairs = [(new[c], row[FIELDS.index("bal")]) for c, row in old.items()
             if is_tw_stock(c) and row[FIELDS.index("bal")] and c in new]
    if not pairs:
        return "gap", 0.0
    prev_hit = sum(1 for r, b in pairs if r["prev"] is not None and abs(r["prev"] - b) <= BAL_TOL) / len(pairs)
    same_hit = sum(1 for r, b in pairs if r["bal"] is not None and abs(r["bal"] - b) <= BAL_TOL) / len(pairs)
    if prev_hit >= FRESH_MATCH and prev_hit >= same_hit:
        return "next", prev_hit
    if same_hit >= FRESH_MATCH:
        return "same", prev_hit
    return "gap", prev_hit


def compact(rows):
    """{代號: {鍵: 值}} → {代號: [值...]}；整數不帶 .0（檔案小一半）。"""
    def v(x):
        return int(x) if isinstance(x, float) and x.is_integer() else x
    return {c: [v(r[k]) for k in FIELDS] for c, r in sorted(rows.items())}


def build(prev, twse, tpex_day, tpex, month, now_iso):
    """回傳 (輸出或 None, 說明)。None＝這班不寫。純函式，測試直接呼叫。"""
    if not twse or not tpex:
        raise ValueError(f"資料不完整：上市 {len(twse)} 檔、上櫃 {len(tpex)} 檔")
    if prev and tpex_day <= prev["date"]:
        return None, f"上櫃融資日期 {tpex_day} 不比上一份 {prev['date']} 新（休市或還沒公布）"
    check, hit = ("first", 0.0) if not prev else twse_freshness(twse, prev["twse"])
    if check == "same":
        return None, f"上市融資仍停在 {prev['date']}（今日餘額對上比例高），等下一班"
    out = {
        "generatedAt": now_iso,
        "date": tpex_day,
        "twseCheck": check,
        "twseMatch": round(hit, 3),
        "fields": FIELDS,
        "twse": compact(twse),
        "tpex": compact(tpex),
        "tpexMonth": {"month": month[0], "total": month[1]} if month[0] else None,
    }
    note = f"{tpex_day}：上市 {len(twse)} 檔（{check}，前日對上 {hit:.0%}）、上櫃 {len(tpex)} 檔"
    return out, note


def run_update_margin_snapshot(args) -> int:
    prev = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else None
    try:
        tpex_day, tpex = fetch_tpex()
        twse = fetch_twse()
    except Exception as e:
        print(f"❌ 融資開放資料抓取失敗：{e}；保留上一份")
        return 1
    try:
        month = fetch_tpex_month()
    except Exception as e:  # 月平均只用來校準，抓不到 stock_map 沿用上次係數
        print(f"⚠️  上櫃月平均融資抓取失敗：{e}")
        month = (None, None)
    try:
        out, note = build(prev, twse, tpex_day, tpex, month, taipei_now().isoformat(timespec="seconds"))
    except ValueError as e:
        print(f"❌ {e}；保留上一份")
        return 1
    print(note)
    if out is None or args.dry_run:
        return 0
    if out["twseCheck"] == "gap":
        print("⚠️  上市前日餘額對不上上一份快照，可能漏過交易日（stock_map 會用今日餘額續推）")
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    tmp.replace(OUT)
    print(f"→ {OUT.name}（{OUT.stat().st_size / 1024:.0f} KB）")
    return 0
