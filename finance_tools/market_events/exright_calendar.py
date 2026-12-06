"""除權息行事曆：證交所與櫃買的「除權除息預告表」→ events/exright-calendar.json（stock_map `/live/exright-calendar.json`）。

2026-12 從 stock_map 的 Node 版（scripts/market/fetch_exright_calendar.mjs）改寫；輸出逐字相同。

兩個來源都是**政府開放資料**（授權條款第 1 版，可商用、需標示來源），不在 2026-08-26
證交所來函的範圍內：
  上市  openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL   約涵蓋未來 7 週
  上櫃  www.tpex.org.tw/openapi/v1/tpex_exright_prepost    約涵蓋未來 8 週
注意上櫃要用 `prepost`（預告表）；`tpex_exright_daily` 只有當天的計算結果。

**預告表會把過去的日期刪掉**（幾天後就查不到），所以不能每次整份重抓覆寫：
  - 今天（含）以後：以這次抓到的預告為準，整段取代——改期或取消的才會消失。
  - 今天以前：保留舊檔的紀錄，這次預告裡還看得到的就更新（金額可能補上了）。
  - 保留 75 天，與法說會行事曆的回看長度一致（同一頁同一條日期軸）。

ETF 通常先公告除息日、評價日後才補每單位金額，所以 `cash` 為 null 是常態，每天重抓就會陸續補上。
"""
import json
import re
from datetime import date, datetime, timedelta, timezone

from finance_tools.core.roc_date import roc_to_iso
from finance_tools.core.timezone import taipei_today
from finance_tools.core.tw_codes import is_tw_etf
from finance_tools.market_events.common import OUT_DIR, fetch, load, write

OUT = OUT_DIR / 'exright-calendar.json'
TSE_URL = 'https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL'
OTC_URL = 'https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost'
BACK_DAYS = 75

_NUM_PREFIX = re.compile(r'\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?')


def num(v):
    """正數金額或比例；空白、0、非數字回 None。數字前綴即可（同 JS parseFloat），整數不帶 .0。"""
    m = _NUM_PREFIX.match(str(v if v is not None else '').replace(',', ''))
    if not m:
        return None
    n = float(m.group())
    if not (n > 0 and n != float('inf')):
        return None
    return int(n) if n.is_integer() else n


def kind_of(s):
    """「除息」「息」「除權息」→ 息／權／權息。對不上的原樣保留，前端顯示原文。"""
    return re.sub(r'^除', '', str(s if s is not None else '').strip()) or '息'


def to_event(code, name, day, kind, cash, stock, board):
    """欄位刻意少：這份會 bundle 進 /conference 又複製到 /live。
    配股的比例**不存數字**——上櫃與上市的配股欄位單位不同（3114 曾因此算錯一倍），畫面只需要知道「有配股」。"""
    e = dict(code=code, name=name, date=day, kind=kind, cash=cash, board=board)
    if stock:
        e['stock'] = True
    # 畫面用它把 ETF 收合，不用再查一次 ETF 名冊
    if is_tw_etf(code):
        e['etf'] = True
    return e


def _rows(url):
    data = fetch(url)
    # 形狀不對一律當失敗：回一個錯誤頁或空物件時，不能被當成「今天沒人除權息」
    if not isinstance(data, list):
        raise ValueError(f'{url} 回應不是陣列（{type(data).__name__}）')
    return data


def parse(tse, otc):
    out = []
    for r in tse:
        code, day = str(r.get('Code') or '').strip(), roc_to_iso(r.get('Date'))
        if code and day:
            out.append(to_event(code, str(r.get('Name') or '').strip(), day, kind_of(r.get('Exdividend')),
                                num(r.get('CashDividend')), num(r.get('StockDividendRatio')) is not None, 'tse'))
    for r in otc:
        code, day = str(r.get('SecuritiesCompanyCode') or '').strip(), roc_to_iso(r.get('ExRrightsExDividendDate'))
        if code and day:
            out.append(to_event(code, str(r.get('CompanyName') or '').strip(), day, kind_of(r.get('ExRrightsExDividend')),
                                num(r.get('CashDividend')), num(r.get('StockDividendRatio')) is not None, 'otc'))
    # 兩板同時回零筆只可能是上游出事：一年裡沒有哪一段 7 週是全台股無人除權息的
    if not out:
        raise ValueError('上市與上櫃預告表都是 0 筆——判定上游異常，不寫檔')
    return out


def merge_with_history(prev, fresh, today, start):
    key = lambda e: f"{e['code']}|{e['date']}"  # noqa: E731
    fresh_by_key = {key(e): e for e in fresh}
    merged = {}
    # 過去：舊檔為底，這次預告裡還看得到的以新值覆蓋（金額可能補上了）
    for e in prev:
        if start <= e['date'] < today:
            merged[key(e)] = fresh_by_key.get(key(e), e)
    # 今天以後：只認這次的預告；過去但舊檔沒有的（第一次跑、或漏了一班）也補進來
    for e in fresh:
        if e['date'] >= today or (e['date'] >= start and key(e) not in merged):
            merged[key(e)] = e
    return sorted(merged.values(), key=lambda e: (e['date'], e['code']))


def assert_not_regressed(prev, nxt, today):
    """落檔前跟現有檔比「今天以後」的筆數，掉超過六成就中止。
    自然變動是每天少掉當天那幾筆、補進新公告的幾筆；9/16 這種單日 54 筆的高峰過完，
    未來筆數也只少三成多。掉六成代表上游只回了半套（例如某一板回空陣列）。"""
    before = sum(e['date'] >= today for e in prev)
    after = sum(e['date'] >= today for e in nxt)
    if before >= 30 and after < before * 0.4:
        raise ValueError(f'今天以後的除權息從 {before} 筆掉到 {after} 筆（少於四成），判定上游異常，不寫檔。'
                         '確認確實該這樣掉，就加 --force 重跑。')


def serialize(generated_at, start, end, events):
    """一筆一行：與法說會行事曆同理，排程與本機同時改時 git 才能逐筆合併。"""
    dump = lambda v: json.dumps(v, ensure_ascii=False, separators=(',', ':'))  # noqa: E731
    return (f'{{"generatedAt":{dump(generated_at)},"from":{dump(start)},"to":{dump(end)},"events":[\n'
            + ',\n'.join(dump(e) for e in events) + '\n]}\n')


def run(dry_run: bool = False, force: bool = False) -> int:
    today = taipei_today().isoformat()
    start = (date.fromisoformat(today) - timedelta(days=BACK_DAYS)).isoformat()
    try:
        tse, otc = _rows(TSE_URL), _rows(OTC_URL)
        fresh = parse(tse, otc)
        prev = load(OUT, {}).get('events') or []
        events = merge_with_history(prev, fresh, today, start)
        if not force:
            assert_not_regressed(prev, events, today)
    except Exception as e:
        print(f'❌ 除權息失敗：{e}；保留舊檔')
        return 1
    upcoming = [e for e in events if e['date'] >= today]
    print(f'預告表：上市 {len(tse)} 筆、上櫃 {len(otc)} 筆（今天 {today}）')
    print(f"合併後 {len(events)} 筆（{start} ~ {events[-1]['date'] if events else today}）；今天以後 {len(upcoming)} 筆，"
          f"其中 ETF {sum(1 for e in upcoming if e.get('etf'))}、"
          f"金額待公告 {sum(1 for e in upcoming if e['cash'] is None and e['kind'] != '權')}")
    if not dry_run:
        generated = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        write(OUT, None, serialize(generated, start, events[-1]['date'] if events else today, events))
    return 0
