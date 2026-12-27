#!/usr/bin/env python3
"""處置股預測引擎 + Official Notice Reconciliation（P1 驗證框架）。

多款規則引擎：每檔命中股票輸出 `rules[]`，逐條列出「命中哪款/哪標準/實際值 vs 門檻/理由」。
款別實作狀態：
  款1 ✅  款2 ✅  款3 ✅  款4 ✅
  款6 ⚠️ 只算得出「同產業 PB×4」那一支，不計入自算累積
  款7 ⚠️ 只有上市（融資融券來自證交所 MI_MARGN）；當日資料約 21:30 才有，靠 22:30 那班補
  款5 ❌ 分點資料不可得；款8 TDR 不做。

資料來源（2026-11 現況）：
  每日行情、本益比／淨值比、處置名單主來源 → FinMind（上市＋上櫃同一支）
  處置名單當日補充、上櫃注意股、notice/notetrans 快照、產業別、股數、融資融券 → 證交所／櫃買 OpenAPI
  上市注意股（含款號）→ 政府資料開放平臺「集中市場當日公布注意股票」（資料集 34000，OpenAPI 版回空，見 _official_rows_twse 上方 WARNING）
「還差幾次」的累積以官方注意名單為準；自算只補官方沒有的日子，並用來算明日觸發價。

用法：
  python3 p1_reconcile.py predict [YYYYMMDD]   # 算某收盤日全款 prediction（省略=今天）
  python3 p1_reconcile.py notice               # 抓當前官方 notice/notetrans 快照（存原文）
  python3 p1_reconcile.py backfill-notice [S] [E]  # 回補官方注意名單（含款號）→ notices/official_*.json
  python3 p1_reconcile.py reconcile            # 逐款對帳 prediction vs 官方款號 → confusion matrix
  python3 p1_reconcile.py record               # 戰績：被處置的個股我們事前示警過幾檔
  python3 p1_reconcile.py explain CODE [DATE]  # 印某檔的完整命中理由
  python3 p1_reconcile.py daily                # predict(today)+notice 一次做

注意：注意名單的「日期」欄 = **資料日（觸發日）本身，不是隔日公告日**——實測 763/763 筆
其「收盤價」欄等於該日收盤、0 筆等於前一交易日 → reconcile 直接同日對帳，勿再 off-by-one。
"""
import csv, io, json, os, sys, re, time, datetime, statistics, itertools
import requests

from finance_tools.core.trading_day import is_tw_trading_day
from finance_tools.core.timezone import taipei_now
from finance_tools.core.roc_date import roc_to_iso
from finance_tools.core.tw_codes import is_tw_stock
from finance_tools.domains.company_roster.fetcher import fetch_rows as fetch_roster
from finance_tools.domains.margin_open_data.fetcher import fetch_twse as fetch_twse_margin
from finance_tools.utils.finmind import fetch_finmind
from finance_tools.utils.http_fetch import get_json as http_get_json
from finance_tools.utils.stock_info import stock_info
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE, PRED, NOTI = (os.path.join(HERE, d) for d in ("cache", "predictions", "notices"))
FCAST = os.path.join(HERE, "forecasts")        # 每日「真的發布出去」的預警快照（戰績唯一可信來源）
for _d in (CACHE, PRED, NOTI, FCAST):          # 可再生目錄在乾淨 checkout（CI）不存在，先建好
    os.makedirs(_d, exist_ok=True)
# 從美國 runner 連 TWSE 需帶 Referer（對齊 domains/margin_trading 等能成功的抓法），
# 否則 TWSE 容易把裸請求掛住 → timeout。用 session 共用連線 + tenacity 自動重試。
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://www.twse.com.tw/"}
_SESSION = requests.Session()
_SESSION.headers.update(_HEADERS)

# ── 各款門檻（market-specific，見文件 §3）──────────────────────
# k1.gap = 「25%版」起迄兩營業日收盤價價差門檻。2026-08-03 從官方標籤反推校準：
#   25%版命中中，官方也列的（TP）價差中位數 135 元、最小 48.5；官方沒列的（FP）中位數僅 15.8。
#   門檻掃描 25→70 元，**50 元**保住 79/81 TP 而把 FP 從 179 砍到 24（該版 P 31%→77%）。
#   → 文件舊結論「gap=0 即等效、50 元是誤植款11」作廢；50 元是款1 25%版的真門檻。
#   上櫃沿用 50（官方名單只累積 2 日，尚無法獨立校準，待資料足夠再驗）。
CFG = {
    "TWSE": {"k1": {"std1": 32.0, "std2": 25.0, "gap": 50.0, "pre": 25.0},
             "k2": {30: (100.0, 85.0), 60: (130.0, 110.0), 90: (160.0, 135.0)},
             "k2_low": None,                       # 上市無低價股特別門檻
             "pe_hi": 60.0,                        # 款1 類股比較豁免：PE≥60（官方原文「達六十倍」）
             "k4_turn": 10.0, "k4_spread": 5.0},
    # 上櫃低標 2026-08-13 校準：39 個交易日、4603 筆候選離線掃門檻，27→25 使
    # F1 88.4→89.6（TP 267→275、FN 42→34）。高標 30、價差 50、差幅 20 皆已是最佳解。
    # 25 與上市低標一致（上市那個已由法條原文證實），比原本憑空推的 27 有依據。
    # 上櫃三個數字皆取自**官方公告原文自述值**（2026-08-13，見文件 §0m）：
    #   櫃買注意公告會寫出它自己算的數字，例如
    #   「累積之最後成交價漲幅達23.22%且起迄兩個營業日之最後成交價價差達新臺幣41元(第一款)」
    #   高標實測最小 30.01% → 30；低標最小 23.05% → 23；價差最小 40.2 元 → 40。
    # k1.pre = 款3/4/7 前置漲跌幅（不含價差）。上市＝低標 25；上櫃 27 **不等於**低標 23，
    # 對應款2 豁免原文的「上櫃 27%」。改這個數會連動款3/4/7 命中率，要先重新校準。
    "TPEx": {"k1": {"std1": 30.0, "std2": 23.0, "gap": 40.0, "pre": 27.0},
             "k2": {30: (100.0, 80.0), 60: (130.0, 80.0), 90: (160.0, 80.0)},
             "k2_low": {30: 120.0, 60: 180.0, 90: 240.0},   # 收盤<5元 上櫃特別門檻
             "pe_hi": 65.0,                        # 2026-12-17 以前是 65 倍（櫃買原文「達六十五倍」），12-18 起 60
             # 2026-12-17 以前上櫃款4 沒有「高於全市場 5pp」：櫃買公告自述週轉率 437 筆最低 5.01%（全市場約 0.8%，差 4.2pp）。
             # 沿用 5pp 時有效門檻變成約 6%，5～6% 的全漏（2026-12-10 對帳 9/16～11/3：FN 14→1、FP 0→0）。
             "k4_turn": 5.0, "k4_spread": 0.0},
}

# ── 2026-08-10 新制（證交所/櫃買 2026-08 修正，自 2026/08/10 施行）───────────
#   一、處置期間：一般 10 → **5** 營業日；當沖占比過高加重者 12 → **7** 營業日。
#   二、撮合間隔：5分/20分 → 多數**約每 2 分鐘**，少數個股官方公告 10／45 分鐘（引擎不推測，只讀官方公告原文）。
#   三、**注意第11款**「6 個營業日收盤價起迄價差標準」改為僅適用收盤價逾 1000 元，
#       價差門檻 100 → 300 元；>2000 元後每增 1000 元一級距 +150 元（2000~3000 → 450）。
# 新制只對 as_of >= 施行日生效，舊資料仍走舊制，否則歷史準確度會被今天的規則污染。
RULE_2026_08_10 = "20260810"

# ── 2026-12-18 新制（金管會 2026-12-17 公告，證交所／櫃買同步，自 2026/12/18 施行）──────
#   款1 只剩高標一條：6 日累積漲跌幅 上市 32→**35**、上櫃 30→**35**；
#   與全體及同類平均的差幅 20→**30**；低標＋起迄價差（上市 25%＋50 元、上櫃 23%＋40 元）**刪除**。
#   上櫃同時把其他款次改成與上市一致（TPEX_2026_12_18）；前置的 20 差幅兩市場都沒改。
#   原文（上市，115.12.17 版）：https://twse-regulation.twse.com.tw/m/LawContent.aspx?FID=FL007226
#   上櫃新版原文尚未取得，依據：媒體報導（款4 週轉率 5%→10%、前置 27%→25%）＋ 12/18～12/24 官方名單：款4 自述週轉率最低值
#   由 5.02% 跳到 10.59%、款3 出現 25.84% 的個股；本益比 62.92 的 3558 仍列款1（同類差幅 27%＝免比同類）。
#   套用後 5 日對帳：款4 誤報 17→0，款1／3／4 漏報 7→3。
#   與 RULE_2026_08_10 相同：只對資料日 >= 施行日生效，歷史對帳仍走舊制。
RULE_2026_12_18 = "20261218"
K1_2026_12_18 = {"std1": 35.0, "std2": None, "gap": None, "diff": 30.0}

TPEX_2026_12_18 = {"pre": 25.0, "pe_hi": 60.0, "k4_turn": 10.0, "k4_spread": 5.0}

def market_cfg(market, date):
    """market 在資料日 date（YYYYMMDD）適用的各款門檻；款1 的漲跌幅與差幅另由 k1_cfg 依日期給。"""
    cfg = CFG[market]
    if market != "TPEx" or date < RULE_2026_12_18:
        return cfg
    new = {**cfg, **TPEX_2026_12_18}
    new["k1"] = {**cfg["k1"], "pre": new.pop("pre")}
    return new

def k1_cfg(market, date):
    """market 在資料日 date（YYYYMMDD）適用的款1 門檻：std1／std2／gap／pre／diff。
    std2、gap 為 None 表示沒有低標＋價差那條路徑。"""
    t = {**market_cfg(market, date)["k1"], "diff": DIFF}
    if date >= RULE_2026_12_18:
        t.update(K1_2026_12_18)
    return t

def _k1_base_ok(t, a, g):
    """款1 漲跌幅本身是否達標（高標，或仍有低標時：低標＋起迄價差）；不含與大盤／同類的差幅。"""
    if abs(a) > t["std1"]:
        return True
    return t["std2"] is not None and abs(a) > t["std2"] and g is not None and g >= t["gap"]

# > [!CAUTION]
# > **款11 ≠ 款1 的低標版。** 兩者都叫「6 個營業日收盤價起迄價差」，但是**兩條獨立的款**：
# >   款11  獨立成款，官方名單裡單獨出現 396 次，收盤價中位數 1140 元（高價股專屬），
# >         屬款9~14 那批「只公布、不累積、不導致處置」→ 本引擎不實作。
# >   款1 低標版  25%/27% 漲跌幅 ＋ 起迄價差 ≥50 元（逆推校準），命中者收盤價中位數 491 元。
# > 2026-08-10 的修正動的是**款11**。2026-08-09 曾誤把它套到款1，會砍掉約 20% 的款1 命中
# > （那些官方仍會列），2026-08-10 依官方公告原文更正。要改款1 的門檻必須有款1 自己的證據。
# > 款11 本引擎不實作（只公布、不累積）。新制門檻留作紀錄：收盤價 >1000 元才適用，
# > 價差 300 元起、>2000 元後每 1000 元級距 +150 元；舊制一律 100 元。

DIFF = 20.0                    # 款1 6日雙差幅門檻（舊制）；款2 豁免與款3/4/7 前置沿用此值
PRICE_FLOOR = 5.0             # 收盤<5元 除外（款1，連帶其前置款3/4/7）
LOSS_PE = -1.0               # 虧損公司的本益比代號（來源給 0，見 pb_pe_daily）；只看正負，不是真的本益比
PE_LO = 0.0                  # 款1 類股比較豁免：PE<0；上限見 market_cfg 的 pe_hi（市場、日期不同）
MIN_PEERS = 5                # 款1 類股比較豁免：同類<5檔
# 款3（量能）
K3_VOLX, K3_XSPREAD = 5.0, 4.0            # 當日量/近60均量 ≥5；放大倍數 − 全市場 ≥4
K3_EX_TURN, K3_EX_VOL = 0.1, 500_000      # 除外：週轉<0.1% 或 量<500張(=50萬股)
# 款4（週轉率）：門檻與「高於全市場平均幾個百分點」都依市場、日期不同，見 market_cfg 的 k4_turn／k4_spread
# 款6（PE/PB）
K6_PE, K6_PB, K6_MULT = 60.0, 6.0, 2.0
K6_TURN, K6_VOL, K6_SECPB_MULT = 5.0, 3_000_000, 4.0   # 量≥3000張=300萬股
# 款7（券資比）
K7_RQ, K7_FIN, K7_SHORT, K7_RQ_X = 20.0, 25.0, 15.0, 4.0
# 款2 豁免
K2_EX_DISPOSED_RET = 10.0                  # 近60日曾因款2 處置：6日累積未超過 10% → 除外
K2_EX_DISPOSED_DIFF = 5.0                  #   或超過 10% 但與全體及同類差幅均未達 5% → 除外

def _f(x):
    try:
        return float(str(x).replace(",", "").strip())
    except (ValueError, AttributeError):
        return None

_BUST_SEQ = itertools.count()   # 時間戳單獨用不夠：macOS 的 time_ns() 解析度約 1µs，
                                # 同一微秒內的兩次呼叫會拿到同一個值 → 又撞回同一份快取


def _bust(url):
    """每次帶一個不同的無意義參數，強迫繞過 TWSE/TPEx 的 CDN 邊緣快取。

    邊緣快取會間歇回「HTTP 200 + 空 body」，而重試若送完全相同的 URL，只會一再命中
    同一份壞快取。同 finance_tools/utils/twse_url.py 的招式；本檔刻意不 import 任何
    內部模組，才能維持 `python3 p1_reconcile.py …` 單檔可跑，故在這裡各留一份。
    """
    return f"{url}{'&' if '?' in url else '?'}_={time.time_ns()}-{next(_BUST_SEQ)}"


# 空 body 會讓 r.json() 拋 requests.exceptions.JSONDecodeError——它**不是**
# ConnectionError/Timeout，所以原本一次都不重試，一發壞快取就整支掛掉
# （2026-08-20 19:05 那班：BWIBBU_ALL 回空 body → backtest() 死在 sector_pe()）。
@retry(stop=stop_after_attempt(5),
       wait=wait_exponential(multiplier=1, min=2, max=20),
       retry=retry_if_exception_type((requests.ConnectionError, requests.Timeout,
                                      requests.exceptions.JSONDecodeError,
                                      # 櫃買走 urllib 續傳版，斷線／壞 JSON 的例外型別不同
                                      OSError, json.JSONDecodeError)),
       reraise=True)
def fj(url):
    if "tpex.org.tw" in url:
        # 櫃買大檔會傳到一半斷線（2026-09-12 起），requests 只能整份重來、常斷在同一處。
        # 見 finance_tools/utils/http_fetch.py。
        return http_get_json(_bust(url), headers=_HEADERS, timeout=25)
    r = _SESSION.get(_bust(url), timeout=25)
    r.raise_for_status()
    return r.json()

@retry(stop=stop_after_attempt(5),
       wait=wait_exponential(multiplier=1, min=2, max=20),
       # 跟 fj 一樣重試所有連線與 HTTP 錯誤（含 5xx／403 的 HTTPError、傳到一半斷掉）
       retry=retry_if_exception_type((requests.RequestException, ValueError)),
       reraise=True)
def fcsv(url, header):
    """證交所開放資料 CSV（`?response=open_data`）→ 資料列（不含表頭）。

    第一列不是預期表頭就當上游出錯（證交所偶爾回錯誤頁），交給重試，不可當成「今天沒有資料」。"""
    r = _SESSION.get(_bust(url), timeout=25)
    r.raise_for_status()
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    if not rows or rows[0][:len(header)] != header:
        raise ValueError(f"{url} 表頭不符：{rows[0][:len(header)] if rows else '空回應'}")
    return [row for row in rows[1:] if row and row[0].strip()]

MIN_DAILY_ROWS = 300     # 上市約 1100 檔、上櫃約 870 檔；低於此值必為殘缺回應

def _official_dates():
    """有官方注意名單的日期＝那天確定有開盤（颱風停市、假日都不會有名單）。

    用來分辨「休市」和「行情缺資料」。原本拿 mi_ 快取當交易日曆，但行情改走 FinMind 後
    mi_ 檔停在 2026-08-28，之後的缺日全都偵測不到。證交所休市日 API 又不含颱風停市
    （2026-10-23 即是），拿它當日曆會把停市日誤判成缺資料、整個市場被略過 7 天。
    實例（缺資料的後果）：2026-08-06 上櫃整天缺資料 → 8/10、8/11 上櫃款1 誤報從 0 暴增到 9~13 檔。"""
    return {f[9:17] for f in os.listdir(NOTI) if f.startswith("official_") and f.endswith(".json")}

# ── 每日全個股資料（含量價/PE）────────────────────────────────
# **不再抓 www.twse.com.tw 的 MI_INDEX 與櫃買的 dailyQuotes 網頁端點**：2026-08-26
# 證交所來函後移除（與 openapi.twse.com.tw 的開放資料不同，那兩支在其網站條款的
# 禁止爬取範圍內）。改用 FinMind `TaiwanStockPrice`——**一支同時涵蓋上市與上櫃**，
# 而且吃日期區間，回補能力比原本的櫃買端點（只能逐日查）更好。
#
# 公司名稱由 `TaiwanStockInfo` 補（行情資料集只有 stock_id）；發行股數改由
# `ref_data()` 統一提供（上市上櫃都用 MOPS 申報值，見該函式註解）。
_PX_MEMO = {}   # 同一次執行內的原始列快取：回測每天都要往回讀 90 個交易日，不快取會重讀上千次 JSON


def _px_complete(rows):
    """上市、上櫃的四碼股票都至少 MIN_DAILY_ROWS 筆，才算完整的一天。"""
    info = stock_info()
    if not info:
        # 代號清單抓不到時無從判斷市場別 → 不下結論。若當成殘缺，會把整批正常快取判成壞的。
        return True, {"市": None, "櫃": None}
    n = {"市": 0, "櫃": 0}
    for r in rows or []:
        c = str(r.get("stock_id", "")).strip()
        mk = (info.get(c) or {}).get("market")
        if is_tw_stock(c) and mk in n:
            n[mk] += 1
    return all(v >= MIN_DAILY_ROWS for v in n.values()), n


def _load_px_rows(date):
    """讀快取或向 FinMind 抓一天的行情原始列；**殘缺的一天不入快取、回 []**。

    殘缺資料一旦入快取就會被之後每次執行重用，_series 會把它當成休市略過，
    6 日窗偷偷往前多吃一天（見 _series 註解）。所以：
      - 已快取但殘缺（舊版沒檢查時寫進去的）→ 重抓；新的完整才覆寫，**快取永不刪除**
      - 抓到但殘缺 → 不寫快取，回 [] 讓 _series 記成缺日
      - 抓不到：只有「確定不是交易日」才快取空結果（官方當天有注意名單＝有開盤，不可快取成空）
    """
    cp = os.path.join(CACHE, f"px_{date}.json")
    if os.path.exists(cp):
        rows = json.load(open(cp))
        if not rows or _px_complete(rows)[0]:
            return rows
    d = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    rows = fetch_finmind(
        "TaiwanStockPrice", d, d, label="行情", retries=1, retry_delay=0, quiet=True
    )
    if rows:
        ok, n = _px_complete(rows)
        if not ok:
            print(f"[行情] {date} 回應殘缺（上市 {n['市']}／上櫃 {n['櫃']} 檔），不入快取、當缺日處理")
            return []
        json.dump(rows, open(cp, "w"))
        return rows
    stale = date < (datetime.datetime.strptime(taipei_now().strftime("%Y%m%d"), "%Y%m%d")
                    - datetime.timedelta(days=2)).strftime("%Y%m%d")
    if stale and not os.path.exists(cp) and date not in _official_dates():
        json.dump([], open(cp, "w"))
    return []


def _finmind_prices(date):
    """{code: {name, close, open, vol, amount}}；含上市與上櫃，非交易日回 None。"""
    # 回測會逐日往回走三十幾天，其中一半是假日。假日「查無資料」是正常結果不是失敗，
    # 所以 retries=1、不 sleep、不記 ERROR；並且**把空結果也快取起來**——否則每跑一次
    # 回測就要為每個假日各打一次網路，第一次全量回測會慢到以為卡死。
    # 空結果只對「兩天前以上」的日期快取：當天／昨天可能只是還沒公布，之後會有。
    if date in _PX_MEMO:
        rows = _PX_MEMO[date]
    else:
        rows = _load_px_rows(date)
        _PX_MEMO[date] = rows
    if not rows:
        return None
    names = stock_info()
    out = {}
    for r in rows:
        c = str(r.get("stock_id", "")).strip()
        close = _f(r.get("close"))
        # 只留台股個股：ETF、權證、可轉債不參與量價規則
        if is_tw_stock(c) and close is not None:
            out[c] = {"name": (names.get(c) or {}).get("name", ""),
                      "close": close, "open": _f(r.get("open")),
                      "vol": _f(r.get("Trading_Volume")), "amount": _f(r.get("Trading_money"))}
    return out or None

def _prices_by_market(date, market):
    """依市場別切分 _finmind_prices 的結果。market: 'TWSE' / 'TPEx'。"""
    px = _finmind_prices(date)
    if not px:
        return None
    info = stock_info()
    want = "市" if market == "TWSE" else "櫃"
    out = {c: v for c, v in px.items() if (info.get(c) or {}).get("market") == want}
    return out or None

def mi_index(date):
    """上市全個股 {code:{name,close,open,vol,amount,pe}}；回 None=非交易日。"""
    out = _prices_by_market(date, "TWSE")
    if not out:
        return None
    pe = pb_pe_daily(date) or {}
    for c, v in out.items():
        v["pe"] = (pe.get(c) or {}).get("pe")
    return out

def tpex_daily(date):
    """上櫃全個股 {code:{name,close,open,vol,amount}}；回 None=非交易日。

    原本這裡會順便帶回 `shares`（櫃買網頁端點的欄位）。端點移除後改由 `ref_data()`
    統一提供上市＋上櫃的發行股數，呼叫端的 `row.get("shares") or shares_tw.get(c)`
    因此一律走後者，不必改。
    """
    return _prices_by_market(date, "TPEx")

def pb_pe_daily(date):
    """上市＋上櫃 **當日** 本益比/股價淨值比（FinMind TaiwanStockPER，可指定日期）。

    款6 必須用當日值：openapi 的 BWIBBU_ALL 落後一日，實測 3450 聯鈞 08/03 官方 PB 11.42、
    openapi 給 10.39，門檻卡在中間 → 款6 回測 0 命中。FinMind 有當日資料（2026-08-28 17:58
    實測已有當天 1,968 筆），且 2026-08-27 與開放資料逐檔比對 1,081 檔 × PER/PBR 完全相同。

    **不再抓證交所網頁端點**：2026-08-26 來函後移除，改用 FinMind 同口徑資料。

    來源把虧損公司的本益比寫成 0（2026-12-24：435 檔為 0，432 檔近四季 EPS ≤ 0、負值 0 檔），
    這裡一律換成 LOSS_PE（負值）；留著 0 會被當成「沒有虧損」或缺值，款1 的虧損豁免與款6 都失效。

    回 {code: {"pe","pb"}}；抓不到回 None 由呼叫端 fallback。
    """
    # 快取檔名與舊的 bwibbu_ 分開：欄位語意相同但來源不同，混用會讓回測分不清基準
    cp = os.path.join(CACHE, f"pbpe_{date}.json")
    if os.path.exists(cp):
        rows = json.load(open(cp))
    else:
        d = f"{date[:4]}-{date[4:6]}-{date[6:]}"
        rows = fetch_finmind("TaiwanStockPER", d, d, label="本益比", retries=2, retry_delay=5)
        if rows:
            json.dump(rows, open(cp, "w"))
    if not rows:
        return None
    out = {}
    for r in rows:
        c = str(r.get("stock_id", "")).strip()
        if is_tw_stock(c):
            pe = _f(r.get("PER"))
            out[c] = {"pe": LOSS_PE if pe == 0 else pe, "pb": _f(r.get("PBR"))}
    return out or None

def _bwibbu_all(cache_path, field, label):
    """BWIBBU_ALL 的某一欄 {code: value}；**上游失敗時退回上次成功的快取**。

    這支 openapi 端點會間歇性回「HTTP 200 + 空 body」，fj 的 5 次重試（含快取破壞）
    有時仍然全數落空——2026-08-20 19:05 與 2026-08-29 09:11 兩班都是這樣整支掛掉。
    它給的是「最新日」的值，本來就不是逐日精確（見 ref_data 註解），所以退回上一份
    快取的代價遠小於整個預警停擺。兩者都沒有才拋出。
    """
    try:
        out = {r["Code"]: _f(r.get(field)) for r in fj("https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL")}
        if out:
            json.dump(out, open(cache_path, "w"))
            return out
        raise RuntimeError("BWIBBU_ALL 回空清單")
    except Exception as e:
        if os.path.exists(cache_path):
            print(f"[{label}] BWIBBU_ALL 取得失敗（{e}），退回上次快取")
            return json.load(open(cache_path))
        raise

def sector_pe():
    """{code:產業別}, {code:PE(openapi最新日)}。"""
    scp, pcp = os.path.join(CACHE, "sector.json"), os.path.join(CACHE, "pe.json")
    if os.path.exists(scp):
        sector = json.load(open(scp))
    else:
        # 公司基本資料只有 domains/company_roster 一個入口（t187ap03 CSV）
        sector = {r["公司代號"]: r.get("產業別", "") for r in fetch_roster("listed")}
        try:
            for r in fetch_roster("otc"):
                sector.setdefault(r["公司代號"], "OTC" + str(r.get("產業別", "")))
        except Exception:
            pass
        json.dump(sector, open(scp, "w"))
    return sector, _bwibbu_all(pcp, "PEratio", "sector_pe")

def ref_data():
    """發行股數(TWSE t187ap03_L)、PB、margin(券資比/使用率)。
    openapi 皆為最新日 → 回測近似、forward 準確（款6 PB、款7 margin）。"""
    shares = {}
    for r in fetch_roster("listed"):
        s = _f(r.get("已發行普通股數或TDR原股發行股數"))
        if s:
            shares[r["公司代號"]] = s
    # 上櫃發行股數。原本是 tpex_daily 從櫃買網頁端點順便帶回來的，該端點 2026-08-29
    # 移除後改由這裡補，取櫃買 OpenAPI 行情表的 `Capitals`。
    #
    # > [!WARNING]
    # > **不可改用 `mopsfin_t187ap03_O` 的 `IssueShares`**（MOPS 申報值）。那與櫃買
    # > 交易系統的發行股數是兩個不同的數，官方週轉率用的是交易系統那個。
    # > 2026-08-28 實測 5314 世紀*：交易系統 1,205,960,000、MOPS 申報 292,000,000，
    # > 差 4.13 倍 → 週轉率 1.86% vs 7.68%，直接讓款4 從沒命中變成誤報一檔
    # > （官方當天對 5314 只列款1）。FinMind 的 Shareholding 與市值/收盤也都回申報值，
    # > 三個來源一致地錯，只有 `Capitals` 對得上（887 檔逐檔比對零差異）。
    try:
        for r in fj("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes"):
            s = _f(r.get("Capitals"))
            if s:
                shares.setdefault(str(r.get("SecuritiesCompanyCode", "")).strip(), s)
    except Exception as e:
        print(f"[ref_data] 上櫃發行股數取得失敗，該市場週轉率將缺值: {e}")
    pb = _bwibbu_all(os.path.join(CACHE, "pb.json"), "PBratio", "ref_data")
    margin = {}
    # 融資融券開放資料只有 domains/margin_open_data 一個入口（空白回 None，與 _f 同）
    for code, r in fetch_twse_margin().items():
        fin, fin_lim = r["bal"], r["limit"]
        sht, sht_lim = r["shortBal"], r["shortLimit"]
        if not fin or fin <= 0:
            continue
        margin[code] = {
            "rq": (sht / fin * 100) if sht is not None else None,           # 券資比
            "fin_use": (fin / fin_lim * 100) if fin_lim else None,          # 融資使用率
            "sht_use": (sht / sht_lim * 100) if (sht is not None and sht_lim) else None,   # 融券使用率
        }
    return shares, pb, margin

def trading_days_back(date, n):
    """從 date 往前收集 n 個交易日（含 date），需能取得資料（快取或抓取）。"""
    out = []
    d = datetime.datetime.strptime(date, "%Y%m%d").date()
    for _ in range(n * 3):
        ymd = d.strftime("%Y%m%d")
        if mi_index(ymd):
            out.append(ymd)
        if len(out) >= n:
            break
        d -= datetime.timedelta(days=1)
    return list(reversed(out))

# ── 引擎輔助 ────────────────────────────────────────────────
def _series(loader, market_date, n):
    """回 (series, gaps)：series 為 [(date, data)] 由舊到新最多 n 個交易日；
    gaps 為「行事曆上是交易日、但該市場抓不到資料」的日期集合。

    **缺日不可與非交易日混為一談**：_ret_cum 取的是最後 n+1 個「有資料」的點，
    中間少一天，窗就會往前多吃一天、把多出來的漲幅算進去（見 _official_dates 的實例）。
    """
    out, gaps = [], set()
    cal = set(list_cached_days())         # 確定有開盤的日子（見 _official_dates）
    d = datetime.datetime.strptime(market_date, "%Y%m%d").date()
    for _ in range(n * 3):
        ymd = d.strftime("%Y%m%d")
        try:
            data = loader(ymd)
        except Exception:
            data = None                  # 網路失敗當缺日（不中斷整體），但要記進 gaps
        if data:
            out.append((ymd, data))
        elif ymd in cal:
            gaps.add(ymd)                # 是交易日卻沒資料 → 真的缺，不是休市
        if len(out) >= n:
            break
        d -= datetime.timedelta(days=1)
    return list(reversed(out)), gaps

def _ret(series, c, p):
    """c 的 p 營業日累積漲跌%（close[t]/close[t-(p-1)]-1）。資料不足回 None。"""
    if len(series) < p:
        return None
    old, new = series[-p][1].get(c), series[-1][1].get(c)
    if not old or not new or not old.get("close") or old["close"] <= 0:
        return None
    return (new["close"] - old["close"]) / old["close"] * 100

LIMIT_MOVE = 10.5      # 台股單日漲跌幅上限 10%（留 0.5 給 tick 誤差）

def _price_break(series, c, p):
    """c 在最近 p 個交易日窗內是否出現「非交易因素」跳空 → 該窗報酬率不可信。
    單日超過 ±10% 在台股不可能靠交易達成，必為減資/除權息/停牌復牌/新上市無漲跌幅。
    官方款1/款2 均明文排除非交易因素；不濾會產生假漲幅（實例：虹光 2380 減資停牌 8 日，
    復牌 6.60→21.50 = +226%，我們連喊 10 天「中長期漲太多」，官方一次都沒點名）。"""
    seq = [e[1][c]["close"] for e in series[-p:]
           if c in e[1] and e[1][c].get("close")]
    return _has_jump(seq)

def _has_jump(seq):
    return any(seq[i - 1] and abs(seq[i] / seq[i - 1] - 1) * 100 > LIMIT_MOVE
               for i in range(1, len(seq)))

def _cum_break(series, c, n=6):
    """款1 專用的跳空檢查：檢查的必須是 _ret_cum **實際用到的那 n+1 個價格點**。

    _price_break 看的是「市場最近 n 個交易日」，_ret_cum 看的是「這檔最近 n+1 筆有成交的價格」。
    停牌期間兩者不同：停牌 7 天的股票，前者窗內只剩復牌那一筆、看不到跳空，
    後者卻一路往回接到停牌前，把減資復牌的跳空算成漲幅。
    實例（2026-09 回測）：商丞 8277 停牌後 8.08→16.85、東訊 2321 15.1→26.0，
    被當成 6 日漲 70~110% 連報多日款1——上市櫃款1 誤報幾乎全是這種。"""
    seq = [e[1][c]["close"] for e in series if c in e[1] and e[1][c].get("close")]
    return _has_jump(seq[-(n + 1):])

def self_k1_history(series, sector, market, lookback=30):
    """自算的「近 lookback 日曾符合款1(25%版)」代號集合 —— 官方名單不可回溯的市場（上櫃）
    用它當款2 豁免的 proxy。純用手上的 series 逐日重算，不讀 predictions/，故與執行順序無關。
    比官方標籤粗（省略 PE 豁免、用同類≥5 判定），但豁免本身只是「曾被點名過」的粗篩。"""
    out = set()
    # 必須套**完整**款1 條件（高標 or 低標＋起迄價差）。只用 std2 當門檻的話，
    # 上櫃低標 23% 沒有價差把關會過度寬鬆 → 款2 被過度豁免（實測 TP 96→84）。
    for t in range(len(series) - 1, max(len(series) - 1 - lookback, 6), -1):
        t1 = k1_cfg(market, series[t][0])      # 每一天用當天施行的門檻
        today = series[t][1]
        rets, by_sec = {}, {}
        for c, row in today.items():
            cl = row.get("close")
            if cl is None or cl < PRICE_FLOOR:
                continue
            if _cum_break(series[:t + 1], c, 6):
                continue
            a = _ret_cum(series[:t + 1], c, 6)     # 同款1：逐日累加
            if a is None:
                continue
            rets[c] = a
            by_sec.setdefault(sector.get(c, "?"), []).append(rets[c])
        if not rets:
            continue
        mkt = statistics.mean(rets.values())
        peer = {s: statistics.mean(v) for s, v in by_sec.items()}
        pn = {s: len(v) for s, v in by_sec.items()}
        for c, a in rets.items():
            if abs(a - mkt) < t1["diff"]:
                continue
            if not _k1_base_ok(t1, a, _gap(series[:t + 1], c, 5)):
                continue
            s = sector.get(c, "?")
            if pn.get(s, 0) >= MIN_PEERS and abs(a - peer[s]) < t1["diff"]:
                continue
            out.add(c)
    return out

def _ret_cum(series, c, n=6):
    """款1 官方度量：**逐日漲跌幅算術累加**（非頭尾相除）。
    2026-08-03 用官方原文自述的百分比大規模驗證：475 筆款1 中，逐日累加吻合 95.8%、
    端點法(close[t]/close[t-5]) 僅 1.9%、(t-6) 僅 0.2% → 文件 §4.1 的候選 A 作廢，改用 C。
    「最近六個營業日(含當日)」實測 = **6 個日變動**（7 個價格點）。"""
    seq = [e[1][c]["close"] for e in series if c in e[1] and e[1][c].get("close")]
    if len(seq) < n + 1:
        return None
    seq = seq[-(n + 1):]
    return sum((seq[i] / seq[i - 1] - 1) * 100 for i in range(1, len(seq)) if seq[i - 1])

DAY_LIMIT = 10.0       # 台股單日漲跌幅上限 → 明天的 6 日累積只能在 base5 ± 10% 之間移動

# 兩條路徑取「最容易觸發」者。同一 rank 內用 _need 比較（漲側直接比所需漲幅：hold 為負、
# rise 為正，天然排在前；跌側比所需跌幅的絕對值）。**不可用 abs(pct) 排序**——hold 的
# |pct| 越小代表門檻價越高、其實越難觸發，會挑到錯的那條。
_KIND_RANK = {"certain": 0, "hold": 1, "rise": 1, "fall": 2}

def _trigger_route(base5, close, start, base_th, gap_th, mkt6, peer6, peer_ok_flag, diff=DIFF):
    """單一觸發路徑（高標版無價差要求；低標版另需起迄價差 ≥ gap_th）→ 明天的觸發價。"""
    ups = [base_th, (mkt6 + diff) if mkt6 is not None else base_th]
    dns = [-base_th, (mkt6 - diff) if mkt6 is not None else -base_th]
    if peer_ok_flag and peer6 is not None:
        ups.append(peer6 + diff)
        dns.append(peer6 - diff)
    up, dn = max(ups), min(dns)
    need_up, need_dn = up - base5, dn - base5

    # 起迄價差要求換算成價位 → 再換成相對今日收盤的漲跌幅，與累積漲跌幅要求取較嚴者。
    if gap_th is not None:
        need_up = max(need_up, ((start + gap_th) / close - 1) * 100)
        need_dn = min(need_dn, ((start - gap_th) / close - 1) * 100)

    if need_up <= -DAY_LIMIT or need_dn >= DAY_LIMIT:
        # 緩衝＝跌停（或漲停）之後距門檻還剩幾個百分點。門檻含「大盤均值+20%」，
        # 大盤明天續漲會把門檻墊高 → 緩衝薄的不可講「一定」，前端據此降級為「很可能」。
        margin = (need_dn - DAY_LIMIT) if need_dn >= DAY_LIMIT else (-need_up - DAY_LIMIT)
        kind, pct, p, need = "certain", None, None, -margin
    elif need_up <= 0:
        kind, pct, p, need = "hold", need_up, close * (1 + need_up / 100), need_up
    elif need_up <= DAY_LIMIT:
        kind, pct, p, need = "rise", need_up, close * (1 + need_up / 100), need_up
    elif need_dn >= -DAY_LIMIT:
        kind, pct, p, need = "fall", need_dn, close * (1 + need_dn / 100), -need_dn
    else:
        return None                                    # 明天到不了，不輸出（免得洗版）
    out = {"kind": kind, "price": round(p, 2) if p is not None else None,
           "pct": round(pct, 2) if pct is not None else None, "_need": need,
           "base5": round(base5, 2), "threshold": round(up, 2), "gap_required": gap_th}
    if kind == "certain":
        out["margin"] = round(margin, 2)
    return out

def _trigger(series, c, close, cfg_k1, mkt6, peer6, peer_ok_flag):
    """反推「明天要到什麼價位才會觸發款1」。

    款1 度量是**逐日漲跌幅累加**，所以明天的 6 日累積 = 最近 5 個日變動（已知）+ 明天的日變動。
    門檻已知 → 明天所需漲跌幅可直接解出，觸發價 = 今日收盤 ×(1+所需%)。**盤後即可定案，不需即時報價。**

    因為單日漲跌上限 ±10%，會出現三種質性結論：
      base5 已 ≥ 門檻+10 → 明天跌停也躲不掉（certain）
      base5 已 ≥ 門檻     → 不跌破某價位就觸發（hold）
      否則              → 要漲/跌到某價位才觸發（rise/fall），差太遠則明天到不了（None）

    款1 有兩條路徑（高標版 32%/30%、低標版 25%/23%＋起迄價差），兩條都算再取**最易觸發**者。
    2026-12-18 新制起只剩高標 35%、差幅 30%（見 RULE_2026_12_18），門檻由 k1_cfg() 依日期給。
    （2026-08-10 新制改的是款11 的高價股價差，不影響這裡，見 RULE_2026_08_10 下方 CAUTION。）

    門檻用「基準 vs 大盤均值±差幅」取較嚴者——即文件 §4.2 說的「有效門檻」，僅供顯示。
    大盤均值盤中會動，故觸發價是**估計值**，不是保證。
    """
    seq = [e[1][c]["close"] for e in series if c in e[1] and e[1][c].get("close")]
    if len(seq) < 6 or close is None or close <= 0:
        return None
    seq = seq[-6:]                                     # 6 個價格點 = 明天窗內已知的 5 個日變動
    if any(x is None or x <= 0 for x in seq):
        return None
    if _has_jump(seq):                                 # 窗內有減資／復牌跳空 → 累積值不可信，不報觸發價
        return None
    base5 = sum((seq[i] / seq[i - 1] - 1) * 100 for i in range(1, 6))

    routes = [(cfg_k1["std1"], None)]
    if cfg_k1.get("std2") is not None:                 # 2026-12-18 新制起沒有低標＋價差路徑
        routes.append((cfg_k1["std2"], cfg_k1["gap"]))
    # 明天那個 6 營業日窗的**起始日收盤** = seq[1]（明天入窗、最舊那天出窗）。
    # 不是 seq[0]——seq[0] 只參與累積漲跌幅的第一個日變動，價差窗比累積窗少一個點，見 _gap()。
    cands = [r for r in (_trigger_route(base5, close, seq[1], bt, gt, mkt6, peer6, peer_ok_flag,
                                        cfg_k1.get("diff", DIFF))
                         for bt, gt in routes) if r]
    if not cands:
        return None
    best = min(cands, key=lambda x: (_KIND_RANK[x["kind"]], x["_need"]))
    return {k: v for k, v in best.items() if k != "_need"}

def _gap(series, c, n=5):
    """款1 低標版「起迄兩營業日收盤價價差」= 最近 6 個營業日的**頭尾**收盤價差（n=5 個間隔）。

    **與 _ret_cum 的窗不同，這是刻意的。** 累積漲跌幅是 6 個日變動（7 個價格點，含窗前一日
    到窗首日那一段，已由官方原文 475 筆實證）；價差則是那 6 個營業日自己的頭尾，只有 6 個點。
    2026-08-09 用 35 交易日重掃兩種窗：7 點窗在 50 元時上市 FP 34/FN 16，6 點窗同門檻
    FP 10/FN 14（F1 93.6 → 96.8）→ 6 點窗才是官方定義。
    """
    seq = [e[1][c]["close"] for e in series if c in e[1] and e[1][c].get("close")]
    return abs(seq[-1] - seq[-(n + 1)]) if len(seq) >= n + 1 else None

def _volavg(series, c, n):
    """c 近 n 營業日（不含當日）平均成交量；有效日 <20 回 None。"""
    vs = [e[1][c]["vol"] for e in series[-(n + 1):-1] if c in e[1] and e[1][c].get("vol")]
    return statistics.mean(vs) if len(vs) >= 20 else None

def _mean(vals):
    vals = [v for v in vals if v is not None]
    return statistics.mean(vals) if vals else None

def _cap_wavg(pairs):
    """cap 加權平均：pairs=[(value, cap)]。"""
    num = den = 0.0
    for v, w in pairs:
        if v is not None and w:
            num += v * w
            den += w
    return (num / den) if den else None


# ── 規則引擎（單一市場）──────────────────────────────────────
def rules_for_market(market, market_date, sector, pe_api, shares_tw, pb, margin,
                      official_hist, disposed):
    loader = mi_index if market == "TWSE" else tpex_daily
    cfg = market_cfg(market, market_date)
    k1_today = k1_cfg(market, market_date)
    # 觸發價估的是「下一個交易日」→ 用隔天的門檻。施行日本身是交易日，比隔一個日曆天就夠。
    k1_next = k1_cfg(market, (datetime.datetime.strptime(market_date, "%Y%m%d")
                              + datetime.timedelta(days=1)).strftime("%Y%m%d"))
    # 款2 豁免用：近30日曾被官方公告款1 的代號（official_hist = official_index()）
    k1_recent = official_k1_recent(official_hist, market_date) if official_hist else set()
    series, gaps = _series(loader, market_date, 90)
    recent = {d for d, _ in series[-7:]} | gaps
    near_gaps = sorted(g for g in gaps if g >= min(recent, default=market_date))
    if near_gaps:
        # 款1 的 6 日窗會吃到缺日 → 算出來的累積漲跌幅是灌水的，整個市場跳過比出錯好。
        # 資料補上後（下一班或手動 predict）就會自動恢復。
        print(f"[{market}] {market_date} 近 7 個交易日內有缺日 {near_gaps} → 略過該市場（避免 6 日窗灌水）")
        return [], {}
    if not series or series[-1][0] != market_date:
        # 該市場當日尚未發布收盤（上櫃比上市晚），整個市場略過。回傳型別要與正常路徑一致，
        # 否則 predict 端的 tuple 拆解會拋錯、被 except 吞掉，變成「上櫃無聲消失」。
        print(f"[{market}] {market_date} 尚無收盤資料，略過該市場")
        return [], {}
    # 上櫃官方名單不可回溯（目前僅累積數日）→ 官方覆蓋不足時改用自算款1 歷史當 proxy，
    # 否則豁免形同失效、冷卻股舊帳會一路累積成假 danger（見文件 §0f）。
    cov, tot = official_coverage(market, market_date)
    if tot and cov < tot * 0.5:
        k1_recent |= self_k1_history(series, sector, market)
    # 款1 本益比豁免與款6 都用「當日」PE/PB。FinMind TaiwanStockPER 上市上櫃都有
    # （2026-11-04 實測 1,980 筆，含群聯、信驊）。原本只給上市用，上櫃 PE 一律是空值
    # （BWIBBU_ALL 只有上市）→ 上櫃款1 的 PE≥65 豁免從沒作用、款6 回測 0/85。
    day_pb = pb_pe_daily(market_date)
    today = series[-1][1]
    prev = series[-2][1] if len(series) >= 2 else {}

    # ── 每檔基礎 metrics ──
    M = {}
    for c, row in today.items():
        cl = row["close"]
        sh = row.get("shares") or shares_tw.get(c)          # 發行股數：OTC 直接有、TWSE 查 openapi
        turn = (row["vol"] / sh * 100) if (sh and row.get("vol")) else None
        va60 = _volavg(series, c, 60)
        M[c] = {
            "name": row["name"], "close": cl, "open": row.get("open"),
            "vol": row.get("vol"), "amount": row.get("amount"),
            "pe": ((day_pb or {}).get(c, {}).get("pe")
                   or (row.get("pe") if row.get("pe") is not None else pe_api.get(c))),
            "pb": (day_pb or {}).get(c, {}).get("pb") or pb.get(c),
            "shares": sh, "turnover": turn,
            "vol_ratio": (row["vol"] / va60) if (va60 and row.get("vol")) else None,
            "ret6": _ret_cum(series, c, 6),        # 款1：逐日累加（官方算法，見 _ret_cum）
            "ret30": _ret(series, c, 30), "ret60": _ret(series, c, 60), "ret90": _ret(series, c, 90),
            "sector": sector.get(c, "?"),
        }

    # ── 市場/同類 aggregates ──
    def agg(key):
        mkt = _mean([M[c][key] for c in M])
        grp = {}
        for c in M:
            if M[c][key] is not None:
                grp.setdefault(M[c]["sector"], []).append(M[c][key])
        peer = {s: statistics.mean(v) for s, v in grp.items()}
        peer_n = {s: len(v) for s, v in grp.items()}
        return mkt, peer, peer_n
    A6 = agg("ret6"); A30 = agg("ret30"); A60 = agg("ret60"); A90 = agg("ret90")
    Avr = agg("vol_ratio"); Atn = agg("turnover")
    # 款6 的 PE/PB 比較基準用**簡單平均**，不是市值加權。
    # 2026-08-03 以官方案例校準（雙鍵 4764 07/28，官方明列「PB 9.93 達類股四倍以上」）：
    #   同業PB 市值加權 2.66 → ×4=10.66 > 9.93 判不過；簡單平均 2.29 → ×4=9.17 < 9.93 判過 ✓
    #   全市場PB 市值加權 8.54（被台積電等權值股灌爆）→ ×2=17.09；簡單平均 2.62 → ×2=5.24 ✓
    mkt_pe_w = _mean([M[c]["pe"] for c in M if (M[c]["pe"] or 0) > 0])     # 虧損公司沒有本益比，不進平均
    mkt_pb_w = _mean([M[c]["pb"] for c in M])
    sec_pb_w = {}
    for c in M:
        sec_pb_w.setdefault(M[c]["sector"], []).append(M[c]["pb"])
    sec_pb_w = {s: _mean(v) for s, v in sec_pb_w.items()}

    def peer_ok(s, peer_n, c):
        """款1類股比較是否適用：同類≥5 且 PE 非(<0或≥60)。"""
        p = M[c]["pe"]
        pe_hi = cfg["pe_hi"]
        return peer_n.get(s, 0) >= MIN_PEERS and not (p is not None and (p < PE_LO or p >= pe_hi))

    hits, triggers = {}, {}
    def add(c, rule):
        hits.setdefault(c, {"code": c, "name": M[c]["name"], "market": market,
                            "close": M[c]["close"], "rules": []})["rules"].append(rule)

    for c in M:
        m = M[c]
        cl = m["close"]
        if cl is None or cl < PRICE_FLOOR:
            continue
        s = m["sector"]

        # ── 明天的觸發價（反推，盤後即可定案）──
        tg = _trigger(series, c, cl, k1_next, A6[0],
                      A6[1].get(s), peer_ok(s, A6[2], c))
        if tg:
            triggers[c] = {"name": m["name"], "market": market, "close": cl, **tg}

        # ── 款1 ──（並算出 k1_25 供款3/4/7 前置）
        k1_25 = False
        if m["ret6"] is not None and not _cum_break(series, c, 6):
            a, mkt6, peer6, pn6 = m["ret6"], A6[0], A6[1], A6[2]
            papp = peer_ok(s, pn6, c)
            mdiff = abs(a - mkt6) if mkt6 is not None else None
            pdiff = abs(a - peer6[s]) if (papp and s in peer6) else None
            t = k1_today
            m_ok = mdiff is not None and mdiff >= t["diff"]
            p_ok = (pdiff is not None and pdiff >= t["diff"]) if papp else True
            g = _gap(series, c, 5)          # 6 個營業日的頭尾價差，非 _ret_cum 的 7 點窗
            base_ok = _k1_base_ok(t, a, g)
            if base_ok and m_ok and p_ok:
                # 標籤沿用舊字串（前端與歷史快照都看這兩個值）；新制只會出現高標版
                std = "32%版" if abs(a) > t["std1"] else "25%版"
                add(c, {"clause": 1, "standard": std,
                        "metrics": {"return_6d": round(a, 2), "market_diff": round(mdiff, 2) if mdiff else None,
                                    "peer_diff": round(pdiff, 2) if pdiff is not None else None,
                                    "peer_applicable": papp,
                                    # 實際起迄價差留檔：門檻是逆推校準值，日後重掃門檻不必再全期重跑 predict
                                    "gap": round(g, 2) if g is not None else None},
                        "thresholds": {"return": t["std1"] if std == "32%版" else t["std2"], "diff": t["diff"]},
                        "reason": f"6日累積{a:+.1f}%(>{t['std2' if std=='25%版' else 'std1']:g}%) 且 與大盤差{mdiff:.1f}%"
                                  + (f"、與同類差{pdiff:.1f}%(均≥{t['diff']:g}%)" if papp and pdiff is not None else "、同類比較豁免")})
            # k1_25：符合款1「25%版」門檻（供款3/4/7 前置）。
            # 刻意不套價差／2026-08 新制的高價股限制——這是對帳校準出來的寬鬆前置，
            # 綁上款1 的完整條件會連動改變款3/4/7 的命中率，需另行校準才能動。
            # 前置的差幅仍是 20（新制只改款1 的差幅，見 RULE_2026_12_18）。
            m_pre = mdiff is not None and mdiff >= DIFF
            p_pre = (pdiff is not None and pdiff >= DIFF) if papp else True
            k1_25 = (abs(a) > t["pre"]) and m_pre and p_pre

        # ── 款2（30/60/90 中長期）── 需長期資料 + 方向 + 豁免
        for p in (30, 60, 90):
            r = m[f"ret{p}"]
            if r is None:
                continue
            ret_th, diff_th = cfg["k2"][p]
            if cfg["k2_low"] and cl < 5:            # 上櫃低價股特別門檻
                ret_th = cfg["k2_low"][p]
            if abs(r) <= ret_th:
                continue
            if _price_break(series, c, p):        # 非交易因素跳空 → 該期報酬不可信
                continue
            Ap = {30: A30, 60: A60, 90: A90}[p]
            mkt_p, peer_p, pn_p = Ap
            papp = pn_p.get(s, 0) >= MIN_PEERS
            mdiff = abs(r - mkt_p) if mkt_p is not None else None
            pdiff = abs(r - peer_p[s]) if (papp and s in peer_p) else None
            if not (mdiff is not None and mdiff >= diff_th):
                continue
            if papp and not (pdiff is not None and pdiff >= diff_th):
                continue
            # 方向：漲幅觸發須收紅（今收>昨收）、跌幅須收黑
            pc = prev.get(c, {}).get("close")
            if pc is not None:
                if r > 0 and not (cl > pc):
                    continue
                if r < 0 and not (cl < pc):
                    continue
            # 款2 的兩條除外（附件「詳細數據及除外情形」第三條第二項），都看「當下的 6 日表現」。
            # 「差幅均未達」＝與全體**及**同類的差幅**都**未達才除外；同類比較不適用時只看全體。
            r6 = m["ret6"]
            md6 = abs(r6 - A6[0]) if (r6 is not None and A6[0] is not None) else None
            pd6 = (abs(r6 - A6[1][s]) if (r6 is not None and peer_ok(s, A6[2], c) and s in A6[1])
                   else None)
            # md6/pd6 用預設參數綁住這一輪的值（ruff B023：閉包不綁迴圈變數）
            def _small(th, md6=md6, pd6=pd6):
                return md6 is not None and md6 < th and (pd6 is None or pd6 < th)
            # 第四款：近 60 營業日曾發布處置，且**最近一次處置的原因只有本款（30/60/90 日漲幅）**。
            #   (一) 6 日累積未超過 10%  (二) 超過但差幅均未達 5%  (三) 方向相反
            # 2026-11-04 依條文更正：原本只要曾處置就豁免，但多數處置是因款1 → 官方照列款2
            # （大量、AMAX、玉晶光、川湖、陽程、富喬 6 例官方照列；美而快 5321 上次處置只因款2 → 官方未列）。
            if c in disposed and r6 is not None and (
                    abs(r6) <= K2_EX_DISPOSED_RET or _small(K2_EX_DISPOSED_DIFF) or r6 * r < 0):
                continue
            # 第三款：近 30 營業日曾因款1 公布注意。
            #   (一) 6 日累積未超過 25%（上櫃 2026-12-17 以前 27%）  (二) 超過但差幅均未達 20%  (三) 方向相反
            # 原本用 k1_25 判斷，那是「任一差幅未達就除外」，比條文寬；這裡照條文寫。
            if c in k1_recent and (r6 is None or abs(r6) <= cfg["k1"].get("pre", cfg["k1"]["std2"])
                                   or _small(DIFF) or r6 * r < 0):
                continue
            add(c, {"clause": 2, "standard": f"{p}日",
                    "metrics": {f"return_{p}d": round(r, 2), "market_diff": round(mdiff, 2),
                                "peer_diff": round(pdiff, 2) if pdiff is not None else None},
                    "thresholds": {"return": ret_th, "diff": diff_th},
                    "reason": f"{p}日累積{r:+.1f}%(>{ret_th}%) 且 與大盤差{mdiff:.1f}%(≥{diff_th}%)"})

        # ── 款3（量能）── 前置：款1 25%版
        if k1_25 and m["vol_ratio"] is not None and Avr[0] is not None:
            vr, mkt_vr = m["vol_ratio"], Avr[0]
            ex = (m["turnover"] is not None and m["turnover"] < K3_EX_TURN) or (m["vol"] is not None and m["vol"] < K3_EX_VOL)
            if not ex and vr >= K3_VOLX and (vr - mkt_vr) >= K3_XSPREAD:
                add(c, {"clause": 3, "standard": "量能",
                        "metrics": {"vol_ratio": round(vr, 2), "market_vol_ratio": round(mkt_vr, 2),
                                    "spread": round(vr - mkt_vr, 2)},
                        "thresholds": {"vol_ratio": K3_VOLX, "spread": K3_XSPREAD},
                        "reason": f"當日量為近60日均量{vr:.1f}倍(≥5) 且 放大倍數比全市場多{vr-mkt_vr:.1f}倍(≥4)"})

        # ── 款4（週轉率）── 前置：款1 25%版
        if k1_25 and m["turnover"] is not None and Atn[0] is not None:
            tn, mkt_tn, th, spread_th = m["turnover"], Atn[0], cfg["k4_turn"], cfg["k4_spread"]
            if tn >= th and (tn - mkt_tn) >= spread_th:
                add(c, {"clause": 4, "standard": "週轉率",
                        "metrics": {"turnover": round(tn, 2), "market_turnover": round(mkt_tn, 2),
                                    "spread": round(tn - mkt_tn, 2)},
                        "thresholds": {"turnover": th, "spread": spread_th},
                        "reason": f"當日週轉率{tn:.1f}%(≥{th}%)"
                                  + (f" 且 高於全市場{tn-mkt_tn:.1f}pp(≥{spread_th:g}pp)" if spread_th else "")})

        # ── 款6（PE/PB + 量能）── 部分：只算「同產業PB×4」附加條件
        pe_bad = (m["pe"] is not None and m["pe"] < 0) or \
                 (m["pe"] is not None and m["pe"] >= K6_PE and mkt_pe_w and m["pe"] >= mkt_pe_w * K6_MULT)
        if pe_bad and m["pb"] is not None and m["pb"] >= K6_PB and mkt_pb_w and m["pb"] >= mkt_pb_w * K6_MULT \
           and m["turnover"] is not None and m["turnover"] >= K6_TURN and m["vol"] is not None and m["vol"] >= K6_VOL:
            sec_ok = sec_pb_w.get(s) and m["pb"] >= sec_pb_w[s] * K6_SECPB_MULT
            if sec_ok:                                     # 三選一：僅同產業PB×4 可自算
                add(c, {"clause": 6, "standard": "PE/PB+同業PB",
                        "metrics": {"pe": m["pe"] if m["pe"] > 0 else None, "pb": m["pb"], "market_pb_w": round(mkt_pb_w, 2),
                                    "sector_pb_w": round(sec_pb_w[s], 2), "turnover": round(m["turnover"], 2)},
                        "thresholds": {"pb": K6_PB, "sector_pb_mult": K6_SECPB_MULT},
                        "reason": f"{'虧損（無本益比）' if m['pe'] < 0 else 'PE=' + str(m['pe'])}/PB={m['pb']}(≥6且≥市場2倍) 且 PB≥同業{K6_SECPB_MULT}倍 且 週轉{m['turnover']:.1f}%≥5、量≥3000張"})

        # ── 款7（券資比）── 前置：款1 25%版；margin 為最新日（forward 準）
        mg = margin.get(c)
        if k1_25 and mg and mg["rq"] is not None and mg["fin_use"] is not None and mg["sht_use"] is not None:
            if mg["rq"] >= K7_RQ and mg["fin_use"] >= K7_FIN and mg["sht_use"] >= K7_SHORT:
                add(c, {"clause": 7, "standard": "券資比",
                        "metrics": {"rq_ratio": round(mg["rq"], 2), "fin_use": round(mg["fin_use"], 2),
                                    "sht_use": round(mg["sht_use"], 2)},
                        "thresholds": {"rq": K7_RQ, "fin_use": K7_FIN, "sht_use": K7_SHORT},
                        "note": "margin為openapi最新日，回測近似；6日最低券資比放大4倍條件需歷史，暫略",
                        "reason": f"券資比{mg['rq']:.1f}%(≥20) 且 融資使用率{mg['fin_use']:.1f}%(≥25) 且 融券使用率{mg['sht_use']:.1f}%(≥15)"})

    return list(hits.values()), triggers


def predict(market_date):
    days = trading_days_back(market_date, 6)
    if len(days) < 6:
        print(f"[predict] {market_date} 交易日不足6天（需先回補快取）: {days}")
        return
    sector, pe_api = sector_pe()
    shares_tw, pb, margin = ref_data()
    official_hist = official_index()          # 官方注意名單（含款號）→ 款2 豁免
    disposed = disposed_recent(market_date, idx=official_hist)   # 以預測當日為準，不可用 taipei_now().strftime("%Y%m%d")
    hits, triggers = [], {}
    for mkt in ("TWSE", "TPEx"):
        try:
            h, t = rules_for_market(mkt, market_date, sector, pe_api, shares_tw, pb, margin, official_hist, disposed)
            hits += h
            triggers.update(t)
        except Exception as e:
            print(f"[predict] {mkt} 引擎錯誤: {e}")
    rec = {"market_date": market_date, "prediction_generated_at": _now(),
           "engine": "multi-clause-v2", "clauses": [1, 2, 3, 4, 6, 7],
           "markets": sorted({h["market"] for h in hits} | {t["market"] for t in triggers.values()}),
           "predicted_codes": [h["code"] for h in hits], "hits": hits, "triggers": triggers}
    if len(rec["markets"]) < 2:
        print(f"[predict] ⚠️ 只有 {rec['markets']} 有資料 —— 另一市場當日收盤可能尚未發布，"
              f"該市場個股會整批從預警名單消失")
    json.dump(rec, open(os.path.join(PRED, f"pred_{market_date}.json"), "w"), ensure_ascii=False, indent=2)
    by = {}
    for h in hits:
        for r in h["rules"]:
            by.setdefault(r["clause"], set()).add(h["code"])
    summary = " ".join(f"款{k}={len(by[k])}" for k in sorted(by))
    print(f"[predict] {market_date}: 命中 {len(hits)} 檔（{summary or '無'}）")


def backtest(n=30, end=None):
    """一次生成近 n 個交易日 prediction（refs 只抓一次，回測用）。"""
    end = end or taipei_now().strftime("%Y%m%d")
    days = trading_days_back(end, n)
    sector, pe = sector_pe()
    shares, pb, margin = ref_data()
    hist = official_index()
    for d in days:
        disp = disposed_recent(d, idx=hist)   # 逐日算：款2 豁免的處置名單以該日為準，不可全期共用
        hits, triggers = [], {}
        for mkt in ("TWSE", "TPEx"):
            try:
                h, t = rules_for_market(mkt, d, sector, pe, shares, pb, margin, hist, disp)
                hits += h
                triggers.update(t)
            except Exception as e:
                print(f"  {d} {mkt} err: {e}")
        rec = {"market_date": d, "prediction_generated_at": _now(),
               "engine": "multi-clause-v2", "clauses": [1, 2, 3, 4, 6, 7],
               "predicted_codes": [h["code"] for h in hits], "hits": hits, "triggers": triggers}
        json.dump(rec, open(os.path.join(PRED, f"pred_{d}.json"), "w"), ensure_ascii=False, indent=2)
    print(f"[backtest] 生成 {len(days)} 日 prediction: {days[0]}~{days[-1]}")

def explain(code, market_date=None):
    market_date = market_date or _latest_pred()
    p = json.load(open(os.path.join(PRED, f"pred_{market_date}.json")))
    h = next((x for x in p["hits"] if x["code"] == code), None)
    if not h:
        print(f"{code} 於 {market_date} 未命中任何款")
        return
    print(f"\n=== {code} {h['name']}（{h['market']}，收盤 {h['close']}）@ {market_date} ===")
    for r in h["rules"]:
        print(f"  ● 款{r['clause']}（{r['standard']}）：{r['reason']}")
        if r.get("note"):
            print(f"      ⚠️ {r['note']}")

def _latest_pred():
    ps = sorted(f[5:13] for f in os.listdir(PRED) if f.startswith("pred_"))
    return ps[-1] if ps else taipei_now().strftime("%Y%m%d")


def notice():
    """抓當前官方 notice+notetrans 原文快照 + 更新處置名單。announcement_date = 今天。"""
    refresh_punish()
    ann = taipei_now().strftime("%Y%m%d")
    raw = {}
    for ep in ("notice", "notetrans"):
        try:
            raw[ep] = fj(f"https://openapi.twse.com.tw/v1/announcement/{ep}")
        except Exception as e:
            raw[ep] = {"error": str(e)}
    codes = {}
    for r in raw.get("notice", []) or []:
        if isinstance(r, dict) and r.get("Code"):
            codes[r["Code"]] = {"name": r.get("Name"), "reason_raw": r.get("TradingInfoForAttention", ""),
                                "count": r.get("NumberOfAnnouncement"), "src": "notice"}
    counter = {}
    for r in raw.get("notetrans", []) or []:
        if isinstance(r, dict) and r.get("Code"):
            counter[r["Code"]] = {"name": r.get("Name"),
                                  "criteria_raw": r.get("RecentlyMetAttentionSecuritiesCriteria", "")}
    tpex_note = _tpex_note_rows()
    rec = {"official_announcement_date": ann, "captured_at": _now(),
           "official_codes": list(codes), "detail": codes,
           "counter_codes": list(counter), "counter_detail": counter,
           "tpex_counter_detail": tpex_note, "raw": raw}
    json.dump(rec, open(os.path.join(NOTI, f"notice_{ann}.json"), "w"), ensure_ascii=False, indent=2)
    print(f"[notice] {ann}: 官方注意 {len(codes)} 檔 -> {list(codes)}；"
          f"上櫃再1次就處置 {len(tpex_note)} 檔 -> {list(tpex_note)}")

def _tpex_note_rows():
    """上櫃「注意累計次數異常」名單（櫃買 OpenAPI，開放資料）：官方認定**再被注意 1 次就處置**。

    等於上市 notetrans 的上櫃版，但**當天就有**（2026-11-04 15 時已含當日），上市版要晚一天。
    回 {code: {"name", "date", "criteria_raw"}}，只留四碼股票；抓不到回 {}（不影響主流程）。"""
    out = {}
    try:
        for r in fj("https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_note"):
            code = str(r.get("SecuritiesCompanyCode") or "").strip()
            if is_tw_stock(code):
                out[code] = {"name": str(r.get("CompanyName") or "").strip(),
                             "date": str(r.get("Date") or "").strip(),
                             "criteria_raw": str(r.get("AccumulationSituation") or "")}
    except Exception as e:
        print(f"[notice] 上櫃注意累計名單抓取失敗（不影響主流程）: {e}")
    return out

def _note_path(text):
    """官方累計說明 → 差 1 次的那條處置路徑。
    「連續二次」＝連 3 日款1、「連續四次」＝連 5 日、「已有五次」＝10 日內 6 日、「已有十一次」＝30 日內 12 日。"""
    if "連續二次" in text:
        return "連續3日款1"
    if "連續四次" in text:
        return "連續5日"
    m = re.search(r"已有([一二三四五六七八九十]+)次", text)
    n = _cn2int(m.group(1)) if m else None
    return {5: "10日內6日", 11: "30日內12日"}.get(n)

def tpex_note_today(as_of):
    """as_of 當天的上櫃「再 1 次就處置」名單（取 notices/ 裡最新一份快照中 date==as_of 的列）。"""
    for f in sorted((x for x in os.listdir(NOTI) if x.startswith("notice_")), reverse=True)[:3]:
        det = json.load(open(os.path.join(NOTI, f))).get("tpex_counter_detail") or {}
        hit = {c: v for c, v in det.items() if v.get("date") == as_of}
        if hit:
            return hit
    return {}

def list_cached_days():
    """確定有開盤的交易日：舊 mi_ 快取（MI_INDEX 時期，停在 2026-08-28）∪ 有官方注意名單的日子。

    只看 mi_ 的話 8/28 之後全部消失——缺日偵測、30 日官方覆蓋率、款2「近 60 日曾處置」
    的回看窗都會停在 8 月。mi_ 佔位檔（{"stat": "NO_DATA"}）用檔案大小排除。"""
    mi = {f[3:11] for f in os.listdir(CACHE)
          if f.startswith("mi_") and f.endswith(".json")
          and os.path.getsize(os.path.join(CACHE, f)) > 1000}
    return sorted(mi | _official_dates())

# ── 官方注意名單「帶款號」封存（可回溯）───────────────────────
# 證交所 openapi 的 notice 回空、notetrans 無款號且只回最新日；
# 上市改用 rwd 端點（吃 startDate/endDate 可回溯，原文含「第X款」）。
# 上櫃走櫃買 OpenAPI 當日快照，沒有歷史 → 只能每天 forward 累積。
_CN = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
       "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12, "十三": 13, "十四": 14}
_CLAUSE_RE = re.compile(r"第([一二三四五六七八九十]+)款")

def _clauses(text):
    return sorted({_CN[c] for c in _CLAUSE_RE.findall(text or "") if c in _CN})

def _roc_ymd(s):
    """民國日期（1150803、115/08/03、115.08.03、115年8月3日）→ 本檔內部的 20260803；格式不對回 None。"""
    iso = roc_to_iso(s)
    return iso.replace("-", "") if iso else None

# 官方注意名單的來源分兩邊：
#
# **上櫃走 OpenAPI**（開放資料）。2026-08-29 對帳：同一天 23 筆，name／market／close／
# clauses 逐欄位與網頁端點完全相同。
#
# > [!WARNING]
# > **上市不能用 `openapi.twse.com.tw/v1/announcement/notice`——它回空的。**
# > 2026-08-29 起每晚實測只回一列欄位全空的佔位資料（2026-12-10 22:24 仍然如此），
# > 曾因此誤判「當天證交所沒有公布注意股」。
# > 上市改走政府資料開放平臺的同名資料集（34000「集中市場當日公布注意股票」，
# > `www.twse.com.tw/announcement/notice?response=open_data`），可帶 startDate/endDate。
# > 2026-12-10 對帳：當日 13 筆、12/01～12/09 共 159 筆與原網頁端點逐日一致。
def _official_rows_openapi():
    """當日注意名單（**僅上櫃**，開放資料）。回 [] 表示當天櫃買沒有公布。"""
    out = []
    try:
        for r in fj("https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_information"):
            code = str(r.get("SecuritiesCompanyCode") or "").strip()
            ann = _roc_ymd(str(r.get("Date") or ""))
            if code and ann:
                text = str(r.get("TradingInformation") or "")
                out.append({"date": ann, "code": code, "name": str(r.get("CompanyName") or ""),
                            # 櫃買 OpenAPI 沒有「累計次數」欄；official_index() 不讀 count，
                            # 只用 code/name/market/close/clauses，所以缺這欄不影響下游。
                            "market": "TPEx", "count": None,
                            "close": _f(r.get("ClosePrice")), "text": text,
                            "clauses": _clauses(text)})
    except Exception as e:
        print(f"[backfill] 上櫃（OpenAPI）抓取失敗: {e}")

    # 抓到列卻一款都解不出來 = 欄位語意變了。這種壞法會讓款2 豁免與 reconcile 靜默失準，
    # 必須吵出來，不能當成「今天沒有注意股」。
    if out and not any(r["clauses"] for r in out):
        print(f"[backfill] ⚠️ OpenAPI 回 {len(out)} 筆但無一解出款號，請檢查欄位是否變更")
    return out

# 開放資料 CSV 的欄位順序（與原網頁端點 JSON 的 data 欄位相同）
_NOTICE_HEADER = ["編號", "證券代號", "證券名稱", "累計次數", "注意交易資訊", "日期", "收盤價"]

def _official_rows_twse(start, end):
    """上市注意名單（政府資料開放平臺 34000，開放授權）。可帶 startDate/endDate 回溯。"""
    out = []
    for r in fcsv("https://www.twse.com.tw/announcement/notice"
                  f"?response=open_data&startDate={start}&endDate={end}", _NOTICE_HEADER):
        ann = _roc_ymd(r[5])
        if ann:
            out.append({"date": ann, "code": r[1], "name": r[2], "market": "TWSE",
                        "count": _f(r[3]), "close": _f(r[6]), "text": r[4],
                        "clauses": _clauses(r[4])})
    return out

def _save_official(rows):
    """依公告日分檔存 notices/official_{ann}.json；同市場覆寫、他市場保留（TWSE/TPEx 分開抓）。"""
    by = {}
    for r in rows:
        by.setdefault(r["date"], []).append(r)
    for ann, rs in by.items():
        fp = os.path.join(NOTI, f"official_{ann}.json")
        keep = []
        if os.path.exists(fp):
            markets = {r["market"] for r in rs}
            keep = [r for r in json.load(open(fp)).get("rows", []) if r.get("market") not in markets]
        json.dump({"date": ann, "captured_at": _now(),
                   "source": "twse-opendata/tpex-openapi（原文含款號）", "rows": keep + rs},
                  open(fp, "w"), ensure_ascii=False, indent=2)
    return by

def backfill_notice(start=None, end=None):
    """
    更新官方注意名單（含款號）→ notices/official_*.json。

    **不帶日期（每日排程走這條）**：上櫃走 OpenAPI 當日快照，上市走開放資料近 60 天
    （上市的 OpenAPI 版回空，改用政府資料開放平臺版，見上方 WARNING）。

    **帶日期（手動補洞走這條）**：只補上市（開放資料可帶日期回溯）。上櫃**不補**：2026-11-04 起
    不再碰櫃買網站內部 JSON（`bulletin/attention`，非開放資料），OpenAPI 又沒有歷史，
    排程兩班都漏掉的那天上櫃名單就是缺的。
        python3 -m finance_tools.disposition.p1_reconcile backfill-notice 20260801 20260828
    """
    auto = not (start and end)
    end = end or taipei_now().strftime("%Y%m%d")
    start = start or (datetime.datetime.strptime(end, "%Y%m%d")
                      - datetime.timedelta(days=60)).strftime("%Y%m%d")

    rows = []
    # 上櫃只有 OpenAPI 當日快照，手動補洞時略過（_save_official 只覆寫抓到的市場，既有上櫃列保留）
    sources = [("上市", lambda: _official_rows_twse(start, end))]
    if auto:
        sources.append(("上櫃", _official_rows_openapi))
    else:
        print("[backfill] 上櫃沒有可回溯的開放資料，只補上市")
    for label, fn in sources:
        try:
            rows += fn()
        except Exception as e:
            print(f"[backfill] {label}抓取失敗: {e}")
    by = _save_official(rows)
    if auto and not any(r["market"] == "TPEx" and r["date"] == end for r in rows):
        # 櫃買 OpenAPI 還停在前一天：今天上櫃只能用自算，22:30 備援班會因此重跑（見 workflow gate）
        print(f"[backfill] ⚠️ 上櫃注意名單還沒有 {end} 的資料，今天上櫃改用自算")
    src = "上市開放資料＋上櫃 OpenAPI" if auto else "上市開放資料補洞"
    print(f"[backfill] {start}~{end}（{src}）: {len(rows)} 筆 / {len(by)} 個公告日")

def official_index():
    """{公告日: {代號: {"name","market","clauses":[...]}}}（排除權證）。"""
    out = {}
    for f in sorted(os.listdir(NOTI)):
        if not (f.startswith("official_") and f.endswith(".json")):
            continue
        rec = json.load(open(os.path.join(NOTI, f)))
        for r in rec.get("rows", []):
            if not is_tw_stock(r.get("code", "")):
                continue
            e = out.setdefault(rec["date"], {}).setdefault(
                r["code"], {"name": r.get("name"), "market": r.get("market"),
                            "close": r.get("close"), "clauses": set()})
            e["clauses"] |= set(r.get("clauses") or [])
    return out

def official_markets():
    """{公告日: {有抓到名單的市場}}。上櫃只有最近兩日 → 其餘日不可拿來算 FP。"""
    out = {}
    for f in sorted(os.listdir(NOTI)):
        if f.startswith("official_") and f.endswith(".json"):
            rec = json.load(open(os.path.join(NOTI, f)))
            out[rec["date"]] = {r.get("market") for r in rec.get("rows", [])}
    return out

def _trading_axis(idx=None):
    """交易日軸：mi_ 快取日 ∪ 官方公告日（兩者皆為交易日）。"""
    return sorted(set(list_cached_days()) | set(idx if idx is not None else official_index()))

def official_coverage(market, market_date, lookback=30):
    """近 lookback 個交易日內，該市場有官方名單的天數 / 總天數。"""
    avail = official_markets()
    axis = [d for d in _trading_axis() if d <= market_date][-lookback:]
    return sum(1 for d in axis if market in avail.get(d, set())), len(axis)

def official_k1_recent(idx, market_date, lookback=30):
    """近 lookback 個交易日內曾被官方公告款1 的代號（用於款2 豁免）。
    公告日 D 對應觸發日 D-1；30 日回看窗誤差一天不影響，直接用公告日軸。"""
    axis = [d for d in _trading_axis(idx) if d <= market_date][-lookback:]
    if not axis:
        return set()
    lo = axis[0]
    return {c for ann, m in idx.items() if lo <= ann <= market_date
            for c, v in m.items() if 1 in v["clauses"]}

# ── 官方處置名單 ────────────────────────────────────────────
# FinMind `TaiwanStockDispositionSecuritiesPeriod`：**一支同時涵蓋上市、上櫃、興櫃與
# 可轉債**，取代原本證交所 rwd 與櫃買 bulletin 兩支網頁端點（2026-08-26 來函後移除）。
#
# **不可改用 openapi/announcement/punish**：那支只回「已生效中」的處置，看不到「已公布、
# 尚未生效」。實例 2026-08-07：川湖等 5 檔當晚公布、08/10 生效，openapi 當晚查為空。
# FinMind 沒這問題——`date` 是公布日、`period_start` 是生效日，兩者分開，實測川湖確實
# 出現在 08-07。且支援日期區間，回補能力與原端點相同。
#
# 對帳紀錄：2026-07-13~08-14 區間，既有 133 筆 vs FinMind 134 筆，兩邊都有 130 筆；
# 只在既有的 3 筆代號是空字串（舊解析產生的垃圾列），只在 FinMind 的 4 筆是多涵蓋的
# （含興櫃 7898）。FinMind 是超集合。
_COND_STREAK = [
    (re.compile(r"連續([一二三四五六七八九十0-9]+)次"), lambda m: f"連續{_cn2int(m.group(1))}日"),
    (re.compile(r"最近([一二三四五六七八九十0-9]+)個營業日已有([一二三四五六七八九十0-9]+)次"),
     lambda m: f"{_cn2int(m.group(1))}日內{_cn2int(m.group(2))}次"),
]

def _streak_from_condition(cond):
    """上市處置公告的 condition 是處置標準（連續三次／最近十個營業日已有六次），
    不是注意款別；轉成與 _disp_reason 同格式的 streak 字串。"""
    for pat, fmt in _COND_STREAK:
        m = pat.search(cond or "")
        if m:
            return fmt(m)
    return None

def _punish_rows_tpex_openapi():
    """上櫃處置（櫃買 OpenAPI，開放資料）。回近六個公布日，**含已公布未生效**且帶公告全文。

    存在的理由是補 FinMind 的延遲：2026-08-29 中午實測 FinMind 最新只到 08-27，
    而櫃買 OpenAPI 已有 08-28 的 4 筆（3163／3441／4188／6103，期間 08-31~09-04）。
    全文也讓 interval／clause 能照舊解析出來，不像 FinMind 的上市項目只給短字串。
    """
    out = []
    for r in fj("https://www.tpex.org.tw/openapi/v1/tpex_disposal_information"):
        code = str(r.get("SecuritiesCompanyCode") or "").strip()
        if not code:
            continue
        detail = str(r.get("DisposalCondition") or "")
        reason = str(r.get("DispositionReasons") or "")
        st, en = _disp_period(str(r.get("DispositionPeriod") or ""))
        streak, clause, times = _disp_reason(reason + detail, detail)
        out.append({"code": code, "market": "櫃",
                    "name": re.sub(r"\(.*", "", str(r.get("CompanyName") or "")).strip(),
                    "announced": _roc_ymd(str(r.get("Date") or "")), "start": st, "end": en,
                    "interval": _disp_interval(detail), "detail": detail.strip(),
                    "streak": streak, "clause": clause, "times": times})
    return out

def _punish_rows_esb_openapi():
    """興櫃處置（櫃買 OpenAPI，開放資料）。主來源 FinMind 已含興櫃，這支只補 FinMind 慢一天的空檔。
    沒有處置時只回一列欄位全空的佔位資料，以代號為空濾掉。"""
    out = []
    for r in fj("https://www.tpex.org.tw/openapi/v1/tpex_esb_disposal_information"):
        code = str(r.get("證券代號") or "").strip()
        if not code:
            continue
        detail = str(r.get("處置內容") or "")
        reason = str(r.get("處置原因") or "")
        st, en = _disp_period(str(r.get("處置起訖時間") or ""))
        streak, clause, times = _disp_reason(reason + detail, detail)
        out.append({"code": code, "market": "興", "name": str(r.get("證券名稱") or "").strip(),
                    "announced": _roc_ymd(str(r.get("公布日期") or "")), "start": st, "end": en,
                    "interval": _disp_interval(detail), "detail": detail.strip(),
                    "streak": streak, "clause": clause, "times": times})
    return out

def _punish_rows_twse_openapi():
    """上市處置（證交所 OpenAPI，開放資料）。**只回已生效中**，補 FinMind 延遲用。

    「已公布尚未生效」這支看不到（2026-08-07 川湖案例即為此），所以它只能當補充，
    不能單獨當來源——真正的未生效來源是 FinMind。
    """
    out = []
    for r in fj("https://openapi.twse.com.tw/v1/announcement/punish"):
        code = str(r.get("Code") or "").strip()
        if not code:
            continue
        detail = str(r.get("Detail") or r.get("DispositionMeasures") or "")
        reason = str(r.get("ReasonsOfDisposition") or "")
        st, en = _disp_period(str(r.get("DispositionPeriod") or ""))
        streak, clause, times = _disp_reason(reason + detail, detail)
        out.append({"code": code, "market": "市", "name": str(r.get("Name") or "").strip(),
                    "announced": _roc_ymd(str(r.get("Date") or "")), "start": st, "end": en,
                    "interval": _disp_interval(detail), "detail": detail.strip(),
                    "streak": streak, "clause": clause, "times": times})
    return out

def _merge_punish(*sources):
    """依 (code, announced) 去重；同一筆保留**欄位較完整**的那份。

    FinMind 的上市項目只給「第一次處置」這種短字串，官方 OpenAPI 有公告全文；
    兩邊都有時要留全文那份，否則 interval／clause 會平白消失。
    """
    merged = {}
    for rows in sources:
        for r in rows:
            k = (r.get("code"), r.get("announced"))
            cur = merged.get(k)
            if cur is None or len(r.get("detail") or "") > len(cur.get("detail") or ""):
                merged[k] = {**(cur or {}), **{kk: vv for kk, vv in r.items() if vv not in (None, "")}}
    return list(merged.values())

def _punish_rows_finmind(start, end):
    """回 [{code,market,name,announced,start,end,interval,detail,streak,clause,times}]。"""
    fmt = lambda d: f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    rows = fetch_finmind(
        "TaiwanStockDispositionSecuritiesPeriod", fmt(start), fmt(end),
        label="處置名單", retries=2, retry_delay=5,
    )
    if rows is None:
        raise RuntimeError("FinMind 處置名單取得失敗")

    # market 由代號查；權證／可轉債不在 TaiwanStockInfo 裡，改查含權證的版本
    info = stock_info()
    info_w = None
    out = []
    for r in rows:
        code = str(r.get("stock_id", "")).strip()
        if not code:
            continue
        measure = str(r.get("measure") or "")
        condition = str(r.get("condition") or "")
        streak, clause, times = _disp_reason(condition + measure, measure)
        # 上市項目的 measure 只有「第一次處置」這種短字串，condition 也不寫「第X款」，
        # 所以 _disp_reason 解不出 streak。改由 condition 的處置標準補：
        #   連續三次／連續五次        → 連續3日／連續5日
        #   最近十個營業日已有六次     → 10日內6次
        # clause（第X款）在上市項目確實拿不到——那是觸發注意的款別，處置公告的短字串
        # 沒有帶。它只用於顯示，功能性欄位（times/期間）不受影響。
        if not streak:
            streak = _streak_from_condition(condition)

        # market 三層：一般股票 → 權證（另一份大表，只在需要時才載）→ 可轉債。
        # 可轉債代號是「四碼標的＋序號」（24553 的標的是 2455、30371 是 3037），
        # 不在任何 info 表裡，只能從代號推回標的再查。
        mk = (info.get(code) or {}).get("market")
        # 可轉債：代號是「四碼標的＋序號」（24553＝2455 的第 3 檔、629010＝6290 的第 10 檔）。
        # **一律歸「櫃」，不跟隨標的市場**——可轉債都在櫃買交易，即使標的是上市股票
        # （30371 欣興一的公告寫「依本中心櫃檯買賣…要點」，但標的 3037 欣興是上市）。
        # 0 開頭的六碼是權證不是可轉債，要走下面的 info_w 查表。
        if not mk and 5 <= len(code) <= 6 and code.isdigit() and not code.startswith("0"):
            mk = "櫃"
        if not mk:
            if info_w is None:
                info_w = stock_info(include_warrant=True)
            mk = (info_w.get(code) or {}).get("market") or ""

        out.append({
            "code": code,
            "market": mk,
            "name": str(r.get("stock_name") or "").strip(),
            "announced": str(r.get("date") or "").replace("-", "") or None,
            "start": str(r.get("period_start") or "").replace("-", "") or None,
            "end": str(r.get("period_end") or "").replace("-", "") or None,
            # 2026-08-10 新制起撮合多數約每 2 分鐘（少數 10／45 分）；舊制的 5 分／10 分只存在於歷史區間，
            # 而 forecast 那側本來就會把生效中的處置一律標成 2 分（見 rule_2026_08_10）。
            # 解不出就留 None：舊制的 5 分／10 分只存在於歷史區間，硬填 2 分會把
            # 歷史資料改寫成新制。生效中的處置那側本來就會覆蓋成 2 分（rule_2026_08_10）。
            "interval": _disp_interval(measure),
            "detail": measure.strip() or condition.strip(),
            "streak": streak, "clause": clause, "times": times,
        })
    return out

def refresh_punish(days_back=90, days_fwd=30):
    """抓處置名單並存快取。往前抓 days_back 天（回補歷史）、往後 days_fwd 天（含未生效）。

    **兩個市場都拿到才可以寫快取。** 只寫成功的那一半，等於把另一市場的處置股整批從
    名單上抹掉，而下游沒有任何一處看得出來——disposed_set()/announced_set() 會回報
    「沒被處置」、款2 豁免跟著算錯、發布出去的 punishments.json 也少一半，燈還是綠的。
    2026-08-20 19:05 那班就是上市抓取失敗、上櫃成功，快取被覆寫成只剩上櫃。
    寧可沿用既有快取——處置期間橫跨數週，晚一天更新的傷害遠小於少一整個市場。
    """
    today = datetime.datetime.strptime(taipei_now().strftime("%Y%m%d"), "%Y%m%d").date()
    start = (today - datetime.timedelta(days=days_back)).strftime("%Y%m%d")
    end = (today + datetime.timedelta(days=days_fwd)).strftime("%Y%m%d")
    fp = os.path.join(CACHE, "punish_rows.json")
    rows, bad = [], []
    def _all(a, b):
        # FinMind 提供歷史與上市未生效；兩支官方 OpenAPI 補當日（FinMind 延遲約一天）。
        # 官方那兩支失敗不擋——它們只是補充，主來源是 FinMind。
        rows = _punish_rows_finmind(a, b)
        for fn in (_punish_rows_tpex_openapi, _punish_rows_twse_openapi, _punish_rows_esb_openapi):
            try:
                rows = _merge_punish(rows, fn())
            except Exception as e:
                print(f"[punish] {fn.__name__} 補充失敗（不影響主來源）: {e}")
        return rows

    for name, fn in (("全市場", _all),):
        try:
            got = fn(start, end)
            # 回 0 筆也算失敗。±120 天視窗內兩市場常態都有數百筆（2026-08-20 實測
            # 上市 198／上櫃 310），空清單只可能是端點壞掉或格式改了——而 _punish_rows_tpex
            # 找不到表格時是**靜默**回 []，不擋下來就會被當成「今天真的沒有處置股」。
            if not got:
                raise RuntimeError("回 0 筆")
            # 主來源改成 FinMind 單一支後，「某一市場整批消失」不會再表現成抓取失敗，
            # 要直接檢查兩市場的股票都在（±120 天窗內兩邊常態都有上百筆）。
            mk = {r.get("market") for r in got if is_tw_stock(r.get("code", ""))}
            missing = [label for m, label in (("市", "上市"), ("櫃", "上櫃")) if m not in mk]
            if missing:
                raise RuntimeError(f"{'/'.join(missing)}處置股 0 筆（疑似來源缺一邊）")
            rows += got
        except Exception as e:
            bad.append(name)
            print(f"[punish] {name}抓取失敗: {e}")

    if not bad:
        json.dump(rows, open(fp, "w"), ensure_ascii=False)
        return len(rows)

    if not os.path.exists(fp):
        raise RuntimeError(f"處置名單 {'/'.join(bad)} 抓取失敗，且無既有快取可沿用——"
                           f"硬跑下去會產出「全市場都沒被處置」的錯誤預警，故中止。")
    kept = json.load(open(fp))
    print(f"[punish] ⚠️ {'/'.join(bad)}抓取失敗 → 沿用既有快取 {len(kept)} 筆，不覆寫"
          f"（只寫半個市場會讓另一市場的處置股整批消失）")
    return len(kept)

def _bdays_from(start, n):
    """從 start（含）起算第 n 個營業日。休市日曆見 finance_tools/core/trading_day.py（颱風停市無法預知）。"""
    d = datetime.datetime.strptime(start, "%Y%m%d").date()
    cnt = 0
    while True:
        ymd = d.strftime("%Y%m%d")
        if is_tw_trading_day(d):
            cnt += 1
            if cnt >= n:
                return ymd
        d += datetime.timedelta(days=1)

def _bdays_span(start, end):
    """start~end 之間的營業日數（含頭尾）。"""
    d = datetime.datetime.strptime(start, "%Y%m%d").date()
    e = datetime.datetime.strptime(end, "%Y%m%d").date()
    n = 0
    while d <= e:
        if is_tw_trading_day(d):
            n += 1
        d += datetime.timedelta(days=1)
    return n

def _shorten_period(r, as_of):
    """2026-08-10 新制：處置期間 10→5 營業日（當沖加重 12→7）。

    官方**不會改寫已發布的舊制公告**，但實際上 8/10 起提前解除：至 8/10 前已處置滿
    5(7) 日者當日直接解禁，未滿者續到滿。不就地修正 end，畫面會把已出關的股票多關好幾天。

    只在 as_of >= 施行日才套用——8/10 之前那些股票是**真的還在處置中**，
    拿新制去改寫過去會把歷史對帳與戰績紀錄一起改掉。
    只動「舊制開始、跨越施行日」的那批；官方若自行改短，min() 會採用官方值。
    """
    st, en = r.get("start"), r.get("end")
    if as_of < RULE_2026_08_10 or not (st and en) or st >= RULE_2026_08_10 or en < RULE_2026_08_10:
        return r
    # 撮合間隔跟著新制走：舊公告原文寫 5分/20分，8/10 起跨越施行日的這批實際約 2 分鐘。
    # 不覆寫的話，跨越施行日還在處置中的個股會一直顯示已作廢的舊間隔。
    out = {**r, "interval": "2分", "rule_2026_08_10": True}
    new_en = _bdays_from(st, 7 if _bdays_span(st, en) >= 12 else 5)   # ≥12 營業日＝當沖加重版
    return {**out, "end": new_en, "end_original": en, "period_shortened": True} if new_en < en else out

def _punish_rows(as_of=None, stocks_only=True):
    fp = os.path.join(CACHE, "punish_rows.json")
    if not os.path.exists(fp):
        return []
    d = as_of or taipei_now().strftime("%Y%m%d")
    try:
        return [_shorten_period(r, d) for r in json.load(open(fp))
                if not stocks_only or is_tw_stock(r.get("code", ""))]
    except (json.JSONDecodeError, OSError):
        return []

def disposed_set(as_of=None):
    """**處置生效中**的代號（start <= as_of <= end）。尚未生效的不算，那是 announced_set。"""
    d = as_of or taipei_now().strftime("%Y%m%d")
    return {r["code"] for r in _punish_rows(d)
            if r.get("start") and r["start"] <= d and (not r.get("end") or d <= r["end"])}

_ORD = {1: "第一次", 2: "第二次", 3: "第三次", 4: "第四次", 5: "第五次"}

def _ymd_iso(d):
    """本檔內部的 20260811 → 2026-08-11（punishments.json 一律西元）。"""
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if d and len(d) == 8 else ""

_PUNISH_MARKET = {"市": "TWSE", "櫃": "TPEx", "興": "ESB"}

def export_punishments(as_of=None):
    """產出 **舊版 `punishments.json`** 的內容（schema 一字不改）。

    這支檔是 `/live` 契約（ADR-010，已上架 App 直接讀），且同時撐著五個地方：
    個股頁處置警示卡、熱力圖黃框、公司資料庫「只顯示處置股」、手機推播、每日焦點排除。
    原本由 stock_map `scripts/finance/fetch_punishments.py` 打 TWSE openapi 產生，那支有三個病：
      1. **只有上市**——上櫃處置股在個股頁完全沒警示
      2. 沒套 2026-08-10 新制銜接 → 已解除的還標成處置中、撮合還寫 5分/20分
      3. 靠 company-topics/index.json 被 push 才觸發，沒有排程 → 官方晚上公告、隔天下午才推播
    改由本引擎產生後三個都解決，且與處置股預警 tab 共用同一個真相源。
    含權證（維持舊檔內容範圍；推播規則自己會濾成 4 碼股票）。
    """
    d = as_of or taipei_now().strftime("%Y%m%d")
    rows = []
    for r in sorted(_punish_rows(d, stocks_only=False),
                    key=lambda x: (x.get("code") or "", x.get("start") or "")):
        st, en = r.get("start"), r.get("end")
        # 只留「尚未結束」的：舊檔來源 openapi 本來就只回生效中，且這支是 /live 檔，
        # 每次開 App 都會抓 —— 全部歷史 525 筆會讓它從幾十 KB 漲成數百 KB。
        if not (st and en) or en < d:
            continue
        m = _TIMES_RE.search(r.get("times") or "")
        n = int(m.group(1)) if m else None
        measure = f"{_ORD.get(n, f'第{n}次')}處置" if n else "處置"
        if (r.get("times") or "").endswith("以上"):
            measure = f"{_ORD.get(n, '第二次')}以上處置"
        detail = r.get("detail") or ""
        if r.get("period_shortened"):
            # 官方不會改寫舊制公告原文，但實際已提前解除 → 明講，否則 details 會跟期間打架
            detail += (f"\n＊本檔原公告處置至 {_ymd_iso(r['end_original'])}；"
                       f"因 115/08/10 起施行之新制（處置期間縮短為 5 個營業日、"
                       f"當日沖銷加重者 7 個營業日，撮合改約每 2 分鐘一次），"
                       f"實際處置至 {_ymd_iso(en)} 止。")
        rows.append({
            "code": r["code"], "name": r.get("name") or "",
            "period": f"{_ymd_iso(st)}～{_ymd_iso(en)}",
            "startDate": _ymd_iso(st), "endDate": _ymd_iso(en),
            "measure": measure, "details": detail,
            # 興櫃要明確對到 ESB：原本只判「櫃」，其餘一律 TWSE，興櫃處置股被標成上市。
            # 查不到市場（空字串）維持舊行為歸 TWSE。stock_map 端 market 只存不判斷，新增值安全。
            "market": _PUNISH_MARKET.get(r.get("market"), "TWSE"),
        })
    return {"lastUpdated": _now(), "count": len(rows), "punishments": rows}

def disposed_recent(as_of=None, days=60, idx=None):
    """最近 `days` 個營業日內曾發布處置、**且最近一次處置原因只有款2** 的代號（款2 第四款除外用）。

    條文是「最近六十個營業日內曾發布處置，且最近一次處置原因僅有本款（30/60/90 日漲幅）」。
    處置公告本身不寫款別，所以用官方注意名單反推：取最近一次處置公告日往前、到上一次處置
    之後（最多 30 個交易日）這段被列注意的款別，只剩款2 才算。查不到注意紀錄的一律不算
    （多數處置是因款1，寧可不豁免）。`idx` 為 official_index()；不給就無從判斷，回空集合。

    與 disposed_set() 的差別：那個是「此刻仍在處置期間」，這個是「窗內曾經發布過」。
    必須吃 as_of：用 taipei_now().strftime("%Y%m%d") 會讓歷史預測隨今天的名單漂移。
    """
    d = as_of or taipei_now().strftime("%Y%m%d")
    if not idx:
        return set()
    axis = [x for x in list_cached_days() if x <= d]
    lo = axis[-days:][0] if axis else d
    by_code = {}
    for r in _punish_rows(d):
        a = r.get("announced") or r.get("start") or ""
        if a and a <= d:
            by_code.setdefault(r["code"], []).append(a)
    out = set()
    for c, anns in by_code.items():
        anns = sorted(set(anns))
        last = anns[-1]
        if last < lo:
            continue
        prev = anns[-2] if len(anns) >= 2 else ""
        win = [x for x in axis if prev < x <= last][-30:]
        causes = set()
        for x in win:
            causes |= set((idx.get(x, {}).get(c) or {}).get("clauses") or [])
        if causes & set(range(1, 9)) == {2}:
            out.add(c)
    return out

def announced_set(as_of=None):
    """**已公布、尚未生效**的代號（start > as_of）——這批已達處置門檻，只是還沒開始。"""
    d = as_of or taipei_now().strftime("%Y%m%d")
    return {r["code"] for r in _punish_rows(d) if r.get("start") and r["start"] > d}

# ── 處置公告細節（撮合/期間/原因/第幾次）——直接來自官方，非預測 ────────────
_CN = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9,
       '十': 10, '十一': 11, '十二': 12, '二十': 20}
def _cn2int(s):
    return _CN.get(s, int(s) if str(s).isdigit() else s)
def _disp_interval(t):
    m = re.search(r'每(?:約)?\s*([0-9]+|二十|十[一二三四五六七八九]?|[一二三四五六七八九十])\s*分鐘', t or '')
    return f"{_cn2int(m.group(1))}分" if m else None
def _disp_period(s):
    s = (s or '').replace('～', '~').replace('－', '~').replace('至', '~')
    parts = [p for p in s.split('~') if p.strip()]
    return (_roc_ymd(parts[0]), _roc_ymd(parts[1])) if len(parts) >= 2 else (None, None)
def _disp_reason(text, measures=''):
    days = re.search(r'連續([一二三四五六七八九十0-9]+)個?營業日', text or '')
    streak = f"連續{_cn2int(days.group(1))}日" if days else None
    cm = re.search(r'第([一二三四五六七1-9])款', text or '')
    clause = f"第{_cn2int(cm.group(1))}款" if cm else ('第1款' if (days and _cn2int(days.group(1)) == 3) else None)
    blob = (measures or '') + (text or '')
    tm = re.search(r'第([一二三四1-4])次', blob)
    if tm:
        times = f"第{_cn2int(tm.group(1))}次"
    elif '曾發布處置' in blob:
        # 櫃買公告不寫「第X次」，改用措辭區分：帶「最近30個營業日內曾發布處置」＝再犯，
        # 措施是**全面預收**（無單筆10/累計30 門檻）。無法得知確切次數，只能講「第2次以上」。
        times = '第2次以上'
    elif '交易單位' in blob:
        times = '第1次'                      # 有「單筆10/累計30」門檻預收 ＝ 首次
    else:
        times = None
    return streak, clause, times

def disposed_detail(as_of=None):
    """{code: {market,name,interval,start,end,streak,clause,times,announced,pending}}。
    pending=True 表示已公布但尚未生效（start > as_of）。同一檔多筆時取最新公布的那筆。"""
    d = as_of or taipei_now().strftime("%Y%m%d")
    out = {}
    for r in sorted(_punish_rows(d), key=lambda x: (x.get("announced") or "", x.get("start") or "")):
        out[r["code"]] = {**r, "pending": bool(r.get("start") and r["start"] > d)}
    return out

def _k1_predicted(pred):
    """從 prediction 取出「命中款1」的代號集合（多款引擎後 reconcile 只比款1）。"""
    out = set()
    for h in pred.get("hits", []):
        if any(r["clause"] == 1 for r in h.get("rules", [])) and is_tw_stock(h["code"]):
            out.add(h["code"])
    return out

def _predicted(pred, clause, market):
    return {h["code"] for h in pred["hits"]
            if h.get("market") == market and is_tw_stock(h["code"])
            and any(r["clause"] == clause for r in h["rules"])}

def reconcile(show_fn=True):
    """逐款對帳：GT = 官方注意名單原文的「第X款」標籤（notices/official_*.json）。
    名單「日期」欄 = 資料日本身（已用收盤價欄實證 763/763）→ 與 prediction 同日直接對帳。"""
    preds = {}
    for f in os.listdir(PRED):
        if f.startswith("pred_"):
            p = json.load(open(os.path.join(PRED, f)))
            preds[p["market_date"]] = p
    idx = official_index()
    if not idx:
        print("[reconcile] 尚無 notices/official_*.json，先跑 `backfill-notice`")
        return
    avail = official_markets()
    stat = {}          # (market, clause) -> [TP, FP, FN]
    days = {}          # market -> 有 GT 的交易日數
    fn_rows, covered, unavail = [], [], []
    for mdate in sorted(preds):
        if mdate not in idx:
            unavail.append(mdate)
            continue
        covered.append(mdate)
        off = idx[mdate]
        for market in ("TWSE", "TPEx"):
            if market not in avail.get(mdate, set()):
                continue                      # 該市場當日無官方名單 → 不可當 GT（否則全成 FP）
            days[market] = days.get(market, 0) + 1
            for clause in (1, 2, 3, 4, 6, 7):
                pset = _predicted(preds[mdate], clause, market)
                oset = {c for c, v in off.items()
                        if clause in v["clauses"] and v.get("market") == market}
                s = stat.setdefault((market, clause), [0, 0, 0])
                s[0] += len(pset & oset); s[1] += len(pset - oset); s[2] += len(oset - pset)
                if clause == 1:
                    fn_rows += [(mdate, market, c, off[c]["name"]) for c in sorted(oset - pset)]

    print(f"\n=== Reconcile（GT=官方注意名單款號，排除權證）===")
    print(f"覆蓋 {len(covered)} 個交易日" + (f"（{covered[0]}~{covered[-1]}）" if covered else ""))
    for market in ("TWSE", "TPEx"):
        rows = [(c, stat[(market, c)]) for c in (1, 2, 3, 4, 6, 7) if (market, c) in stat]
        if not days.get(market):
            print(f"\n[{market}] 無官方標籤可對（上櫃端點不可回溯，需 forward 累積）")
            continue
        print(f"\n[{market}]（{days[market]} 個交易日有官方名單）"
              f" {'款':>3} {'TP':>4} {'FP':>4} {'FN':>4} {'Precision':>10} {'Recall':>8}")
        for c, (tp, fp, fn) in rows:
            p = f"{tp/(tp+fp):.1%}" if tp + fp else "—"
            r = f"{tp/(tp+fn):.1%}" if tp + fn else "—"
            print(f"      {c:>3} {tp:>4} {fp:>4} {fn:>4} {p:>10} {r:>8}")
    if unavail:
        print(f"\nGT unavailable（官方尚未涵蓋，不計入）: {len(unavail)} 日")
    if show_fn and fn_rows:
        print(f"\nFN 款1（官方有、我沒抓到 ← 金礦）共 {len(fn_rows)}，列最近 15 筆：")
        for d, mk, c, n in fn_rows[-15:]:
            print(f"  {d} [{mk}] {c} {n}")

# ── 戰績：我們當天真的示警過嗎 ─────────────────────────────
# 只認 forecasts/ 裡「當日實際發布」的快照。拿現在的引擎回頭重算過去等於用改良後的規則
# 考已知答案，不可宣稱。故沒有快照的日子一律留白，不補、不猜。
ALERT_LEVELS = {"danger", "near"}

def alert_history():
    """{as_of: {"published_at": ISO, "stocks": {code: {...}}}}"""
    out = {}
    for f in sorted(os.listdir(FCAST)):
        if f.startswith("forecast_") and f.endswith(".json"):
            rec = json.load(open(os.path.join(FCAST, f)))
            out[rec["as_of"]] = {"published_at": rec.get("published_at") or rec.get("generated_at"),
                                 "stocks": rec.get("stocks", {})}
    return out

ALERT_LOOKBACK = 10        # 最多往前追 10 個快照日：太久以前的示警不該算在這次處置頭上

def _alerted(hist, code, start):
    """該檔被處置前，我們最早從哪一個資料日起就把它列進警示。

    **只讀快照、不改快照**——快照記錄的是「那天使用者實際看到什麼」，補寫等於造假。
    往前追時這幾種日子**跳過**而非中斷：
      - 該檔當天不在名單上：達標後計數歸零曾被判成 safe 而遭裁掉（2026-08-07 川湖等 6 檔），
        那是顯示 bug，不是「沒示警」——08/06 的已發布名單裡它明明是 danger。
      - status 為 pending/disposed：那是結果，不是漏警。
    真正中斷的條件是「當天有列，但只到 watch/safe」——代表當時確實沒把它當回事。"""
    since = None
    seen_any = False
    for d in sorted((d for d in hist if d < start), reverse=True)[:ALERT_LOOKBACK]:
        rec = hist[d]
        # 只認「在處置生效前就已經發布出去」的名單——資料日可能是事後回補的，發布時間才算數
        pub = (rec.get("published_at") or "")[:10].replace("-", "")
        if pub and pub >= start:
            continue
        e = rec["stocks"].get(code)
        if not e:
            continue                      # 當天沒列 ≠ 沒示警（見 docstring）；繼續往前找
        seen_any = True
        if e.get("status") == "pending":
            continue                      # 達標當天是「結果」，不是漏警 → 跳過繼續往前找
        if e.get("status") == "disposed":
            if (e.get("next_countdown") or 99) <= 2:
                since = d
            continue                      # 已處置的日子不算漏警
        if e.get("status") in ALERT_LEVELS:
            since = d
            continue
        break
    if not since or not seen_any:
        return {}
    return {"alerted_since": since,
            "alerted_published_at": hist[since].get("published_at"),
            "alerted_level": hist[since]["stocks"][code]["status"]}

def save_forecast_snapshot(out):
    """把當日發布的預警名單存檔（進 git，跟 notices/ 同理：事後無法重建）。

    **抓資料失敗的爛結果不可入檔**——快照是戰績的唯一依據，存進一天「什麼都沒警告」
    會被永久當成漏警。判準同 CI 護欄：處置名單抓失敗（disposed=0）或全站零預警即視為異常。
    """
    fp_exist = os.path.join(FCAST, f"forecast_{out['as_of']}.json")
    if os.path.exists(fp_exist) and out["as_of"] < taipei_now().strftime("%Y%m%d"):
        # **既有的過去快照永不覆寫**：它記錄的是「那天實際發布給使用者的名單」，
        # 今天重跑會帶入今天的處置名單與改良後的規則，等於竄改歷史、讓戰績失真。
        print(f"[forecast] {out['as_of']} 快照已存在且非當日 → 保留原紀錄，不覆寫")
        return
    counts = out.get("counts", {})
    if not counts.get("disposed") or sum(counts.get(k, 0) for k in ("danger", "near", "watch")) == 0:
        print(f"[forecast] ⚠️ 結果異常（disposed={counts.get('disposed')} "
              f"warn={sum(counts.get(k, 0) for k in ('danger', 'near', 'watch'))}）→ 不存戰績快照")
        return
    fp = os.path.join(FCAST, f"forecast_{out['as_of']}.json")
    json.dump({"as_of": out["as_of"], "source": "engine", "generated_at": out.get("generated_at"),
               "stocks": {s["code"]: {"name": s.get("name"), "status": s["status"],
                                      "countdown": s.get("countdown"),
                                      **({"next_countdown": s["next_countdown"]}
                                         if s.get("next_countdown") is not None else {})}
                          for s in out.get("stocks", [])}},
              open(fp, "w"), ensure_ascii=False, indent=2)

DISPOSALS = os.path.join(FCAST, "disposals.json")   # 歷史處置事件（官方 API 只回進行中的，出關就消失）

def save_disposals():
    """把當前官方處置名單併入歷史檔（append-only，key=代號+開始日）。
    官方 punish/tpex_disposal API **只回進行中的**，處置期滿即消失 → 不存就永遠追不回，
    戰績也會跟著蒸發。每日 forecast 順手累積。"""
    try:
        hist = json.load(open(DISPOSALS)) if os.path.exists(DISPOSALS) else {}
    except (json.JSONDecodeError, OSError):
        hist = {}
    added = 0
    for c, v in disposed_detail().items():
        if not v.get("start"):
            continue
        k = f"{c}_{v['start']}"
        if k not in hist:
            hist[k] = {"code": c, **v, "first_seen": taipei_now().strftime("%Y%m%d")}
            added += 1
    if added:
        json.dump(dict(sorted(hist.items())), open(DISPOSALS, "w"), ensure_ascii=False, indent=2)
    return added, len(hist)

def record():
    """戰績：被處置的個股中，我們事前示警過幾檔。
    只採 forecasts/ 的真實快照——沒有快照涵蓋的處置事件不計入分母（不是漏警，是當時還沒上線）。"""
    hist = alert_history()
    if not hist:
        print("[record] 尚無預警快照")
        return
    days = sorted(hist)
    try:
        disposals = json.load(open(DISPOSALS)) if os.path.exists(DISPOSALS) else {}
    except (json.JSONDecodeError, OSError):
        disposals = {}
    if not disposals:
        print("[record] 尚無處置事件歷史檔，先跑一次 forecast 累積")
        return

    # 涵蓋判定要用「發布時間」而非資料日：資料日 07/30 的名單若是 08/03 才發布，
    # 對 07/31 生效的處置根本來不及示警，算成漏警是自我抹黑。
    pubs = sorted(p for p in ((hist[d].get("published_at") or "") for d in days) if p)

    hit, miss, uncovered, esb = [], [], 0, 0
    for v in sorted(disposals.values(), key=lambda x: x.get("start") or ""):
        if v.get("market") == "興":
            esb += 1                            # 興櫃不在引擎範圍，算進分母只會被當成漏報
            continue
        start = v.get("start")
        if not start or not any(p[:10].replace("-", "") < start for p in pubs):
            uncovered += 1                      # 處置生效前我們還沒發布過任何名單 → 不計分母
            continue
        a = _alerted(hist, v["code"], start)
        (hit if a.get("alerted_published_at") else miss).append((v, a))

    total = len(hit) + len(miss)
    print(f"\n=== 戰績（只計快照涵蓋期間；另有 {uncovered} 筆處置發生於上線前、{esb} 筆興櫃，不計）===")
    if not total:
        print("尚無可計分的處置事件——需要至少一天快照早於某次處置開始日。")
        return
    pct = f"（{len(hit)/total:.0%}）" if total >= 10 else "（樣本太小，先不談比率）"
    print(f"被處置 {total} 檔，事前示警 {len(hit)} 檔 {pct}")
    for v, a in hit:
        print(f"  ✅ {v['code']} {v.get('name')}：我方 {a['alerted_published_at'][:16]} 列為 "
              f"{a['alerted_level']} → 官方 {v['start']} 起處置")
    for v, _ in miss:
        print(f"  ❌ {v['code']} {v.get('name')}：官方 {v['start']} 起處置，我方事前未列入")

def audit():
    """狼來了守門員：把 forecast 的 danger/near 逐檔拿去比「我方 vs 官方近30日被點名次數」。
    單日 Precision 高不代表累積次數對——錯誤若叢聚在同一檔，就會累積成假 danger。
    上櫃無完整官方名單（端點不可回溯）→ 標「無官方資料」，勿誤判為亂喊。"""
    fp = os.path.join(HERE, "disposition-forecast.json")
    if not os.path.exists(fp):
        print("[audit] 尚無 disposition-forecast.json，先跑 `forecast`")
        return
    fc = json.load(open(fp))
    idx = official_index()
    avail = official_markets()
    axis = [d for d in sorted(idx) if d <= fc["as_of"]][-30:]
    tw_days = [d for d in axis if "TWSE" in avail.get(d, set())]
    otc_days = [d for d in axis if "TPEx" in avail.get(d, set())]
    print(f"[audit] as_of={fc['as_of']}；官方名單覆蓋 上市 {len(tw_days)} 日 / 上櫃 {len(otc_days)} 日")
    print(f"{'代號':>6} {'名稱':>10} {'狀態':>7} {'我方30日':>9} {'官方30日':>9}  判定")
    for s in fc["stocks"]:
        if s["status"] not in ("danger", "near"):
            continue
        mkt = "TWSE" if any(s["code"] in idx[d] and idx[d][s["code"]]["market"] == "TWSE"
                            for d in axis) else None
        days = tw_days if mkt == "TWSE" else otc_days
        n_off = sum(1 for d in days if s["code"] in idx[d])
        if len(days) < 10:
            verdict = "無官方資料（上櫃）"
        elif n_off == 0:
            verdict = "⚠️ 官方從未點名 ← 疑似亂喊"
        elif s["count_30d"] > n_off * 2:
            verdict = f"⚠️ 高估 {s['count_30d'] / max(n_off, 1):.1f}x"
        else:
            verdict = "✅ 對得上"
        print(f"{s['code']:>6} {s['name']:>10} {s['status']:>7} "
              f"{s['count_30d']:>9} {n_off:>9}  {verdict}")
    # 上櫃官方「再1次就處置」名單 vs 我方（forecast 已把它當底線，這裡看底線之前我們算得準不準）
    note = tpex_note_today(fc["as_of"])
    if note:
        by = {s["code"]: s for s in fc["stocks"]}
        print(f"\n[audit] 上櫃官方「再1次就處置」{len(note)} 檔：")
        for c, v in note.items():
            st = by.get(c, {})
            print(f"  {c} {v.get('name')}：{v.get('criteria_raw')} → 我方 {st.get('status')}"
                  + ("（由官方底線提升）" if st.get("official_one_left") and st.get("status") == "danger" else ""))


# ── Phase 1：處置狀態機（rules[] → countdown/status/recent_hits）─────────
# 從注意到處置的四條累積路徑（見文件 §2）；「還差幾次」= 距最近那條門檻的天數。
DISP_PATHS = [
    ("連續3日款1", 3, "k1", "consec"),      # 連續 3 個營業日達款1
    ("連續5日",   5, "any", "consec"),      # 連續 5 個營業日達款1~7
    ("10日內6日", 6, "any", "win10"),       # 10 營業日內 6 日
    ("30日內12日", 12, "any", "win30"),     # 30 營業日內 12 日
]
REASON = {1: "近期漲跌劇烈", 2: "中長期漲幅過大", 3: "成交爆量",
          4: "週轉率過高", 6: "本益比/淨值比偏高", 7: "融資融券過熱"}
# 計入「還差幾次」的款別 —— 對齊官方（官方即以款1~7 累積）。
# 款2 的納入歷經三道修正（2026-08-03，缺任一道都會產生假 danger，勿單獨回退）：
#   1) 官方豁免「近30日曾公告款1 且 6日<25%」→ 過濾已冷卻的舊帳
#   2) `_price_break` 濾非交易因素跳空 → 修掉減資造成的假漲幅（虹光 2380）
#   3) `self_k1_history` proxy → 上櫃官方名單不可回溯，否則豁免形同失效（長尾 16 次 → 5 次）
# 驗證：`audit` 逐檔比對「我方 vs 官方近30日次數」（countdown 真正依賴的量，非單日 Precision）。
# 三道到齊後，納入款2 對 danger/near 完全無影響（2/0 不變）、僅 watch +3 → 安全且覆蓋更完整。
# 款6 仍排除：自算只算得出「同產業 PB×4」一支，回測召回率上市約 28%、上櫃約 13%，計入只會讓累積忽高忽低。
ACCUM_CLAUSES = {1, 2, 3, 4, 7}
# 官方名單來源的日子用這組：官方即以款1~7 累積，含我們算不出的款5（分點）與只算到 41% 的款6。
ACCUM_OFFICIAL = {1, 2, 3, 4, 5, 6, 7, 8}

def _pred_dates():
    return sorted(f[5:13] for f in os.listdir(PRED) if f.startswith("pred_") and f.endswith(".json"))

_TIMES_RE = re.compile(r"第\s*(\d+)\s*次")

# 前端資料契約只要這幾個欄位（src/features/disposition/types.ts DispositionDisposal）。
# **必須投影**：punish row 帶著公告全文 detail（每筆約 500 字），整包塞進 forecast
# 會讓這支 /live 檔從 70KB 漲到 145KB —— 那串全文只有 punishments.json 需要。
_DISPOSAL_KEYS = ("market", "name", "interval", "start", "end", "streak", "clause", "times", "pending")

def _pub_disposal(r):
    return {k: r[k] for k in _DISPOSAL_KEYS if k in r} if r else None

def _pub_trigger(t):
    """對外只給前端要用的欄位（base5/threshold 是內部診斷用，不必進資料契約）。"""
    return {k: t[k] for k in ("kind", "price", "pct", "margin") if k in t} if t else None

def _next_disposition(disp, countdown, cnt10):
    """處置中的股票：距「下一次處置」還差幾次、會是第幾次。
    2026-08-10 新制：撮合間隔與處置期間不再隨次數改變（多數約 2 分鐘 / 5 個營業日），
    30 日內第二次起加重的是**全面預收款券**。
    近 10 日無活動就不輸出（休眠股不該被算術距離誤判成快被加重）。"""
    if cnt10 == 0 or countdown >= 99:
        return {}
    m = _TIMES_RE.search(disp.get("times") or "")
    nxt = (int(m.group(1)) + 1) if m else 2
    # 不推測下次的撮合間隔：實測官方 2026-08 已改為「約每二分鐘」，寫死 5分/20分 會給錯數字。
    # 間隔只在官方公告原文裡才有，未公告前不知道 → 前端只講「措施加重」。
    return {"next_countdown": countdown, "next_times": f"第{nxt}次"}

def _last_trigger(axis, acc_days, k1_days):
    """逐日推進四條路徑，回「最後一次達門檻」的日期——達門檻＝當時就被處置，累積**重新起算**。
    少了這道，早已處置完畢的股票會被舊帳一路累加成假 danger
    （實例：統懋 2434 官方 30 日內 13 次已跨 12 次門檻＝7 月中就處置過，現只剩 1 次卻被算成剩0）。"""
    active, act_k1, last = [], [], None
    pos = {d: i for i, d in enumerate(axis)}
    for d in axis:
        if d in acc_days:
            active.append(d)
            if d in k1_days:
                act_k1.append(d)
        i = pos[d]
        w10 = set(axis[max(0, i - 9):i + 1])
        w30 = set(axis[max(0, i - 29):i + 1])
        if (_streak(axis[:i + 1], set(act_k1)) >= 3 or _streak(axis[:i + 1], set(active)) >= 5
                or len([x for x in active if x in w10]) >= 6
                or len([x for x in active if x in w30]) >= 12):
            last, active, act_k1 = d, [], []
    return last

def _streak(axis, hitset):
    """axis 由舊到新；回結尾連續在 hitset 的天數。"""
    s = 0
    for d in reversed(axis):
        if d in hitset:
            s += 1
        else:
            break
    return s

def forecast(as_of=None, window=30, disposal_date=None):
    """讀近 window 個交易日 prediction → 每檔累積狀態 → disposition-forecast.json。

    `disposal_date`（預設今天）與 `as_of`（價格資料日）**刻意分開**：
    累積次數、觸發價要用盤後價格算，但「現在誰在處置中」是**今天**的官方事實，不該等收盤。
    兩者同一天時沒差別；差別出現在盤中／假日／規則換日——2026-08-10 新制上路當天，
    若沿用 as_of=08/07，畫面整個白天都還在顯示已經出關的 16 檔（禾伸堂等）。
    回補歷史請顯式傳入當時的日期，否則會拿今天的處置名單去改寫過去。
    """
    dates = [d for d in _pred_dates() if (as_of is None or d <= as_of)][-window:]
    if not dates:
        print("[forecast] 無 prediction，先跑 predict")
        return
    as_of = dates[-1]
    axis = dates                                        # 交易日軸（升冪）
    hitmap, meta, triggers = {}, {}, {}                  # code -> {date:{clauses}} / info / 明日觸發價
    for d in axis:
        p = json.load(open(os.path.join(PRED, f"pred_{d}.json")))
        if d == as_of:
            triggers = p.get("triggers", {}) or {}       # 只有最新一天的觸發價有意義
        for h in p.get("hits", []):
            c = h["code"]
            hitmap.setdefault(c, {})[d] = {r["clause"] for r in h.get("rules", [])}
            meta[c] = {"name": h.get("name"), "market": h.get("market"), "close": h.get("close")}
            if d == as_of:
                meta[c]["rules_today"] = h.get("rules", [])
    # ── 歷史「被點名次數」以**官方名單**為準（我們的預測只在官方覆蓋不到時遞補）──
    # countdown 數的是「官方公告注意的次數」，官方名單就是這個量的唯一真相；自家預測會漏
    # （實例：聯鈞 3450 官方近30日 11 次、我們只算到 1 次 → 誤判 safe）。
    # 上市每日皆有官方名單；上櫃端點不可回溯 → 沒官方的日子仍用自家預測。
    idx, avail = official_index(), official_markets()
    src_official = set()                                # (code, date) 來源為官方 → 用官方累積款別
    for d in axis:
        mkts = avail.get(d, set())
        if not mkts:
            continue
        for c, dm in hitmap.items():                    # 該市場當日改由官方認定，先清掉自家預測
            if d in dm and meta.get(c, {}).get("market") in mkts:
                del dm[d]
        for c, v in idx.get(d, {}).items():
            if v.get("market") not in mkts:
                continue
            hitmap.setdefault(c, {})[d] = set(v["clauses"])
            src_official.add((c, d))
            m = meta.setdefault(c, {})
            m.setdefault("name", v.get("name"))
            m.setdefault("market", v.get("market"))
            if m.get("close") is None:
                m["close"] = v.get("close")
    hitmap = {c: dm for c, dm in hitmap.items() if dm}

    # meta["close"] 原本取自「最後一次命中那天」的收盤，可能是好幾天前的舊價；
    # triggers 一定是 as_of 當天算的 → 用它校正，否則觸發價與顯示價對不起來。
    for c, t in triggers.items():
        if c in meta and t.get("close"):
            meta[c]["close"] = t["close"]

    dd = disposal_date or taipei_now().strftime("%Y%m%d")                      # 處置狀態看今天，不看價格資料日
    disposed = disposed_set(dd)
    announced = announced_set(dd)                       # 已公布、尚未生效 → 已達標
    detail = disposed_detail(dd)                        # 官方處置公告細節
    hist = alert_history()                              # 我們過去每天真的發布過的預警名單
    last10, last30 = axis[-10:], axis[-30:]
    stocks = []
    for c, dm in hitmap.items():
        # 計入 countdown 的「命中日」= 當天有 acute 款別（款1/3/4/7）
        # 官方來源的日子：官方本就以款1~7 累積（含我們算不出的款5/6）；自家預測的日子只採 ACCUM_CLAUSES
        acc = {}
        for d in dm:
            keep = dm[d] & (ACCUM_OFFICIAL if (c, d) in src_official else ACCUM_CLAUSES)
            if keep:
                acc[d] = keep
        any_days = set(acc)
        k1_days = {d for d in axis if 1 in dm.get(d, set())}
        # 期間若曾達門檻（＝已被處置一次）→ 累積重新起算，只算該日之後的命中
        trig = _last_trigger(axis, any_days, k1_days)
        if trig:
            acc = {d: v for d, v in acc.items() if d > trig}
            any_days = {d for d in any_days if d > trig}
            k1_days = {d for d in k1_days if d > trig}
        # 處置中的股票**繼續累積**：處置期間再達門檻 → 升級為下一次處置（2026-08-10 新制下加重的是全面預收款券）。
        # 起算點＝處置開始日，否則處置前的舊帳會被算進來。
        # disp＝「處置生效中」才有，供第二次處置的累積起算用；
        # disp_any 另含「已公布未生效」，戰績（_alerted）要用它，否則剛達標那批查不到示警紀錄。
        disp = detail.get(c) if c in disposed else None
        disp_any = detail.get(c) if (c in disposed or c in announced) else None
        if disp and disp.get("start"):
            st = disp["start"]
            acc = {d: v for d, v in acc.items() if d >= st}
            any_days = {d for d in any_days if d >= st}
            k1_days = {d for d in k1_days if d >= st}
        cons_any, cons_k1 = _streak(axis, any_days), _streak(axis, k1_days)
        cnt10 = sum(1 for d in last10 if d in acc)
        cnt30 = sum(1 for d in last30 if d in acc)
        # 款2/6 = context flag（不進 countdown）：近10日是否出現
        flags = {"k2_longterm": any(2 in dm.get(d, set()) for d in last10),
                 "k6_valuation": any(6 in dm.get(d, set()) for d in last10)}
        prog = {"consec_any": cons_any, "consec_k1": cons_k1, "win10": cnt10, "win30": cnt30}
        best, best_rem = None, 99
        for name, thr, kind, mode in DISP_PATHS:
            cur = cons_k1 if kind == "k1" else (cons_any if mode == "consec" else prog["win10"] if mode == "win10" else prog["win30"])
            # 連續型路徑：沒在連續中（cur==0）就不算「進行中」，避免單一跳空命中被算成「剩3」。
            if mode == "consec" and cur == 0:
                continue
            rem = max(0, thr - cur)
            if rem < best_rem:
                best_rem, best = rem, name
        countdown = best_rem if best is not None else 99
        if c in disposed:
            status = "disposed"
        elif c in announced or trig == as_of:
            # 已達處置門檻、等生效：官方已公布（announced）或我們今天算到達標（trig==as_of）。
            # 少了這一級，達標當天計數歸零後會被判成 safe → 使用者昨天看到「明天進處置」，
            # 今天卻整檔從畫面消失（2026-08-07 川湖等 5 檔即如此）。
            status = "pending"
        elif cnt10 == 0:
            status = "safe"                       # 近10日無 acute 活動 → 休眠，不論算術距離
        elif countdown <= 1:
            status = "danger"
        elif countdown == 2:
            status = "near"
        elif countdown <= 4:
            status = "watch"
        else:
            status = "safe"
        # 白話原因（取最近 acute 命中日的款別；無則用 flag）
        last_hit = max(any_days) if any_days else None
        cls = acc.get(as_of) or (acc.get(last_hit) if last_hit else set())
        reason = " + ".join(dict.fromkeys(REASON[x] for x in sorted(cls) if x in REASON))
        if not reason:
            reason = "中長期漲幅偏高（觀察）" if flags["k2_longterm"] else "—"
        recent = [{"date": d, "hit": d in acc, "k1": 1 in dm.get(d, set())} for d in last10]
        stocks.append({
            "code": c, "name": meta[c]["name"], "market": meta[c]["market"], "close": meta[c]["close"],
            "status": status, "countdown": countdown, "path": best,
            "consecutive": cons_any, "consecutive_k1": cons_k1,
            "count_10d": cnt10, "count_30d": cnt30, "flags": flags,
            "plain_reason": reason, "recent_hits": recent,
            "rules_today": meta[c].get("rules_today", []),
            "disposal": _pub_disposal(detail.get(c)) if status in ("disposed", "pending") else None,
            **(_next_disposition(disp, countdown, cnt10) if disp else {}),
            **(_alerted(hist, c, disp_any["start"]) if disp_any and disp_any.get("start") else {}),
            "trigger": _pub_trigger(triggers.get(c)),
        })
    # 官方處置中、但近期沒被我們預測到的股票也要列出（處置中＝官方事實，非預測）
    seen = {s["code"] for s in stocks}
    for c in disposed | announced:
        if c in seen:
            continue
        d = detail.get(c, {})
        stocks.append({
            # 興櫃要標 ESB：原本只分「市」與其他，興櫃處置股會被標成上櫃
            "code": c, "name": d.get("name"), "market": _PUNISH_MARKET.get(d.get("market"), "TPEx"),
            "close": None, "status": "pending" if c in announced else "disposed",
            "countdown": 0, "path": None,
            "consecutive": 0, "consecutive_k1": 0, "count_10d": 0, "count_30d": 0,
            "flags": {}, "recent_hits": [], "rules_today": [],
            "plain_reason": "已公布處置，尚未生效" if c in announced else "官方處置中",
            "disposal": _pub_disposal(d),
            **(_alerted(hist, c, d["start"]) if d.get("start") else {}),
        })
    # ── 官方底線：上櫃「再被注意 1 次就處置」名單（tpex_trading_warning_note，當天就有）──
    # 官方已明說只差 1 次，我們若算成留意以下就是漏算（多半是那天沒抓到上櫃注意名單）。
    # 不往下修：官方沒列不代表我們錯（名單只列「差 1 次」的），也不碰已達標／處置中的。
    note = tpex_note_today(as_of)
    by_code = {s["code"]: s for s in stocks}
    raised = []
    for c, v in note.items():
        s0 = by_code.get(c)
        if s0 is None:
            s0 = {"code": c, "name": v.get("name"), "market": "TPEx", "close": (triggers.get(c) or {}).get("close"),
                  "status": "safe", "countdown": 99, "path": None, "consecutive": 0, "consecutive_k1": 0,
                  "count_10d": 0, "count_30d": 0, "flags": {}, "recent_hits": [], "rules_today": [],
                  "plain_reason": "官方公布再被注意 1 次就處置", "disposal": None,
                  "trigger": _pub_trigger(triggers.get(c))}
            stocks.append(s0)
            by_code[c] = s0
        s0["official_one_left"] = True                 # 新增欄位：官方確認只差 1 次
        if s0["status"] == "disposed":
            if s0.get("next_countdown") is not None and s0["next_countdown"] > 1:
                s0["next_countdown"] = 1
                raised.append(c)
        elif s0["status"] not in ("pending", "danger"):
            s0.update(status="danger", countdown=1, path=_note_path(v.get("criteria_raw", "")) or s0.get("path"))
            raised.append(c)
    if raised:
        print(f"[forecast] ⚠️ 上櫃官方「再1次就處置」有 {len(raised)} 檔我們原本沒算到 → 已提升為 danger：{raised}")

    rank = {"disposed": 0, "pending": 1, "danger": 2, "near": 3, "watch": 4, "safe": 5}
    stocks.sort(key=lambda s: (rank[s["status"]], s["countdown"], -s["count_30d"]))
    out = {"as_of": as_of, "disposal_as_of": dd, "generated_at": _now(), "window": len(axis),
           "counts": {k: sum(1 for s in stocks if s["status"] == k) for k in rank},
           "stocks": stocks}
    fp = os.path.join(HERE, "disposition-forecast.json")
    json.dump(out, open(fp, "w"), ensure_ascii=False, indent=2)
    save_forecast_snapshot(out)          # 戰績快照，事後無法重建 → 每天存，進 git
    n_new, n_all = save_disposals()      # 處置事件歷史（官方 API 只回進行中的）
    if n_new:
        print(f"[forecast] 新增 {n_new} 筆處置事件（累計 {n_all}）")
    print(f"[forecast] as_of={as_of} 軸長={len(axis)}日 → {fp}")
    print("  " + " ".join(f"{k}={out['counts'][k]}" for k in rank))
    top = [s for s in stocks if s["status"] in ("danger", "near")][:12]
    for s in top:
        print(f"  {s['status']:8s} 剩{s['countdown']}次 {s['code']} {s['name']}"
              f"（連{s['consecutive']}日/近10日{s['count_10d']}次/{s['path']}）：{s['plain_reason']}")

def _now(): return datetime.datetime.now(datetime.timezone.utc).isoformat()

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "daily"
    if cmd == "predict":
        predict(sys.argv[2] if len(sys.argv) > 2 else taipei_now().strftime("%Y%m%d"))
    elif cmd == "notice":
        notice()
    elif cmd == "backfill-notice":
        backfill_notice(sys.argv[2] if len(sys.argv) > 2 else None,
                        sys.argv[3] if len(sys.argv) > 3 else None)
    elif cmd == "reconcile":
        reconcile()
    elif cmd == "audit":
        audit()
    elif cmd == "record":
        record()
    elif cmd == "forecast":
        forecast(sys.argv[2] if len(sys.argv) > 2 else None)
    elif cmd == "backtest":
        backtest(int(sys.argv[2]) if len(sys.argv) > 2 else 30)
    elif cmd == "explain":
        explain(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    elif cmd == "daily":
        # 先抓官方名單再 predict：當日公告會餵給款2 豁免
        backfill_notice(); notice(); predict(taipei_now().strftime("%Y%m%d"))
    else:
        print(__doc__)
