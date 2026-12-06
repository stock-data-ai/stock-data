"""名冊快照：三份公司基本資料 CSV 原樣存進 src/data/market/tw-company-roster/。

    uv run finance_tools/cli.py update-company-roster            # 有變才寫
    uv run finance_tools/cli.py update-company-roster --dry-run  # 只印不寫

company-roster.yml 每天台北 07:30 跑：stock_map 每週日 08:30 重建名冊，平日也可能手動加單一公司，
每天存一次，新上市的公司最多晚一天。

**原樣保存、不轉格式**：stock_map 以 pandas 讀這三份（型別推斷——出表日期、統編、產業別是整數——
就是 companies-all.json 已發布的型別），轉成別的格式就得在那邊重做一次推斷。
三份要嘛全部更新、要嘛全部不動：任一份抓不到就整批不寫，避免板別之間不同天。
"""
from pathlib import Path

from finance_tools.domains.company_roster.fetcher import SOURCES, fetch_raw, parse

OUT_DIR = Path(__file__).resolve().parents[3] / "src/data/market/tw-company-roster"


def run_update_company_roster(args) -> int:
    raws = {}
    for board, _ in SOURCES:
        try:
            raws[board] = fetch_raw(board)
        except Exception as e:
            print(f"❌ {board} 抓取失敗：{e}；三份都保留上一版")
            return 1
    changed = []
    for board, raw in raws.items():
        rows = parse(raw)
        path = OUT_DIR / f"{board}.csv"
        same = path.exists() and path.read_bytes() == raw
        print(f"  {board}：{len(rows)} 家（出表日期 {rows[0].get('出表日期', '?')}）{'，無變更' if same else ''}")
        if not same:
            changed.append((path, raw))
    if args.dry_run or not changed:
        return 0
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for path, raw in changed:
        tmp = path.with_suffix(".csv.tmp")
        tmp.write_bytes(raw)
        tmp.replace(path)
        print(f"→ {path.name}")
    return 0
