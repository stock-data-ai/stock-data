#!/usr/bin/env python3
"""
被動式 ETF 持股：從各投信官網補齊的統籌程式（週更）

2026-12 起取代 CMoney（授權未確認，2026-12-11 從 etf-holdings-update.yml 拿掉）。
各投信一支爬蟲，模組內有 PASSIVE_ETFS（代號 → 官網編號）與 fetch_passive(code) → (holdings, 持股日)；
這裡只負責：算出誰還沒拿到應有日期、逐檔呼叫、經 etf_utils.write_holdings_update 寫入。

排程：
  - 週六 GitHub Actions（etf-holdings-update.yml）跑一次。兆豐官網會擋 GitHub（403），週六一定抓不到。
  - 週日本機排程再跑一次，帶 --alert：只會補週六沒拿到的（已到應有日期的直接跳過），仍缺才寄信。

「應有日期」＝最近一個台股交易日（台北 15 點前執行則取前一交易日），與主動式同一個算法。

寫入規則（etf_utils.write_holdings_update，被動式路徑）：
  - holdings 含股票與期貨，不含現金、保證金（爬蟲端就不放）。
  - holdingsHistory 快照只存 name／weight／shares／code，與 CMoney 時期的舊歷史同格式，
    網站比對異動時才接得起來（ETFDailyChangesTab 用 code，沒有就用名稱）。

用法：
  uv run python etf_Crawler/run_passive_etf.py                    # 全部補一輪
  uv run python etf_Crawler/run_passive_etf.py 0050 00878          # 只處理指定代號
  uv run python etf_Crawler/run_passive_etf.py --status            # 只印狀態，不抓
  uv run python etf_Crawler/run_passive_etf.py --dry-run DIR       # 抓但不寫，結果存到 DIR/{code}.json
  uv run python etf_Crawler/run_passive_etf.py --alert             # 跑完仍缺就寄信（週日本機那班）
  uv run python etf_Crawler/run_passive_etf.py --force 0050        # 已到應有日期也重抓
"""

import importlib
import json
import os
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from etf_utils import write_holdings_update  # noqa: E402
from finance_tools.core.timezone import taipei_today  # noqa: E402  （etf_utils 已把 repo root 放進 sys.path）
from run_active_etf import current_date, latest_trading_day  # noqa: E402

REPO_ROOT = Path(__file__).parent.parent
ETF_DIR = REPO_ROOT / "src/data/etf"

# 投信 → 爬蟲模組（模組內 PASSIVE_ETFS 列出支援的代號）。新增被動式 ETF：加進對應模組的 PASSIVE_ETFS。
SOURCES = [
    ("元大",     "fetch_active_etf_yuanta"),
    ("富邦",     "fetch_active_etf_fubon"),
    ("國泰",     "fetch_active_etf_cathay"),
    ("中信",     "fetch_active_etf_ctbc"),
    ("群益",     "fetch_active_etf_capital"),
    ("復華",     "fetch_active_etf_fuhwa"),
    ("台新",     "fetch_active_etf_taishin"),
    ("永豐",     "fetch_active_etf_sinopac"),
    ("兆豐",     "fetch_active_etf_mega"),
    ("凱基",     "fetch_active_etf_kgi"),
    ("野村",     "fetch_active_etf_nomura"),
    ("統一",     "fetch_active_etf_unipres"),
    ("第一金",   "fetch_active_etf_first_financial"),
    ("富蘭克林", "fetch_etf_franklin"),
    ("大華銀",   "fetch_etf_uob"),
    ("玉山",     "fetch_etf_esun"),
    ("華南",     "fetch_etf_hnfunds"),
    ("聯邦",     "fetch_etf_union"),
]

# 刻意不抓的被動式：官網擋程式（Akamai WAF），持股全是海外資產、不影響公司頁（2026-12-11 使用者決定）。
EXCLUDED = {"009813", "009826", "00991B"}  # 貝萊德

# 同一官網兩次請求間隔（秒）。中信、群益都曾因短時間請求過多暫時封鎖。
REQUEST_GAP = 1.5


def passive_index_codes() -> list:
    """index.json 裡的被動式（代號不以 A 結尾）。"""
    for p in (REPO_ROOT.parent / "stock_map/src/data/etf/index.json", ETF_DIR / "index.json"):
        if p.exists():
            return sorted(e["code"] for e in json.load(open(p, encoding="utf-8"))
                          if not e["code"].endswith("A"))
    return []


def load_sources() -> dict:
    """{代號: (投信, 模組)}。同一代號被兩支爬蟲認領代表對照表寫錯，直接報錯。"""
    owner = {}
    for issuer, mod_name in SOURCES:
        mod = importlib.import_module(mod_name)
        for code in getattr(mod, "PASSIVE_ETFS", {}):
            if code in owner:
                raise SystemExit(f"[ERROR] {code} 同時列在 {owner[code][0]} 與 {issuer} 的 PASSIVE_ETFS")
            owner[code] = (issuer, mod)
    return owner


def write_output(key: str, value: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"{key}={value}\n")


def summary(codes: list, last_td: str, owner: dict, unsupported: list, failed: dict) -> str:
    still = [c for c in codes if (current_date(c) or "") < last_td]
    lines = [f"## 被動式 ETF 持股（應有日期 {last_td}）", "",
             f"**{len(codes) - len(still)}/{len(codes)} 檔已到應有日期**"
             + (f"；仍缺：{', '.join(still)}" if still else "")]
    if unsupported:
        lines.append(f"\n沒有爬蟲支援（index.json 有、PASSIVE_ETFS 沒列）：{', '.join(unsupported)}")
    if failed:
        lines += ["", "| ETF | 投信 | 目前資料日 | 原因 |", "|---|---|---|---|"]
        for c, why in sorted(failed.items()):
            lines.append(f"| {c} | {owner[c][0]} | {current_date(c) or '—'} | {why} |")
    return "\n".join(lines)


def send_alert(still: list, last_td: str, owner: dict, failed: dict) -> None:
    from notify_mail import send_mail
    cell = "style='padding:4px 10px;border:1px solid #e2e8f0'"
    rows = "".join(
        f"<tr><td {cell}>{c}</td><td {cell}>{owner[c][0]}</td><td {cell}>{current_date(c) or '—'}</td>"
        f"<td {cell}>{failed.get(c, '')}</td></tr>" for c in still)
    html = (f"<p>被動式 ETF 週更跑完（週六 GitHub＋週日本機），以下仍未拿到 {last_td} 的持股：</p>"
            f"<table style='border-collapse:collapse;font-size:13px'><tr><th {cell}>ETF</th><th {cell}>投信</th>"
            f"<th {cell}>目前資料日</th><th {cell}>原因</th></tr>{rows}</table>")
    send_mail(f"🚨 被動式 ETF 持股未補齊：{len(still)} 檔（{taipei_today().isoformat()}）", html)


def main():
    args = sys.argv[1:]
    status_only = "--status" in args
    alert = "--alert" in args
    force = "--force" in args
    dry_dir = None
    if "--dry-run" in args:
        i = args.index("--dry-run")
        if i + 1 >= len(args) or args[i + 1].startswith("--"):
            raise SystemExit("[ERROR] --dry-run 要接輸出資料夾")
        dry_dir = Path(args[i + 1])
        dry_dir.mkdir(parents=True, exist_ok=True)
        args = args[:i] + args[i + 2:]
    targets = [a for a in args if not a.startswith("--")]

    owner = load_sources()
    index_codes = passive_index_codes()
    unsupported = [c for c in index_codes if c not in owner and c not in EXCLUDED]
    codes = [c for c in (targets or index_codes) if c in owner]
    unknown = [c for c in targets if c not in owner]
    if unknown:
        print(f"[WARN] 沒有爬蟲支援，略過：{' '.join(unknown)}")

    last_td = latest_trading_day()
    todo = codes if force or dry_dir else [c for c in codes if (current_date(c) or "") < last_td]
    print(f"應有日期 {last_td}；{len(codes)} 檔中待補 {len(todo)} 檔：{' '.join(todo) or '（無）'}")

    failed = {}
    if not status_only:
        # 同一投信的代號排在一起，請求間隔只需在同站之間
        todo.sort(key=lambda c: ([s[0] for s in SOURCES].index(owner[c][0]), c))
        prev_issuer = None
        for c in todo:
            issuer, mod = owner[c]
            if prev_issuer == issuer:
                time.sleep(REQUEST_GAP)
            prev_issuer = issuer
            print(f"\n[{issuer}] {c}", flush=True)
            try:
                holdings, holdings_date = mod.fetch_passive(c)
            except Exception as e:                             # noqa: BLE001
                traceback.print_exc()
                failed[c] = f"例外：{e!r}"[:200]
                continue
            if not holdings or not holdings_date:
                failed[c] = "官網沒有回持股"
                continue
            if holdings_date < last_td:
                print(f"  [WARN] {c} 官網最新只到 {holdings_date}（應有 {last_td}）")
            if dry_dir:
                with open(dry_dir / f"{c}.json", "w", encoding="utf-8") as f:
                    json.dump({"date": holdings_date, "holdings": holdings}, f, ensure_ascii=False, indent=1)
                print(f"  [DRY] {c} {holdings_date} {len(holdings)} 筆")
                continue
            ok = write_holdings_update(ETF_DIR / f"{c}.json", c, holdings, holdings_date)
            if not ok:
                failed[c] = "寫入失敗"
            elif holdings_date < last_td:
                failed[c] = f"官網最新只到 {holdings_date}"

    if dry_dir:
        print(f"\n試跑完成：{len(todo) - len(failed)}/{len(todo)} 檔有資料，存在 {dry_dir}")
        for c, why in sorted(failed.items()):
            print(f"  ✗ {c} {owner[c][0]}：{why}")
        return

    still = [c for c in codes if (current_date(c) or "") < last_td]
    text = summary(codes, last_td, owner, unsupported, failed)
    print("\n" + text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")
    write_output("missing", " ".join(still))

    if still and alert and not status_only:
        send_alert(still, last_td, owner, failed)
    sys.exit(1 if still and alert and not status_only else 0)


if __name__ == "__main__":
    main()
