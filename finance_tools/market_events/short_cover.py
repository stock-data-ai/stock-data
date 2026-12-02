"""每日停券（融券強制回補）事件快照＋已結束事件保留 180 天 → events/short-cover-events.json。

兩板完整成功才原子寫入。停券起日為官方標示的最後回補日；不推算缺漏的迄日。只讀官方 OpenAPI。

同一份檔還帶兩樣東西（都是已上架 App 讀的 `/live/short-cover-events.json` 欄位，不可改名或改型別）：
- `calendar`：台股休市日曆，轉自本 repo `finance_tools/core/trading_day.py` 的日曆檔（兩個 repo 唯一的一份）。
- `metrics`：停券公司的融券餘額與 5 日變化，取自本 repo 的 `chip-history.json`。
  `daysToCover`（回補天數＝餘額 ÷ 20 日均量）要用 stock_map 的收盤歷史，那份含 FinMind 回補的
  成交量、不能放進公開 repo，所以這裡**不寫** daysToCover，由 stock_map import_market_events.py 補上。

**只在晚班跑**：櫃買 `tpex_margin_trading_term` 要下午才換出表日期（2026-09-18 11:52 實測仍回前一交易日），
而這裡要求出表日期＝今天，早班必定失敗。
"""
import json
import math
from datetime import timedelta

from finance_tools.core.roc_date import roc_to_iso
from finance_tools.core.timezone import taipei_today
from finance_tools.core.trading_day import CALENDAR_PATH
from finance_tools.market_events.common import OUT_DIR, ROOT, fetch, load, write

OUT = OUT_DIR / 'short-cover-events.json'
CHIP_HISTORY = ROOT / 'src/data/market/chip-history.json'
SOURCES = {
    'twse': 'https://openapi.twse.com.tw/v1/exchangeReport/BFI84U',
    'tpex': 'https://www.tpex.org.tw/openapi/v1/tpex_margin_trading_term',
}
KEEP_ENDED_DAYS = 180


def required_date(value, optional=False):
    """民國日期 → ISO；optional 時空白回 None，其餘格式不對直接拋錯（資料源改版就停下來，不寫半套）。"""
    value = str(value).strip()
    if not value and optional:
        return None
    iso = roc_to_iso(value)
    if iso is None:
        raise ValueError(f'不合法民國日期：{value!r}')
    return iso


def normalize(rows, market):
    if not isinstance(rows, list) or not rows:
        raise ValueError(f'{market} 回空或格式錯誤，保留舊檔並報錯')
    result = {}
    for row in rows:
        if market == 'twse':
            code, name, start, end = (row[k] for k in ('Code', 'Name', 'StartDate', 'EndDate'))
        else:
            code, name, start, end = (row[k] for k in ('SecuritiesCompanyCode', 'CompanyName', 'ShortSaleSuspensionStartDate', 'ShortSaleSuspensionEndDate'))
        start, end = required_date(start), required_date(end, optional=True)
        if not code or not name or (end and end < start):
            raise ValueError(f'{market} 不合法事件：{row}')
        key = f'{market}:{code}:{start}'
        event = result.setdefault(key, dict(id=key, market=market, code=code, name=name, coverDate=start, endDate=end, reasons=[]))
        if event['endDate'] != end:
            raise ValueError(f'同一事件迄日衝突：{key}')
        reason = row['Reason'].strip()
        if reason and reason not in event['reasons']:
            event['reasons'].append(reason)
    return list(result.values())


def calendar(data):
    """休市日曆檔 → App 讀的 {years, closedDates}（欄位與型別不可改）；臨時停市（unscheduled）併進 closedDates。"""
    if not isinstance(data, dict) or not data.get('years') or not isinstance(data.get('closedDates'), list):
        raise ValueError('台股休市日曆缺漏')
    closed = set(data['closedDates']) | set(data.get('unscheduled') or {})
    return dict(years=sorted(data['years']), closedDates=sorted(closed))


def finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


def build(inputs, existing, today):
    cal = calendar(inputs['calendar'])
    current = normalize(inputs['twse'], 'twse') + normalize(inputs['tpex'], 'tpex')
    if any(required_date(row['Date']) != today.isoformat() for row in inputs['tpex']):
        raise ValueError('上櫃出表日期不是今天，保留舊檔並報錯')
    # 更新公告以本次快照為準；消失的未結束公告不再當成有效期限。
    known = {e['id']: e for e in existing.get('events', []) if e.get('endDate') and e['endDate'] < today.isoformat()}
    known.update({e['id']: e for e in current})
    cutoff = (today - timedelta(days=KEEP_ENDED_DAYS)).isoformat()
    events = sorted((e for e in known.values() if not e['endDate'] or e['endDate'] >= cutoff), key=lambda e: (e['coverDate'], e['code']))
    chips = inputs.get('chips') or {}
    dates = chips.get('dates', [])
    metrics = {}
    for code in sorted({e['code'] for e in events}):
        arr = chips.get('codes', {}).get(code, {}).get('sBal', [])
        if len(arr) != len(dates):
            continue
        indexes = [i for i, v in enumerate(arr) if finite(v)]
        if not indexes:
            continue
        i = indexes[-1]
        change = arr[i] - arr[i - 5] if i >= 5 and finite(arr[i - 5]) else None
        metrics[code] = dict(date=dates[i], balance=arr[i], change5=change)
    return dict(lastUpdated=today.isoformat(), calendar=cal, events=events, metrics=metrics)


def run(dry_run: bool = False) -> int:
    try:
        inputs = {key: fetch(url) for key, url in SOURCES.items()}
        inputs['calendar'] = json.loads(CALENDAR_PATH.read_text(encoding='utf-8'))
        try:
            inputs['chips'] = json.loads(CHIP_HISTORY.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            print(f'WARNING: 融券餘額讀取失敗，本次不提供餘額或推播：{exc}')
            inputs['chips'] = {}
        out = build(inputs, load(OUT, {}), taipei_today())
    except Exception as e:
        print(f'❌ 停券事件失敗：{e}；保留舊檔')
        return 1
    print(f"停券事件 {len(out['events'])} 筆；有融券餘額 {len(out['metrics'])} 檔")
    if not dry_run:
        write(OUT, out)
    return 0
