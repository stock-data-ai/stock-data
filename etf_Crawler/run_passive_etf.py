#!/usr/bin/env python3
"""
被動式 ETF 持股：從各投信官網補齊的統籌程式（週更）

2026-12 起取代 CMoney（授權未確認，2026-12-11 從 etf-holdings-update.yml 拿掉）。
各投信一支爬蟲，模組內有 PASSIVE_ETFS（代號 → 官網編號）與 fetch_passive(code) → (holdings, 持股日)；
這裡只負責：算出誰還沒拿到應有日期、逐檔呼叫、經 etf_utils.write_holdings_update 寫入。

排程：
  - 週六 GitHub Actions（etf-holdings-update.yml）跑一次。兆豐官網會擋 GitHub（403），週六一定抓不到。
  - 週日本機排程（stock-data scripts/local/etf-passive-weekly.sh）再跑一次，帶 --strict：只補週六沒拿到的
    （已到應有日期的直接跳過），仍缺就回傳 1，由本機 launcher 寄信（信裡附這裡印的摘要）。

「應有日期」＝最近一個台股交易日（台北 15 點前執行則取前一交易日）的再前一個交易日：
富邦、中信海外型、台新、永豐、兆豐等官網隔一個交易日才放出前一天的持股（週五的要週一才上架），
週末只拿得到週四的（2026-12-13 實測）；照主動式的標準會把 30 多檔已是官網最新的誤報成失敗。
週更資料晚一天無妨。爬蟲模組 PASSIVE_LAGGED 列的海外型（持股標海外收盤日）再往前一個交易日。

寫入規則（etf_utils.write_holdings_update，被動式路徑）：
  - holdings 含股票與期貨，不含現金、保證金（爬蟲端就不放）。
  - holdingsHistory 快照存 name／weight／shares／code／foreignCode。網站比對異動用 code，沒有就用名稱
    （ETFDailyChangesTab）；foreignCode 讓網站認得期貨——「富時中國A50指數」「台指」這類名稱沒有「期貨」二字，
    CMoney 時期的快照沒存代號，網站一直把它們當成股票（2026-12 換來源時補上）。

用法：
  uv run python etf_Crawler/run_passive_etf.py                    # 全部補一輪
  uv run python etf_Crawler/run_passive_etf.py 0050 00878          # 只處理指定代號
  uv run python etf_Crawler/run_passive_etf.py --status            # 只印狀態，不抓
  uv run python etf_Crawler/run_passive_etf.py --dry-run DIR       # 抓但不寫，結果存到 DIR/{code}.json
  uv run python etf_Crawler/run_passive_etf.py --dry-run DIR --include-pending 00636  # 試抓 PASSIVE_ETFS_PENDING 的
  uv run python etf_Crawler/run_passive_etf.py --strict            # 跑完仍缺就回傳 1（週日本機那班）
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
from etf_utils import prev_trading_day, write_holdings_update  # noqa: E402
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
    ("街口",     "fetch_etf_jko"),
    ("聯博",     "fetch_active_etf_allianceb"),
]

# 刻意不抓的被動式：官網擋程式（Akamai WAF），持股全是海外資產、不影響公司頁（2026-12-11 使用者決定）。
EXCLUDED = {"009813", "009826", "00991B"}  # 貝萊德

# CMoney 備援（2026-12-13 使用者決定，授權未確認）：國泰官網 cwapi 自 2026-12-11 起擋程式（403）。
# 這些投信 PASSIVE_ETFS 官網抓不到才改抓 CMoney；PASSIVE_ETFS_PENDING（官網沒實測過）直接抓 CMoney。
# 國泰解封、PENDING 實測併進 PASSIVE_ETFS 後，從這裡拿掉即回到純官網。
CMONEY_FALLBACK_ISSUERS = {"國泰"}

# 同一官網兩次請求間隔（秒）。中信、群益、國泰都曾因短時間請求過多暫時封鎖。
REQUEST_GAP = 1.5
# 同一投信連續失敗幾檔就放棄它這一輪剩下的：多半是被防火牆擋了（403），繼續打只會延長封鎖
# （2026-12-11 國泰：第一檔就 403，程式照打完 27 檔）。下一班（週日本機）再補。
MAX_CONSECUTIVE_FAILS = 2


def passive_index_codes() -> list:
    """index.json 裡的被動式（代號不以 A 結尾）；讀不到回空清單。"""
    for p in (REPO_ROOT.parent / "stock_map/src/data/etf/index.json", ETF_DIR / "index.json"):
        if p.exists():
            return sorted(e["code"] for e in json.load(open(p, encoding="utf-8"))
                          if not e["code"].endswith("A"))
    return []


def expected_date(code: str, owner: dict, last_td: str) -> str:
    """應有日期：最近交易日的前一個交易日（官網晚一天上架，見檔頭）；
    模組 PASSIVE_LAGGED 裡的海外型（持股標海外收盤日，比台股晚一個交易日）再往前一天。"""
    d = prev_trading_day(last_td)
    return prev_trading_day(d) if code in getattr(owner[code][1], "PASSIVE_LAGGED", ()) else d


def is_pending(code: str, owner: dict, last_td: str) -> bool:
    return (current_date(code) or "") < expected_date(code, owner, last_td)


def load_sources(include_pending: bool = False) -> tuple:
    """({代號: (投信, 模組)}, 只走 CMoney 的代號)。同一代號被兩支爬蟲認領代表對照表寫錯，直接報錯。

    include_pending：連模組的 PASSIVE_ETFS_PENDING（程式寫好、還沒實測進排程的）也算官網抓，只給 --dry-run 用；
    否則 CMONEY_FALLBACK_ISSUERS 的 PENDING 列入、但只走 CMoney。
    """
    owner, cmoney_only = {}, set()
    for issuer, mod_name in SOURCES:
        mod = importlib.import_module(mod_name)
        codes = list(getattr(mod, "PASSIVE_ETFS", {}))
        pending = list(getattr(mod, "PASSIVE_ETFS_PENDING", {}))
        if include_pending:
            codes += pending
        elif issuer in CMONEY_FALLBACK_ISSUERS:
            codes += pending
            cmoney_only |= set(pending)
        for code in codes:
            if code in owner:
                raise SystemExit(f"[ERROR] {code} 同時列在 {owner[code][0]} 與 {issuer} 的 PASSIVE_ETFS")
            owner[code] = (issuer, mod)
    return owner, cmoney_only


def cmoney_fallback(codes: list, owner: dict, last_td: str, failed: dict) -> list:
    """CMONEY_FALLBACK_ISSUERS 裡還沒到應有日期的改抓 CMoney 寫入；回傳成功的代號。"""
    import fetch_etf_holdings_cmoney as cmoney
    done = []
    for c in codes:
        if owner[c][0] not in CMONEY_FALLBACK_ISSUERS or not is_pending(c, owner, last_td):
            continue
        print(f"\n[CMoney 備援] {c}", flush=True)
        by_date = cmoney.fetch_all_dates(c)
        time.sleep(0.3)
        if not by_date:
            failed[c] = (failed.get(c, "") + "；CMoney 也沒有資料").lstrip("；")
            continue
        latest = max(by_date)
        if not write_holdings_update(ETF_DIR / f"{c}.json", c, by_date[latest], latest, has_foreign_code=True):
            failed[c] = "CMoney 寫入失敗"
        elif latest < expected_date(c, owner, last_td):
            failed[c] = f"官網失敗，CMoney 最新只到 {latest}"
        else:
            failed.pop(c, None)
            done.append(c)
    return done


def write_output(key: str, value: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"{key}={value}\n")


def summary(codes: list, last_td: str, owner: dict, unsupported: list, failed: dict, via_cmoney: list) -> str:
    still = [c for c in codes if is_pending(c, owner, last_td)]
    lines = [f"## 被動式 ETF 持股（應有日期 {prev_trading_day(last_td)}，海外型再前一個交易日）", "",
             f"**{len(codes) - len(still)}/{len(codes)} 檔已到應有日期**"
             + (f"；仍缺：{', '.join(still)}" if still else "")]
    if via_cmoney:
        lines.append(f"\nCMoney 備援補上（{len(via_cmoney)} 檔）：{', '.join(via_cmoney)}")
    if unsupported:
        lines.append(f"\n沒有爬蟲支援（index.json 有、PASSIVE_ETFS 沒列）：{', '.join(unsupported)}")
    if failed:
        lines += ["", "| ETF | 投信 | 目前資料日 | 原因 |", "|---|---|---|---|"]
        for c, why in sorted(failed.items()):
            lines.append(f"| {c} | {owner[c][0]} | {current_date(c) or '—'} | {why} |")
    return "\n".join(lines)


def main():
    args = sys.argv[1:]
    status_only = "--status" in args
    strict = "--strict" in args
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

    include_pending = "--include-pending" in args
    if include_pending and not dry_dir:
        raise SystemExit("[ERROR] --include-pending 只能搭配 --dry-run（待實測的不可直接寫入）")
    owner, cmoney_only = load_sources(include_pending)
    # 要抓哪些由各爬蟲的 PASSIVE_ETFS 決定；index.json 只用來列「有、但沒爬蟲支援」的
    # （本機排程的 clone 沒有 index.json——它不進 git，workflow 每次從 stock_map 下載）
    unsupported = [c for c in passive_index_codes() if c not in owner and c not in EXCLUDED]
    codes = [c for c in (targets or sorted(owner)) if c in owner]
    unknown = [c for c in targets if c not in owner]
    if unknown:
        print(f"[WARN] 沒有爬蟲支援，略過：{' '.join(unknown)}")

    last_td = latest_trading_day()
    todo = codes if force or dry_dir else [c for c in codes if is_pending(c, owner, last_td)]
    print(f"應有日期 {prev_trading_day(last_td)}（海外型再前一個交易日）；{len(codes)} 檔中待補 {len(todo)} 檔：{' '.join(todo) or '（無）'}")

    failed = {}
    if not status_only:
        # 同一投信的代號排在一起，請求間隔只需在同站之間
        todo.sort(key=lambda c: ([s[0] for s in SOURCES].index(owner[c][0]), c))
        prev_issuer = None
        streak = {}                                            # 投信 → 連續失敗檔數
        for c in todo:
            issuer, mod = owner[c]
            if c in cmoney_only:
                continue
            if streak.get(issuer, 0) >= MAX_CONSECUTIVE_FAILS:
                failed[c] = f"{issuer}連續 {MAX_CONSECUTIVE_FAILS} 檔失敗，這一輪不再打（可能被擋）"
                continue
            if prev_issuer == issuer:
                time.sleep(REQUEST_GAP)
            prev_issuer = issuer
            print(f"\n[{issuer}] {c}", flush=True)
            try:
                holdings, holdings_date = mod.fetch_passive(c)
            except Exception as e:                             # noqa: BLE001
                traceback.print_exc()
                holdings, holdings_date = [], None
                failed[c] = f"例外：{e!r}"[:200]
            if not holdings or not holdings_date:
                failed.setdefault(c, "官網沒有回持股")
                streak[issuer] = streak.get(issuer, 0) + 1
                continue
            streak[issuer] = 0
            exp = expected_date(c, owner, last_td)
            if holdings_date < exp:
                print(f"  [WARN] {c} 官網最新只到 {holdings_date}（應有 {exp}）")
            if dry_dir:
                with open(dry_dir / f"{c}.json", "w", encoding="utf-8") as f:
                    json.dump({"date": holdings_date, "holdings": holdings}, f, ensure_ascii=False, indent=1)
                print(f"  [DRY] {c} {holdings_date} {len(holdings)} 筆")
                continue
            ok = write_holdings_update(ETF_DIR / f"{c}.json", c, holdings, holdings_date, has_foreign_code=True)
            if not ok:
                failed[c] = "寫入失敗"
            elif holdings_date < exp:
                failed[c] = f"官網最新只到 {holdings_date}"

    if dry_dir:
        print(f"\n試跑完成：{len(todo) - len(failed)}/{len(todo)} 檔有資料，存在 {dry_dir}")
        for c, why in sorted(failed.items()):
            print(f"  ✗ {c} {owner[c][0]}：{why}")
        return

    via_cmoney = [] if status_only else cmoney_fallback(todo, owner, last_td, failed)
    still = [c for c in codes if is_pending(c, owner, last_td)]
    text = summary(codes, last_td, owner, unsupported, failed, via_cmoney)
    print("\n" + text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")
    write_output("missing", " ".join(still))

    sys.exit(1 if still and strict and not status_only else 0)


if __name__ == "__main__":
    main()
