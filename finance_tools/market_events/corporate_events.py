"""暫停／恢復交易與股東會（上市＋上櫃開放資料；股東臨時會另讀觀測站 RSS）。

兩份輸出，各自獨立：一份的來源失敗只保留那份舊檔，另一份照寫。

1. events/trading-halts.json（暫停／恢復交易）
   - 上市 `exchangeReport/TWTAWU`：一列一次暫停，暫停與恢復日時都在同一列。
   - 上櫃 `tpex_spendi_history`：今年全部紀錄，暫停與恢復**分成兩列**（暫停列只有暫停欄、
     恢復列只有恢復欄），依 Serial 排序後同一代號的下一筆恢復列就是它的恢復。
     `tpex_spendi_today` 沒用：今天沒資料時回一筆空列，有資料時的欄位格式無從確認，
     history 已含當年全部紀錄。
   - 兩邊都含權證（6 碼 7 開頭等），只留股票與 ETF 代號。
   - 端點只涵蓋近期（上櫃只有當年），所以累積保存，恢復日已過 180 天的才移除。

2. events/shareholder-meetings.json（股東會）
   - `t187ap41_L`／`t187ap41_O`：開會日期、常會／臨時會、是否改選董監。
   - 上市另用 `t187ap38_L` 補停止過戶期間；**上櫃沒有對應端點**，不推算。
   - **股東臨時會以觀測站「股東會資訊」RSS 為主**（mopsov.twse.com.tw/nas/rss/mopsrss201002.xml，
     2026-11-04 使用者決定採用）：每則連到召開公告全文，有召開事由（私募、減資、合併…）、
     停止過戶（上櫃也有）、是否選舉、異議股東收買請求權，且含興櫃。開放資料只當備援：
     RSS 只列最近約 10 天、十幾則，漏跑那幾則就找不回來；開放資料是完整清單。
     兩邊同一場（代號＋開會日）以 RSS 的內容為準。
   - 只讀臨時會的全文。常會開放資料已經完整、議程是例行事項，而旺季一天上百則，
     逐頁抓對觀測站負擔太重、檔案也會大好幾倍。代價是興櫃的常會沒有。
   - 全文只在第一次看到時抓（以公告網址判斷），每頁間隔 1 秒。
   - 只保留尚未召開與 30 天內剛開完的場次：畫面只顯示這兩種，全年的常會約兩千場、近 300 KB，
     基本資料頁每次都要下載，不值得。

授權：政府資料開放授權條款，可原樣呈現，須標示來源；觀測站 RSS 與公告全文見
stock_map docs/features/platform/資料來源與授權.md。
"""
import html
import re
import time
from datetime import datetime, timedelta

from finance_tools.core.roc_date import roc_to_iso
from finance_tools.core.timezone import taipei_now
from finance_tools.core.tw_codes import is_tw_etf, is_tw_stock
from finance_tools.market_events.common import OUT_DIR, fetch, load, write
from finance_tools.utils.http_fetch import get_bytes

HALTS_OUT = OUT_DIR / 'trading-halts.json'
MEETINGS_OUT = OUT_DIR / 'shareholder-meetings.json'

TWSE = 'https://openapi.twse.com.tw/v1/'
TPEX = 'https://www.tpex.org.tw/openapi/v1/'
MEETING_RSS = 'https://mopsov.twse.com.tw/nas/rss/mopsrss201002.xml'

KEEP_RESUMED_DAYS = 180
MEETING_WINDOW_DAYS = 30


def _listed(code):
    """股票與 ETF；權證（6 碼）、可轉債等不收。"""
    return is_tw_stock(code) or is_tw_etf(code)


def hhmm(value):
    """080000 → 08:00；空白回 None。"""
    value = str(value or '').strip()
    return f'{value[:2]}:{value[2:4]}' if len(value) == 6 and value.isdigit() else None


def rows_of(data, label):
    if not isinstance(data, list):
        raise ValueError(f'{label} 回應不是陣列')
    return data


# ── 暫停／恢復交易 ─────────────────────────────────────────────

def halts_twse(rows):
    out = []
    for r in rows_of(rows, 'TWTAWU'):
        code = str(r.get('Code', '')).strip()
        if not _listed(code):
            continue
        halt = roc_to_iso(r.get('TradingHaltDate'))
        if not halt:
            raise ValueError(f'TWTAWU 暫停日不合法：{r}')
        out.append(dict(market='twse', code=code, name=str(r.get('Name', '')).strip(),
                        haltDate=halt, haltTime=hhmm(r.get('TradingHaltTime')),
                        resumeDate=roc_to_iso(r.get('TradingResumptionDate')), resumeTime=hhmm(r.get('TradingResumptionTime'))))
    return out


def halts_tpex(rows):
    rows = sorted(rows_of(rows, 'tpex_spendi_history'), key=lambda r: int(str(r.get('Serial') or 0)))
    out, open_by_code = [], {}
    for r in rows:
        code = str(r.get('SecuritiesCompanyCode', '')).strip()
        if not _listed(code):
            continue
        halt, resume = roc_to_iso(r.get('DateOfSuspendedTrading')), roc_to_iso(r.get('DateOfResumedTrading'))
        if halt:
            rec = dict(market='tpex', code=code, name=str(r.get('CompanyName', '')).strip(),
                       haltDate=halt, haltTime=hhmm(r.get('TimeOfSuspendedTrading')), resumeDate=None, resumeTime=None)
            out.append(rec)
            open_by_code[code] = rec
        elif resume:
            rec = open_by_code.pop(code, None)
            if rec:
                rec['resumeDate'], rec['resumeTime'] = resume, hhmm(r.get('TimeOfResumedTrading'))
    return out


def merge_halts(old, fresh, today):
    """以（市場, 代號, 暫停日）合併；新抓的覆蓋舊的（恢復日可能後補），恢復滿 180 天才移除。"""
    key = lambda r: f"{r['market']}:{r['code']}:{r['haltDate']}"  # noqa: E731
    merged = {key(r): r for r in old}
    for r in fresh:
        # firstSeen：第一次在端點看到的日期（台北）。通知只在這一天送，避免「今晚公告、明天生效」
        # 在兩天的信裡各出現一次
        prev = merged.get(key(r), {})
        merged[key(r)] = {**r, 'id': key(r), 'firstSeen': prev.get('firstSeen', today)}
    cutoff = (datetime.fromisoformat(today) - timedelta(days=KEEP_RESUMED_DAYS)).date().isoformat()
    kept = [r for r in merged.values() if not r.get('resumeDate') or r['resumeDate'] >= cutoff]
    return sorted(kept, key=lambda r: (r['haltDate'], r['code']), reverse=True)


# ── 股東會 ─────────────────────────────────────────────────────

def book_closures(rows):
    """上市 t187ap38_L：(代號, 開會日) → 停止過戶起訖。"""
    out = {}
    for r in rows_of(rows, 't187ap38_L'):
        code, day = str(r.get('公司代號', '')).strip(), roc_to_iso(r.get('股東常(臨時)會日期-日期'))
        start, end = roc_to_iso(r.get('停止過戶起訖日期-起')), roc_to_iso(r.get('停止過戶起訖日期-訖'))
        if code and day and start and end:
            out[(code, day)] = (start, end)
    return out


def meetings(rows, market, closures, today):
    """只留 30 天內剛開完與尚未召開的場次。"""
    floor = (datetime.fromisoformat(today) - timedelta(days=MEETING_WINDOW_DAYS)).date().isoformat()
    out = []
    for r in rows_of(rows, f't187ap41/{market}'):
        code = str(r.get('公司代號', '')).strip()
        if not _listed(code):
            continue
        day = roc_to_iso(r.get('開會日期'))
        if not day:
            raise ValueError(f't187ap41/{market} 開會日期不合法：{r}')
        if day < floor:
            continue
        kind = str(r.get('股東常(臨時)會', '')).strip()
        rec = dict(code=code, name=str(r.get('公司名稱', '')).strip(), date=day,
                   kind='special' if '臨時' in kind else 'annual',
                   reelection=str(r.get('是否改選董監', '')).strip() == '是')
        closure = closures.get((code, day))
        if closure:
            rec['bookClosureStart'], rec['bookClosureEnd'] = closure
        out.append(rec)
    return out


def page_text(raw: bytes) -> str:
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        text = raw.decode('big5', errors='replace')
    text = re.sub(r'<script.*?</script>|<style.*?</style>', '', text, flags=re.S)
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', text))).strip()


def rss_items(raw: bytes):
    """觀測站 RSS 是 Big5，ElementTree 不收多位元組編碼，所以用 regex 拆。回傳臨時會公告的 (網址, 發布時間)。"""
    feed = raw.decode('big5', errors='replace')
    if '<channel>' not in feed:
        raise ValueError('RSS 格式不符')
    out = []
    for item in re.findall(r'<item>(.*?)</item>', feed, re.S):
        title = re.search(r'<title>(.*?)</title>', item, re.S)
        link = re.search(r'<link>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</link>', item, re.S)
        pub = re.search(r'<pubDate>(.*?)</pubDate>', item, re.S)
        if title and link and '臨時會' in title.group(1):
            out.append((link.group(1).strip(), pub.group(1).strip() if pub else ''))
    return out


def parse_notice(text: str, url: str):
    """召開股東臨時會公告全文 → 股東會紀錄。必要欄位缺漏時回 None（版面改了要讓人看到）。"""
    code = re.search(r'公司代號：\s*(\S+)', text)
    name = re.search(r'公司名稱：\s*(\S+)', text)
    day = re.search(r'開會日期：\s*(\S+)', text)
    if not (code and name and day and roc_to_iso(day.group(1))):
        return None
    rec = dict(code=code.group(1), name=name.group(1), date=roc_to_iso(day.group(1)), kind='special')
    closure = re.search(r'停止股票過戶起訖日期：\s*(\S+?)至(\S+)', text)
    if closure and roc_to_iso(closure.group(1)) and roc_to_iso(closure.group(2)):
        rec['bookClosureStart'], rec['bookClosureEnd'] = roc_to_iso(closure.group(1)), roc_to_iso(closure.group(2))
    agenda = re.search(r'會議召集事由：(.*?)\*會議召集事由是否涉及', text)
    if agenda:
        # 「臨時動議」每份都有，沒有資訊量
        body = re.sub(r'\s*\d+\s*[.、．]\s*臨時動議\s*[。.]?\s*$', '', agenda.group(1).strip())
        rec['agenda'] = body.strip()[:400]
    election = re.search(r'選舉事項\s*(\S)\s*無\s*(\S)\s*有', text)
    rec['reelection'] = bool(election and election.group(2) == '●')
    note = re.search(r'選舉事項\s*\S\s*無\s*●\s*有：說明：\s*(.*?)\s*目前依公司章程', text)
    if rec['reelection'] and note and note.group(1).strip():
        rec['electionNote'] = note.group(1).strip()[:80]
    appraisal = re.search(r'收買請求權：\s*(\S)\s*是\s*(\S)\s*否', text)
    # 異議股東可請求收買股份：多半是合併、收購、分割、讓與主要營業
    rec['appraisalRight'] = bool(appraisal and appraisal.group(1) == '●')
    rec['source'] = url
    return rec


def rss_meetings(old_rows, today, refetch=False):
    """讀 RSS，只抓沒看過的公告全文。回傳 (本次與先前的 RSS 紀錄, 失敗訊息)。"""
    floor = (datetime.fromisoformat(today) - timedelta(days=MEETING_WINDOW_DAYS)).date().isoformat()
    kept = {(r['code'], r['date']): r for r in old_rows if r.get('source') and r['date'] >= floor}
    seen = set() if refetch else {r['source'] for r in kept.values()}
    errors = []
    items = rss_items(get_bytes(MEETING_RSS, headers={'User-Agent': 'Mozilla/5.0'}, timeout=30))
    # 舊的先處理，同一場的更正公告（新增事項、補充紀念品）晚發布、蓋過舊的
    for url, _pub in reversed(items):
        if url in seen:
            continue
        try:
            rec = parse_notice(page_text(get_bytes(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=30)), url)
        except Exception as e:
            errors.append(f'{url}：{e}')
            continue
        finally:
            time.sleep(1)
        if not rec:
            errors.append(f'{url}：全文格式不符')
            continue
        if _listed(rec['code']) and rec['date'] >= floor:
            prev = kept.get((rec['code'], rec['date']), {})
            # 同一場的更正公告沿用第一次的 firstSeen，不重複通知。
            # 這個欄位上線前就抓到的公告沒有 firstSeen，通知端視為舊事件不送
            first = prev.get('firstSeen') if prev.get('source') else today
            if first:
                rec['firstSeen'] = first
            kept[(rec['code'], rec['date'])] = rec
    return kept, errors, len(items)


def run(dry_run: bool = False, refetch_rss: bool = False) -> int:
    now = taipei_now()
    today = now.date().isoformat()
    generated = now.isoformat(timespec='seconds')
    failed = False

    try:
        fresh = halts_twse(fetch(TWSE + 'exchangeReport/TWTAWU')) + halts_tpex(fetch(TPEX + 'tpex_spendi_history'))
        halts = merge_halts(load(HALTS_OUT, {}).get('halts', []), fresh, today)
        active = [r for r in halts if r['haltDate'] <= today and (not r['resumeDate'] or r['resumeDate'] > today)]
        upcoming = [r for r in halts if r['haltDate'] > today]
        print(f'暫停交易：累積 {len(halts)} 筆｜目前暫停 {len(active)}｜即將暫停 {len(upcoming)}')
        for r in active + upcoming:
            print(f"    {r['code']} {r['name']} {r['haltDate']}～{r['resumeDate'] or '未定'}")
        if not dry_run:
            write(HALTS_OUT, {'generatedAt': generated, 'halts': halts})
    except Exception as e:
        print(f'❌ 暫停交易抓取失敗：{e}；保留舊檔')
        failed = True

    try:
        closures = book_closures(fetch(TWSE + 'opendata/t187ap38_L'))
        rows = (meetings(fetch(TWSE + 'opendata/t187ap41_L'), 'twse', closures, today)
                + meetings(fetch(TPEX + 't187ap41_O'), 'tpex', {}, today))
        old_rows = load(MEETINGS_OUT, {}).get('meetings', [])
        try:
            from_rss, errors, n_items = rss_meetings(old_rows, today, refetch_rss)
            print(f'股東會 RSS：{n_items} 則臨時會公告，保留 {len(from_rss)} 場')
        except Exception as e:
            # RSS 掛了不擋開放資料；先前抓到的 RSS 紀錄照留
            floor = (datetime.fromisoformat(today) - timedelta(days=MEETING_WINDOW_DAYS)).date().isoformat()
            from_rss = {(r['code'], r['date']): r for r in old_rows if r.get('source') and r['date'] >= floor}
            errors = [f'RSS 讀取失敗：{e}']
        for err in errors:
            print(f'⚠️  {err}')
        failed = failed or bool(errors)
        # 同一場以 RSS 為準；開放資料補 RSS 沒有的場次（常會、漏抓的臨時會）
        merged = dict(from_rss)
        for r in rows:
            merged.setdefault((r['code'], r['date']), r)
        rows = sorted(merged.values(), key=lambda r: (r['code'], r['date']))
        upcoming = [r for r in rows if r['date'] >= today]
        print(f'股東會：近 30 天與未來 {len(rows)} 場（{len({r["code"] for r in rows})} 家）｜尚未召開 {len(upcoming)} 場')
        if not dry_run:
            write(MEETINGS_OUT, {'generatedAt': generated, 'meetings': rows})
    except Exception as e:
        print(f'❌ 股東會抓取失敗：{e}；保留舊檔')
        failed = True

    return 1 if failed else 0
