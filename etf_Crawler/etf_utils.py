"""
etf_utils.py — 主動式 ETF 爬蟲共用工具

提供：
  create_session()           建立帶重試機制的 Session
  clean_snapshot()           提取持股乾淨欄位
  write_holdings_update()    統一寫入 topHoldings / holdingsHistory
  record_unchanged_snapshot() 無更新時仍記錄當日快照（只給被動式；主動式不抄）
  active_stocks_only()       主動式只留股票：去掉期貨、現金、保證金與權重 0 的列
  write_github_output()      輸出逐筆 ETF 狀態到 GITHUB_OUTPUT
  pcf_to_holdings_date()     申購買回清單日期 → 持股所屬交易日
  prev_trading_day()         前一交易日（實作在 finance_tools/core/trading_day.py）
  classify_holding_code()    持股代號 → 台股 code 或海外 foreignCode（所有爬蟲共用）
"""

import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 交易日一律走 finance_tools/core/trading_day.py（兩個 repo 唯一實作），這裡不另寫休市判斷。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from finance_tools.core.trading_day import prev_trading_day  # noqa: E402
from finance_tools.core.timezone import taipei_today  # noqa: E402

HISTORY_KEEP_DAYS = 30


# ─── 持股代號分類（所有爬蟲共用，不要在各爬蟲另寫 isdigit 判斷）────────────────
#
# 台股代號＝4～6 碼數字，ETF 可帶一個字尾字母（00679B、00400A），與 stock_map 一致
# （docs/features/platform/公司名稱與代號顯示.md）。帶交易所的照交易所判斷（「2330 TT」台股、
# 「6857 JP」日股）；期貨（202701S）不是台股。
_TW_CODE_RE = re.compile(r"^(?:\d{4,6}|\d{4,5}[A-Z])$")
_TW_EXCHANGES = frozenset({"TT", "TW", "TWO"})
_CJK_RE = re.compile(r"[\u3400-\u9fff]")

# 資料來源不標國家、又同時持有台股與外國股的 ETF。
# CMoney 只給「6857 / ADVANTEST」，日、港、韓股的數字代號會撞到台股（6857 是宏碁智醫），
# 2026-11-14 曾讓網站把 Advantest 顯示成宏碁智醫、連到錯的公司頁。
# 這些 ETF 的數字代號一律不當台股（中文名稱的除外），持股照常顯示但不連公司頁——不連結比連錯好。
# 新增時機：CMoney 爬蟲對某檔 ETF 發出「疑似混合市場」警告（見 warn_if_mixed_market）。
MIXED_MARKET_ETFS = frozenset({"009826"})  # 貝萊德世界股票


def classify_holding_code(code_raw, name=None, *, mixed_market: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """持股代號 → (code, foreignCode)；台股才有 code，海外只有 foreignCode，空值回 (None, None)。

    mixed_market：這檔 ETF 在 MIXED_MARKET_ETFS 裡，數字代號分不出國家。
    """
    raw = str(code_raw or "").strip()
    if not raw or raw.lower() == "nan":
        return None, None
    parts = raw.split()
    if len(parts) == 2 and _TW_CODE_RE.match(parts[0]):
        return (parts[0], None) if parts[1].upper() in _TW_EXCHANGES else (None, raw)
    if not _TW_CODE_RE.match(raw):
        return None, raw
    if mixed_market and not _CJK_RE.search(str(name or "")):
        return None, raw
    return raw, None


def warn_if_mixed_market(etf_code: str, holdings: list, threshold: int = 10) -> None:
    """數字代號＋英文名稱的持股很多，代表資料來源可能把外國股寫成數字代號：提醒加進 MIXED_MARKET_ETFS。"""
    if etf_code in MIXED_MARKET_ETFS:
        return
    suspects = [h for h in holdings if _TW_CODE_RE.match(str(h.get("code") or ""))
                and not _CJK_RE.search(str(h.get("name") or ""))]
    if len(suspects) >= threshold:
        sample = "、".join(f"{h['code']} {h['name']}" for h in suspects[:3])
        print(f"::warning::{etf_code} 有 {len(suspects)} 筆數字代號配英文名稱（{sample}…），"
              f"可能是不標國家的混合市場 ETF，確認後加進 etf_utils.MIXED_MARKET_ETFS")


def pcf_to_holdings_date(pub_date: Optional[str]) -> Optional[str]:
    """申購買回清單公告日 → 持股所屬交易日（往回一個交易日）。

    群益、台新官網的日期是「下一交易日的申購買回清單」，內容是前一交易日收盤後的持股：
    2026-10-01 收盤後兩家都標 10-02。其他投信標的是持股日本身。不換算的話同一份持股
    會比別家多一天，推播取全體眾數日期時會被拉偏；而且不能只在「日期 > 今天」才換——
    16:00 官網還掛著前一天公告的清單時，日期剛好等於今天，內容卻是昨天的持股。
    """
    if not pub_date:
        return pub_date
    return prev_trading_day(pub_date)


def create_session() -> requests.Session:
    """建立帶重試機制的 requests Session（GET + POST，retries=3）。"""
    session = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=1.5,
        status_forcelist=[408, 429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


# 2026-10-01 起 CMoney GetDtnoData 要求驗證（不帶回 Error Code 101 Auth Failed）。
# CMoney ETF 網頁會在 SSR 裡發一組訪客 JWT（is_guest=true，約一天有效），
# 任何打開網頁的人都拿得到；每次執行先取一組帶上即可，不需要帳號。
# 主動型（每日）與被動型（週更）爬蟲共用，避免只修一支。
CMONEY_TOKEN_PAGE = "https://www.cmoney.tw/etf/tw/00981A/fundholding"
_CMONEY_GUEST_TOKEN_RE = re.compile(r'tokens:\{at:"([^"]+)"')
_cmoney_guest_token: Optional[str] = None


def cmoney_guest_token(session: requests.Session, headers: dict) -> str:
    global _cmoney_guest_token
    if _cmoney_guest_token is None:
        try:
            page = session.get(CMONEY_TOKEN_PAGE, headers=headers, timeout=30).text
            m = _CMONEY_GUEST_TOKEN_RE.search(page)
            _cmoney_guest_token = m.group(1) if m else ""
            if not _cmoney_guest_token:
                print("[WARN] CMoney 網頁找不到訪客 token，API 多半會回 Auth Failed")
        except Exception as e:                                 # noqa: BLE001
            print(f"[WARN] 取得 CMoney 訪客 token 失敗：{e}")
            _cmoney_guest_token = ""
    return _cmoney_guest_token


# ─── 主動式只留股票 ────────────────────────────────────────────────────────────
#
# 各來源給的不一樣：投信官網大多只給股票；FinMind／CMoney 另外給期貨、現金、保證金，
# 以及權重 0.00% 的零星持股。換來源的那一天，比對就會冒出假的「移出／新增」
# （2026-12-09：00981A「移出 台指期貨＋9 檔 0.00%」、00406A「移出 CASH」）。
# 所以主動式不論來源，寫入前一律整理成「只留股票、權重大於 0」。
# 規則與 stock_map src/features/etf/utils/formatters.ts 的 isNonStockHolding 一致。
_FUTURES_CODE_RE = re.compile(r"^20\d{4}[A-Z][A-Z0-9]*$")      # 202612TX、202701B
_CASH_CODE_RE = re.compile(r"^[A-Z]{1,3}_[A-Z]{3}$")             # C_NTD、M_HKD、DA_NTD
_CASH_NAME_RE = re.compile(r"^(?:[A-Z]{3} )?(?:CASH|MARGIN)$")    # CASH、USD CASH、MARGIN
_FUTURES_NAME_RE = re.compile(r"期貨|FUTURES", re.IGNORECASE)


def is_active_etf(etf_code: str) -> bool:
    """主動式 ETF：代號以 A 結尾（00981A）。被動式的爬蟲本來就排除 *A。"""
    return etf_code.endswith("A")


def is_non_stock(h: dict) -> bool:
    """期貨、現金、保證金類部位（不是股票）。有台股代號或海外代號的才看代號，沒有的看名稱。"""
    fc = str(h.get("foreignCode") or "").strip().upper()
    if _FUTURES_CODE_RE.match(fc) or _CASH_CODE_RE.match(fc):
        return True
    if h.get("code") or fc:
        return False
    name = str(h.get("name") or "").strip()
    return bool(_FUTURES_NAME_RE.search(name) or _CASH_NAME_RE.match(name.upper())
                or name.upper().startswith("AFTER DEDUCTING"))


# ─── 官網持股欄位整理（各投信爬蟲共用，不要在爬蟲裡另寫）────────────────────────

def parse_number(value) -> Optional[float]:
    """官網數字欄位 → float：'1,234'、'31.44%'、'NT$ 1,000' 都吃；空值、看不懂、NaN／inf 回 None（缺值不是 0）。"""
    s = str(value if value is not None else "").replace(",", "").replace("%", "").replace("NT$", "").strip()
    try:
        v = float(s) if s else None
    except ValueError:
        return None
    # Excel 空格讀進來是 NaN（復華）：一樣是缺值，不能讓 int(round(nan)) 炸掉整檔
    return v if v is not None and math.isfinite(v) else None


def clean_holding_name(name) -> str:
    """持股名稱：合併多餘空白、去掉尾端註記星號（國巨*、愛普*）。

    不要整個刪空白——外國股名會黏在一起（Avio SpA → AvioSpA）。
    """
    return " ".join(str(name or "").split()).rstrip("*").strip()


def futures_holding(etf_code: str, name, weight: Optional[float], contracts: Optional[float],
                    futures_code: str) -> Optional[dict]:
    """組一筆期貨持股：權重取正、空單口數為負（權重或口數任一帶負號即空單）。

    futures_code＝契約年月 6 碼＋商品代碼（202612TX）。權重四捨五入後為 0、缺值、代碼看不懂的回 None；
    代碼看不懂會印警告，好讓官網改格式時有人發現。
    """
    if weight is None or contracts is None:
        return None
    w = round(abs(weight), 2)
    if w <= 0:
        return None
    if not _FUTURES_CODE_RE.match(futures_code or ""):
        print(f"  [WARN] {etf_code} 期貨代碼看不懂，略過：{name} {futures_code!r}")
        return None
    n = int(round(abs(contracts)))
    return {"name": clean_holding_name(name), "weight": w,
            "shares": -n if contracts < 0 or weight < 0 else n, "foreignCode": futures_code}


def active_stocks_only(holdings: List[dict]) -> List[dict]:
    """主動式寫入前的整理：只留股票、權重大於 0。"""
    return [h for h in holdings if not is_non_stock(h) and (h.get("weight") or 0) > 0]


def clean_snapshot(h: dict, *, has_foreign_code: bool = False) -> dict:
    """
    從持股 dict 提取乾淨欄位（不含 previousWeight 等比較性欄位）。
    has_foreign_code: 保留 foreignCode 欄位（US/JP 個股用）。
    """
    result: dict = {"name": h["name"], "weight": h["weight"]}
    if h.get("shares") is not None:
        result["shares"] = h["shares"]
    if h.get("code"):
        result["code"] = h["code"]
    if has_foreign_code and h.get("foreignCode"):
        result["foreignCode"] = h["foreignCode"]
    return result


def record_unchanged_snapshot(
    json_path: Path,
    data: dict,
    etf_code: str,
    holdings_clean: List[dict],
    source_date: str,
) -> bool:
    """
    當來源網站尚未發佈新資料（source_date == lastUpdated），
    仍以今天的執行日期寫一筆相同快照到 holdingsHistory，
    讓歷史記錄連續、不留空白交易日。
    topHoldings 與 lastUpdated 不更動。
    """
    today = taipei_today().isoformat()
    if "holdingsHistory" not in data:
        data["holdingsHistory"] = {}

    if today != source_date and today not in data["holdingsHistory"]:
        data["holdingsHistory"][today] = holdings_clean
        for old_d in sorted(data["holdingsHistory"].keys(), reverse=True)[HISTORY_KEEP_DAYS:]:
            del data["holdingsHistory"][old_d]
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"  [OK] {etf_code} 來源未更新，記錄 {today} 快照（持股同 {source_date}）")
    else:
        print(f"  [SKIP] {etf_code} 數據無變化（{source_date}），今日已有記錄")
    return "unchanged"


def write_holdings_update(
    json_path: Path,
    etf_code: str,
    holdings: list,
    tran_date: Optional[str],
    *,
    has_foreign_code: bool = False,
    history_only: bool = False,
) -> bool:
    """
    更新 ETF JSON 的 topHoldings 與 holdingsHistory。

    has_foreign_code: 持股含 foreignCode 欄位（US/JP 個股）。
    history_only:     只補 holdingsHistory，不動 topHoldings / lastUpdated（backfill 用）。
    """
    if not json_path.exists():
        print(f"  [WARN] 找不到 {json_path.name}")
        return False

    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)

        if not tran_date:
            print(f"  [SKIP] 無法取得資料日期，跳過寫入")
            return False

        # 保險：持股不可能屬於未來。新接的官網若也標申購買回清單日，在這裡被攔下並告警，
        # 該在爬蟲裡改用 pcf_to_holdings_date()。
        today = taipei_today().isoformat()
        if tran_date > today:
            fixed = min(prev_trading_day(tran_date), today)
            print(f"  [WARN] {etf_code} 來源日期 {tran_date} 晚於今天，改記為 {fixed}"
                  f"（若此來源是申購買回清單日，爬蟲應改用 pcf_to_holdings_date）")
            tran_date = fixed

        if "holdingsHistory" not in data:
            data["holdingsHistory"] = {}

        active = is_active_etf(etf_code)
        if active:
            holdings = active_stocks_only(holdings)
            if not holdings:
                print(f"  [SKIP] {etf_code} {tran_date} 整理後沒有股票持股，不寫入")
                return False
            # 主動式只收新的日期：已經有的那天不覆寫、也不抄成今天。
            # 以前官網 16:00 還沒出新資料時，後面的來源會拿「昨天」回來，把官網已存好的昨天蓋掉
            # （2026-12-09 00981A），換來源的那天就冒出假異動。
            if not history_only and data.get("lastUpdated") and tran_date <= data["lastUpdated"]:
                if tran_date in data["holdingsHistory"]:
                    print(f"  [SKIP] {etf_code} 已有 {tran_date}，不覆寫")
                    return "unchanged"
                history_only = True

        def _snap(h: dict) -> dict:
            return clean_snapshot(h, has_foreign_code=has_foreign_code)

        # CMoney 的現金與保證金會有好幾列同名（「MARGIN」M_HKD／M_NTD、「CASH」C_NTD／C_USD），
        # 只用名稱比對會互相覆蓋、加減碼算錯（2026-11-08：00650L、00753L）。撞名時才加上 foreignCode；
        # 不撞名照舊用名稱，避免期貨每月換約（202611HSI → 202612HSI）被當成一進一出。
        _dup_names: set = set()
        for _rows in (holdings, data.get("topHoldings", [])):
            _names = [h.get("name", "") for h in _rows if not h.get("code")]
            _dup_names |= {n for n in _names if _names.count(n) > 1}

        def _key(h: dict) -> str:
            if has_foreign_code:
                return h.get("code") or h.get("foreignCode") or h.get("name", "")
            name = h.get("name", "")
            if not h.get("code") and name in _dup_names and h.get("foreignCode"):
                return f"{name}|{h['foreignCode']}"
            return h.get("code") or name

        # 日期不倒退：分層補資料後，同一檔可能先被 A 來源寫到 D，再被 B 來源拿到 D-1。
        # 舊的那份只補進 history（若還沒有），不動 topHoldings／lastUpdated，
        # 否則畫面會從今天退回昨天，加減碼也會拿錯基準。
        prev_date = data.get("lastUpdated")
        if not history_only and prev_date and tran_date < prev_date:
            print(f"  [SKIP] {etf_code} 來源日期 {tran_date} 早於現有 {prev_date}，只補歷史")
            history_only = True

        if history_only:
            if tran_date in data["holdingsHistory"]:
                print(f"  [SKIP] {tran_date} 已存在")
                return True
            data["holdingsHistory"][tran_date] = [_snap(h) for h in holdings]
        else:
            prev_holdings = data.get("topHoldings", [])
            prev_date = data.get("lastUpdated")

            if tran_date == prev_date and prev_holdings:
                if sorted([_snap(h) for h in holdings], key=_key) == \
                        sorted([_snap(h) for h in prev_holdings], key=_key):
                    return record_unchanged_snapshot(
                        json_path, data, etf_code, [_snap(h) for h in holdings], tran_date
                    )

            if prev_date and prev_holdings and prev_date not in data["holdingsHistory"]:
                data["holdingsHistory"][prev_date] = [_snap(h) for h in prev_holdings]

            prev_map = {_key(h): h for h in prev_holdings}
            # 爬蟲新開 foreignCode 的第一天，舊持股只有名稱、key 對不上，否則整檔會全被算成新進。
            # 只對沒有任何代號的舊持股退回名稱比對：同名的 MARGIN／CASH 等有代號的列不可互配
            prev_by_name = {h.get("name"): h for h in prev_holdings
                            if not h.get("code") and not h.get("foreignCode")}
            for h in holdings:
                prev = prev_map.get(_key(h)) or (
                    None if h.get("name") in _dup_names else prev_by_name.get(h.get("name")))
                if prev:
                    prev_w = prev.get("weight", 0)
                    h["previousWeight"] = prev_w
                    h["weightChange"] = round(h["weight"] - prev_w, 2)
                    prev_s = prev.get("shares") or 0
                    h["previousShares"] = prev_s
                    h["sharesChange"] = (
                        (h["shares"] - prev_s) if h.get("shares") is not None and prev_s else 0
                    )
                else:
                    h["previousWeight"] = 0
                    h["weightChange"] = h["weight"]
                    h["previousShares"] = 0
                    h["sharesChange"] = h.get("shares") or 0

            data["topHoldings"] = holdings
            data["holdingsHistory"][tran_date] = [_snap(h) for h in holdings]
            data["lastUpdated"] = tran_date

        for old_d in sorted(data["holdingsHistory"].keys(), reverse=True)[HISTORY_KEEP_DAYS:]:
            del data["holdingsHistory"][old_d]

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        print(f"  [OK] {etf_code} — {len(holdings)} 筆持股，{tran_date}")
        return True

    except Exception as e:
        print(f"  [ERROR] 寫入失敗: {e}")
        import traceback
        traceback.print_exc()
        return False


def write_github_output(results: Dict[str, Tuple[str, str]]) -> None:
    """
    輸出逐筆 ETF 狀態到 GITHUB_OUTPUT。
    results: {etf_code: (status, date)}
      status: "updated" | "unchanged" | "failed"
      date:   "YYYY-MM-DD" 或 ""
    """
    gho = os.environ.get("GITHUB_OUTPUT")
    if not gho:
        return
    with open(gho, "a", encoding="utf-8") as f:
        for code, (status, tran_date) in results.items():
            f.write(f"ETF_{code}_STATUS={status}\n")
            f.write(f"ETF_{code}_DATE={tran_date}\n")
