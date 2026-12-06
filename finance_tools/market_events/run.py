"""市場事件排程入口：一班跑完全部，每份各自成敗，最後寫 status.json 給 stock_map 讀。

早班（台北 12 點前）只跑會在早上變的三份；停券與經營權只在晚班：
- 停券：櫃買下午才換出表日期，早班必定失敗（見 short_cover.py）。
- 經營權：端點是「專區目前列著誰」的清單、約涵蓋兩年，一天一次就夠。

內部人申報排第一：端點只回最新一天，漏一天補不回來，不能被其他項目拖住。
"""
from finance_tools.core.timezone import taipei_now
from finance_tools.market_events import control_changes, corporate_events, exright_calendar, insider_transfers, short_cover
from finance_tools.market_events.common import STATUS_PATH, write

# (名稱, 執行函式, 是否只在晚班)
JOBS = [
    ('insider-transfers', lambda a: insider_transfers.run(a.dry_run), False),
    ('short-cover-events', lambda a: short_cover.run(a.dry_run), True),
    ('corporate-events', lambda a: corporate_events.run(a.dry_run, a.refetch_rss), False),
    ('control-changes', lambda a: control_changes.run(a.dry_run), True),
    ('exright-calendar', lambda a: exright_calendar.run(a.dry_run, a.force), False),
]


def run(args) -> int:
    now = taipei_now()
    evening = now.hour >= 12
    only = set(args.only or [])
    unknown = only - {name for name, _, _ in JOBS}
    if unknown:
        print(f'❌ 不認得的項目：{sorted(unknown)}')
        return 2
    results = {}
    for name, job, evening_only in JOBS:
        if (only and name not in only) or (not only and evening_only and not evening):
            results[name] = 'skipped'
            continue
        print(f'\n── {name} ──')
        try:
            results[name] = 'ok' if job(args) == 0 else 'failed'
        except Exception as e:  # 一份的程式錯誤不擋其他份
            print(f'❌ {name} 例外：{e!r}')
            results[name] = 'failed'

    print('\n' + '｜'.join(f'{k} {v}' for k, v in results.items()))
    if not args.dry_run:
        write(STATUS_PATH, {'generatedAt': now.isoformat(timespec='seconds'),
                            'shift': 'evening' if evening else 'morning', 'results': results})
    return 1 if 'failed' in results.values() else 0
