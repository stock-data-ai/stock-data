"""經營權及營業範圍異（變）動專區：上市＋上櫃，每日快照並累積歷史 → events/control-changes.json。

四份清單（證交所 t187ap24～27_L、櫃買 mopsfin_t187ap24～27_O）：

- 24 經營權異動：董事席次變動過半、大股東轉讓股權、公開收購等。→ 公司頁「籌碼 → 內部人」
- 25 營業範圍重大變更：主要業務換掉、處分全部廠房等。→ 公司頁「基本資料」
- 26 經營權異動且營業範圍重大變更，停止買賣 → 公司頁「基本資料」紅框
- 27 同上，列為變更交易 → 公司頁「基本資料」紅框

**興櫃沒有這個專區**：櫃買的端點清單只有 `_O`，改成 `_R` 會被轉址。

端點是「專區目前列著誰」，不是每日事件，一份約涵蓋兩年。公司移出專區後端點就查不到，
所以這裡累積：每筆記 firstSeen／lastSeen，移出專區的改 `listed: false` 繼續保留
（經營權換過手這件事本身不會過期）。停止買賣／變更交易只有 `listed: true` 才代表現在的狀態。

**任一來源失敗就保留舊檔並報錯**：只抓到一半就寫檔，另一半會被誤判成「移出專區」。

上市與上櫃欄位名不同：上市 `出表日期`／`公司代號`／`公司名稱`，上櫃 `Date`／
`SecuritiesCompanyCode`／`CompanyName`；其餘中文欄位兩邊相同。
沒有資料時端點回一筆全部空字串的列，不是空陣列。

「新進專區的公司在題材名單內」的提醒要讀題材名單，由 stock_map 讀取這份時比對（import_market_events.py）。

授權：政府資料開放授權條款，可原樣呈現，須標示來源。
"""
from datetime import datetime, timedelta

from finance_tools.core.roc_date import roc_to_iso, roc_year_to_ad
from finance_tools.core.timezone import taipei_now
from finance_tools.market_events.common import OUT_DIR, fetch, load, write

OUT = OUT_DIR / 'control-changes.json'

TWSE = 'https://openapi.twse.com.tw/v1/opendata/'
TPEX = 'https://www.tpex.org.tw/openapi/v1/'
# (清單種類, 市場, 網址)
SOURCES = [
    ('control', 'twse', TWSE + 't187ap24_L'),
    ('control', 'tpex', TPEX + 'mopsfin_t187ap24_O'),
    ('scope', 'twse', TWSE + 't187ap25_L'),
    ('scope', 'tpex', TPEX + 'mopsfin_t187ap25_O'),
    ('suspended', 'twse', TWSE + 't187ap26_L'),
    ('suspended', 'tpex', TPEX + 'mopsfin_t187ap26_O'),
    ('altered', 'twse', TWSE + 't187ap27_L'),
    ('altered', 'tpex', TPEX + 'mopsfin_t187ap27_O'),
]

# 移出專區後還保留多久（以 lastSeen 起算）。專區本身約列兩年，再留兩年夠看「這家換過經營權」。
KEEP_DELISTED_DAYS = 730


def field(row, *names):
    for name in names:
        v = row.get(name)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ''


def normalize(kind, market, rows):
    """回傳 (key, 記錄) 清單。全空的佔位列略過；有代號但必要欄位壞掉就整份報錯。"""
    if not isinstance(rows, list):
        raise ValueError(f'{kind}/{market} 回應不是陣列')
    out = []
    for row in rows:
        code = field(row, '公司代號', 'SecuritiesCompanyCode')
        if not code:
            continue
        rec = {'code': code, 'name': field(row, '公司名稱', 'CompanyName'), 'market': market}
        if kind == 'control':
            rec['date'] = roc_to_iso(field(row, '經營權異動日期'))
            rec['description'] = field(row, '經營權異動說明').replace('\r\n', '\n').strip()
            if not rec['date'] or not rec['description']:
                raise ValueError(f'{kind}/{market} 欄位不完整：{row}')
            key = f"control:{market}:{code}:{rec['date']}"
        elif kind == 'scope':
            year, quarter = field(row, '年度'), field(row, '季別')
            if not year.isdigit() or quarter not in {'1', '2', '3', '4'}:
                raise ValueError(f'{kind}/{market} 年度季別不合法：{row}')
            rec['year'] = roc_year_to_ad(year)
            rec['quarter'] = int(quarter)
            rec['description'] = field(row, '營業範圍重大變更說明').lstrip('●').strip()
            if not rec['description']:
                raise ValueError(f'{kind}/{market} 欄位不完整：{row}')
            key = f"scope:{market}:{code}:{rec['year']}Q{rec['quarter']}"
        else:
            rec['kind'] = kind
            rec['date'] = roc_to_iso(field(row, '停止買賣開始日', '變更交易開始日'))
            if not rec['date']:
                raise ValueError(f'{kind}/{market} 開始日不合法：{row}')
            key = f"{kind}:{market}:{code}:{rec['date']}"
        out.append((key, rec))
    return out


def merge(old_list, fetched, today):
    """以 key 合併：本次有的 listed=true 並更新內容；本次沒有的 listed=false；過久的移出。"""
    old = {r['id']: r for r in old_list}
    merged = {}
    for key, rec in fetched:
        prev = old.get(key, {})
        merged[key] = {'id': key, **rec, 'firstSeen': prev.get('firstSeen', today), 'lastSeen': today, 'listed': True}
    cutoff = (datetime.fromisoformat(today) - timedelta(days=KEEP_DELISTED_DAYS)).date().isoformat()
    for key, rec in old.items():
        if key not in merged and rec.get('lastSeen', today) >= cutoff:
            merged[key] = {**rec, 'listed': False}
    return list(merged.values())


def run(dry_run: bool = False) -> int:
    groups = {'control': [], 'scope': [], 'suspended': [], 'altered': []}
    for kind, market, url in SOURCES:
        try:
            rows = normalize(kind, market, fetch(url))
        except Exception as e:
            print(f'❌ {kind}/{market} 失敗：{e}；保留舊檔，不寫入')
            return 1
        print(f'  {kind}/{market}：{len(rows)} 筆')
        groups[kind].extend(rows)

    now = taipei_now()
    today = now.date().isoformat()
    old = load(OUT, {})
    control = merge(old.get('controlChanges', []), groups['control'], today)
    scope = merge(old.get('scopeChanges', []), groups['scope'], today)
    restrictions = merge(old.get('tradingRestrictions', []), groups['suspended'] + groups['altered'], today)

    control.sort(key=lambda r: (r['date'], r['code']), reverse=True)
    scope.sort(key=lambda r: (r['year'], r['quarter'], r['code']), reverse=True)
    restrictions.sort(key=lambda r: (r['date'], r['code']), reverse=True)

    old_ids = {r['id'] for k in ('controlChanges', 'scopeChanges') for r in old.get(k, [])}
    new = [r for r in control + scope if r['id'] not in old_ids]
    print(f'經營權異動 {len(control)} 筆｜營業範圍變更 {len(scope)} 筆｜停止買賣／變更交易（列管中）'
          f' {sum(r["listed"] for r in restrictions)} 筆｜新進專區 {len(new) if old else 0} 筆')

    out = {
        'generatedAt': now.isoformat(timespec='seconds'),
        'controlChanges': control,
        'scopeChanges': scope,
        'tradingRestrictions': restrictions,
    }
    if not dry_run:
        write(OUT, out)
    return 0
