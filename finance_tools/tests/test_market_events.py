"""市場事件（finance_tools/market_events）的解析與累積規則。全部離線。

2026-12 從 stock_map test_methods/{short-cover,control-changes,corporate-events} 搬來；
停券的回補天數留在 stock_map（test_methods/market-events/test_import_market_events.py）。
"""
import json
from datetime import date

import pytest

from finance_tools.market_events import control_changes, corporate_events, exright_calendar, insider_transfers, short_cover


# ── 停券 ─────────────────────────────────────────────────────

def test_short_cover_dates():
    assert short_cover.required_date('1150914') == '2026-09-14'
    assert short_cover.required_date('', optional=True) is None
    for value in ['1150230', '1151399', 'bad']:
        with pytest.raises(ValueError):
            short_cover.required_date(value)


def test_short_cover_merge_reasons_and_missing_end():
    rows = [dict(Code='2323', Name='中環', StartDate='1150923', EndDate='', Reason=r) for r in ['除息', '減資', '除息']]
    out = short_cover.normalize(rows, 'twse')
    assert len(out) == 1
    assert out[0]['reasons'] == ['除息', '減資']
    assert out[0]['endDate'] is None
    otc = short_cover.normalize([dict(SecuritiesCompanyCode='1234', CompanyName='測試', ShortSaleSuspensionStartDate='1150914',
                                      ShortSaleSuspensionEndDate='1150917', Reason='')], 'tpex')
    assert otc[0]['coverDate'] == '2026-09-14'
    assert otc[0]['reasons'] == []


def test_short_cover_calendar_passes_trading_calendar_through():
    # 休市日怎麼判斷在 trading_day.py；這裡只轉成 App 讀的 {years, closedDates}，
    # 臨時停市（unscheduled）要併進 closedDates，舊年份不能被丟掉。
    out = short_cover.calendar(dict(years=[2027, 2026], closedDates=['2026-12-25', '2027-01-01'],
                                    unscheduled={'2026-10-23': '颱風'}))
    assert out == dict(years=[2026, 2027], closedDates=['2026-10-23', '2026-12-25', '2027-01-01'])
    for bad in [None, [], dict(years=[], closedDates=[]), dict(years=[2026])]:
        with pytest.raises(ValueError):
            short_cover.calendar(bad)
    with pytest.raises(ValueError):
        short_cover.normalize([], 'twse')


def test_short_cover_correction_replaces_active_snapshot_and_preserves_ended_history():
    old = dict(id='twse:old:2026-09-01', code='old', coverDate='2026-09-01', endDate='2026-09-04')
    removed = dict(id='twse:gone:2026-09-15', code='gone', coverDate='2026-09-15', endDate=None)
    inputs = dict(twse=[dict(Code='2330', Name='台積電', StartDate='1150921', EndDate='1150924', Reason='除息')],
                  tpex=[dict(Date='1150914', SecuritiesCompanyCode='1234', CompanyName='測試', ShortSaleSuspensionStartDate='1150914',
                             ShortSaleSuspensionEndDate='', Reason='')],
                  calendar=dict(years=[2026], closedDates=['2026-01-01']),
                  chips=dict(dates=['2026-09-11'], codes={'2330': {'sBal': [0]}}))
    out = short_cover.build(inputs, {'events': [old, removed]}, date(2026, 9, 14))
    assert old in out['events']
    assert removed not in out['events']
    # daysToCover 由 stock_map 補，這裡不寫
    assert out['metrics']['2330'] == dict(date='2026-09-11', balance=0, change5=None)


def test_short_cover_requires_today_tpex_table():
    inputs = dict(twse=[dict(Code='2330', Name='台積電', StartDate='1150921', EndDate='', Reason='')],
                  tpex=[dict(Date='1150913', SecuritiesCompanyCode='1234', CompanyName='測試', ShortSaleSuspensionStartDate='1150914',
                             ShortSaleSuspensionEndDate='', Reason='')],
                  calendar=dict(years=[2026], closedDates=[]))
    with pytest.raises(ValueError, match='上櫃出表日期'):
        short_cover.build(inputs, {}, date(2026, 9, 14))


# ── 經營權異動 ───────────────────────────────────────────────

def test_control_twse_and_tpex_field_names():
    twse = control_changes.normalize('control', 'twse', [{'出表日期': '1151103', '公司代號': '1516', '公司名稱': '川飛',
                                                          '經營權異動日期': '1150629', '經營權異動說明': '席次過半\r\n第二段'}])
    tpex = control_changes.normalize('control', 'tpex', [{'Date': '1151104', 'SecuritiesCompanyCode': '3489', 'CompanyName': '森寶',
                                                          '經營權異動日期': '1150819', '經營權異動說明': '公開收購'}])
    assert twse[0][1]['date'] == '2026-06-29'
    assert twse[0][1]['description'] == '席次過半\n第二段'
    assert tpex[0][0] == 'control:tpex:3489:2026-08-19'


def test_control_blank_placeholder_row_is_empty_not_error():
    rows = control_changes.normalize('suspended', 'twse', [{'出表日期': '1151103', '公司代號': '', '公司名稱': '', '停止買賣開始日': ''}])
    assert rows == []


def test_control_scope_period_and_bullet():
    rows = control_changes.normalize('scope', 'tpex', [{'序號': '1', '年度': '115', '季別': '2', 'SecuritiesCompanyCode': '1593',
                                                        'CompanyName': '祺驊', '營業範圍重大變更說明': '●處分全部廠房。\n'}])
    key, rec = rows[0]
    assert key == 'scope:tpex:1593:2026Q2'
    assert rec['description'] == '處分全部廠房。'


def test_control_broken_row_fails_whole_source():
    with pytest.raises(ValueError):
        control_changes.normalize('control', 'twse', [{'公司代號': '1516', '經營權異動日期': 'bad', '經營權異動說明': 'x'}])


def test_control_merge_keeps_first_seen_and_marks_delisted():
    old = [
        {'id': 'a', 'code': '1', 'firstSeen': '2026-01-01', 'lastSeen': '2026-11-01', 'listed': True},
        {'id': 'gone', 'code': '2', 'firstSeen': '2026-01-01', 'lastSeen': '2026-11-01', 'listed': True},
        {'id': 'ancient', 'code': '3', 'firstSeen': '2023-01-01', 'lastSeen': '2023-06-01', 'listed': False},
    ]
    out = {r['id']: r for r in control_changes.merge(old, [('a', {'code': '1'}), ('new', {'code': '4'})], '2026-11-04')}
    assert out['a']['firstSeen'] == '2026-01-01'
    assert out['a']['lastSeen'] == '2026-11-04'
    assert out['gone']['listed'] is False
    assert out['new']['listed'] is True
    assert 'ancient' not in out


# ── 暫停交易、股東會 ─────────────────────────────────────────

def test_halts_twse_row_has_both_dates():
    out = corporate_events.halts_twse([{'Code': '1218', 'Name': '泰山', 'TradingHaltDate': '1150813', 'TradingHaltTime': '080000',
                                        'TradingResumptionDate': '1150814', 'TradingResumptionTime': '080000'}])
    assert (out[0]['haltDate'], out[0]['haltTime'], out[0]['resumeDate']) == ('2026-08-13', '08:00', '2026-08-14')


def test_halts_tpex_pairs_split_rows_and_skips_warrants():
    rows = [
        {'Serial': '2', 'SecuritiesCompanyCode': '1788', 'CompanyName': '杏昌', 'DateOfSuspendedTrading': '',
         'TimeOfSuspendedTrading': '', 'DateOfResumedTrading': '1150622', 'TimeOfResumedTrading': '080000'},
        {'Serial': '1', 'SecuritiesCompanyCode': '1788', 'CompanyName': '杏昌', 'DateOfSuspendedTrading': '1150618',
         'TimeOfSuspendedTrading': '080000', 'DateOfResumedTrading': '', 'TimeOfResumedTrading': ''},
        {'Serial': '3', 'SecuritiesCompanyCode': '738941', 'CompanyName': '權證', 'DateOfSuspendedTrading': '1150715',
         'TimeOfSuspendedTrading': '080000', 'DateOfResumedTrading': '', 'TimeOfResumedTrading': ''},
        {'Serial': '4', 'SecuritiesCompanyCode': '8047', 'CompanyName': '星雲', 'DateOfSuspendedTrading': '1151104',
         'TimeOfSuspendedTrading': '080000', 'DateOfResumedTrading': '', 'TimeOfResumedTrading': ''},
        {'Serial': '5', 'SecuritiesCompanyCode': '00981A', 'CompanyName': 'ETF', 'DateOfSuspendedTrading': '1151105',
         'TimeOfSuspendedTrading': '080000', 'DateOfResumedTrading': '', 'TimeOfResumedTrading': ''},
    ]
    out = {r['code']: r for r in corporate_events.halts_tpex(rows)}
    assert set(out) == {'1788', '8047', '00981A'}
    assert out['1788']['resumeDate'] == '2026-06-22'
    assert out['8047']['resumeDate'] is None


def test_halts_merge_updates_resume_and_drops_old():
    old = [
        dict(id='tpex:8047:2026-11-04', market='tpex', code='8047', haltDate='2026-11-04', resumeDate=None),
        dict(id='twse:1:2026-01-01', market='twse', code='1', haltDate='2026-01-01', resumeDate='2026-01-02'),
    ]
    fresh = [dict(market='tpex', code='8047', haltDate='2026-11-04', resumeDate='2026-11-05')]
    out = corporate_events.merge_halts(old, fresh, '2026-11-05')
    assert len(out) == 1
    assert out[0]['resumeDate'] == '2026-11-05'


def test_meetings_window_kind_reelection_and_book_closure():
    closures = corporate_events.book_closures([{'公司代號': '1527', '股東常(臨時)會日期-日期': '1151119',
                                                '停止過戶起訖日期-起': '1151021', '停止過戶起訖日期-訖': '1151119'}])
    rows = [
        {'公司代號': '1527', '公司名稱': '鑽全', '股東常(臨時)會': '臨時會', '開會日期': '1151119', '是否改選董監': '是'},
        {'公司代號': '1101', '公司名稱': '台泥', '股東常(臨時)會': '常會', '開會日期': '1150522', '是否改選董監': '否'},
    ]
    out = corporate_events.meetings(rows, 'twse', closures, '2026-11-04')
    assert len(out) == 1
    assert (out[0]['kind'], out[0]['reelection'], out[0]['bookClosureStart']) == ('special', True, '2026-10-21')


def test_meetings_bad_date_fails():
    with pytest.raises(ValueError):
        corporate_events.meetings([{'公司代號': '1101', '開會日期': 'x'}], 'twse', {}, '2026-11-04')


NOTICE = (
    '<html><body>召開股東臨時會之公告 公司代號：6488 公司名稱：環球晶 二、股東會種類：股東臨時會 '
    '（一）開會日期：115年12月21日 （二）停止股票過戶起訖日期：115年11月22日至115年12月21日 '
    '（四）會議召集事由： 1.討論事項： (1)本公司擬以私募方式辦理發行國內無擔保轉換公司債案。 2.臨時動議 '
    '*會議召集事由是否涉及公司法、企業併購法或相關法令規定，異議股東得行使股份收買請求權：●是○否 '
    '選舉事項 ○無 ●有：說明： 補選一席董事案 目前依公司章程所定董監事之選任方式為 ●採用累積投票制</body></html>'
)


def test_rss_big5_feed_keeps_special_meetings_only():
    feed = ('<?xml version="1.0" encoding="big5"?><rss><channel><title>股東會資訊</title>'
            '<item><title>(6488)環球晶-股東臨時會召開公告</title><link> <![CDATA[https://x/a]]></link>'
            '<pubDate>Mon, 2 Nov 2026 21:02:25 +0800</pubDate></item>'
            '<item><title>(2330)台積電-股東常會召開公告</title><link> <![CDATA[https://x/b]]></link></item>'
            '</channel></rss>').encode('big5')
    assert [u for u, _ in corporate_events.rss_items(feed)] == ['https://x/a']


def test_rss_notice_fields():
    rec = corporate_events.parse_notice(corporate_events.page_text(NOTICE.encode('utf-8')), 'https://x/a')
    assert (rec['code'], rec['date'], rec['kind']) == ('6488', '2026-12-21', 'special')
    assert (rec['bookClosureStart'], rec['bookClosureEnd']) == ('2026-11-22', '2026-12-21')
    assert rec['agenda'] == '1.討論事項： (1)本公司擬以私募方式辦理發行國內無擔保轉換公司債案。'
    assert rec['reelection'] is True
    assert rec['electionNote'] == '補選一席董事案'
    assert rec['appraisalRight'] is True


def test_rss_unknown_layout_returns_none():
    assert corporate_events.parse_notice('完全不同的頁面', 'https://x/a') is None


# ── 內部人申報轉讓 ───────────────────────────────────────────

def test_insider_tpex_aliases_and_total_shares_fallback():
    row = {'Date': '1150904', 'SecuritiesCompanyCode': '6016', 'CompanyName': '康和證', '申請人身分': '董事',
           '姓名': '甲', '預定轉讓方式及股數-轉讓方式': '洽特定人', '預定轉讓方式及股數-轉讓股數': '',
           '預定轉讓總股數-自有持股': '1,000,000', '預定轉讓總股數-保留運用決定權信託股數': '200,000',
           '目前持有股數-自有持股': '3,000,000', '目前持有股數-保留運用決定權信託股數': '0',
           '有效轉讓期間': '1150907~1151006'}
    t = insider_transfers.normalize(row, 'tpex')
    assert (t['date'], t['role'], t['shares'], t['holding'], t['pctOfHolding']) == ('2026-09-04', '董事', 1_200_000, 3_000_000, 40.0)
    assert (t['validFrom'], t['validTo']) == ('2026-09-07', '2026-10-06')
    assert insider_transfers.normalize({'出表日期': '', '公司代號': '2330'}, 'twse') is None


def test_insider_blank_row_means_no_filings_not_error():
    # 2026-12-02 上市、上櫃都沒人申報，端點各回一筆空白列
    assert insider_transfers.is_no_filing_day([{'出表日期': '1151202', '公司代號': '', '姓名': ''}])
    assert insider_transfers.is_no_filing_day([{'Date': '1151202', 'SecuritiesCompanyCode': '', 'CompanyName': ''}])
    assert not insider_transfers.is_no_filing_day([])
    assert not insider_transfers.is_no_filing_day([{'unexpected': 'x'}])


def test_insider_accumulate_dedups_corrects_zero_and_rolls_window():
    base = dict(code='2330', person='甲', method='一般交易', name='', market='twse', role='', holding=0,
                pctOfHolding=None, validFrom=None, validTo=None)
    existing = {'lastUpdated': '2026-09-03', 'transfers': [
        {**base, 'date': '2026-09-03', 'shares': 0},          # 讀錯欄時存下的 0 張
        {**base, 'date': '2025-01-01', 'shares': 5, 'code': '1101'},  # 滾出視窗
    ]}
    fetched = [{**base, 'date': '2026-09-03', 'shares': 1000}, {**base, 'date': '2026-09-03', 'shares': 1000}]
    out, stats = insider_transfers.accumulate(existing, fetched, date(2026, 9, 4), 'now')
    assert [(t['date'], t['shares']) for t in out['transfers']] == [('2026-09-03', 1000)]
    assert (stats['added'], stats['corrected'], stats['dropped']) == (1, 1, 1)
    assert (out['lastUpdated'], out['generatedAt'], out['windowDays']) == ('2026-09-03', 'now', 366)


# ── 除權息 ───────────────────────────────────────────────────

def test_exright_num_like_parse_float():
    assert exright_calendar.num('1,234.5') == 1234.5
    assert exright_calendar.num('2') == 2 and isinstance(exright_calendar.num('2'), int)
    assert exright_calendar.num('2.000') == 2 and isinstance(exright_calendar.num('2.000'), int)
    assert exright_calendar.num('0.5元') == 0.5
    for v in [None, '', '0', '-1', 'abc', '0.000']:
        assert exright_calendar.num(v) is None


def test_exright_kind_and_event_shape():
    assert [exright_calendar.kind_of(s) for s in ['除息', '息', '除權息', '', None, ' 權 ']] == ['息', '息', '權息', '息', '息', '權']
    e = exright_calendar.to_event('00981A', 'ETF', '2026-10-01', '息', None, False, 'tse')
    assert list(e) == ['code', 'name', 'date', 'kind', 'cash', 'board', 'etf']
    e = exright_calendar.to_event('2330', '台積電', '2026-10-01', '權息', 4, True, 'tse')
    assert list(e) == ['code', 'name', 'date', 'kind', 'cash', 'board', 'stock']


def test_exright_merge_keeps_past_drops_cancelled_and_updates_cash():
    # 台北今天 2026-10-02、75 天回看 → 2026-07-19
    previous = [
        {'code': 'old', 'date': '2026-07-18', 'cash': 1},
        {'code': 'past', 'date': '2026-07-19', 'cash': 2},
        {'code': 'update', 'date': '2026-10-01', 'cash': None},
        {'code': 'cancelled', 'date': '2026-10-02', 'cash': None},
    ]
    fresh = [{'code': 'update', 'date': '2026-10-01', 'cash': 3}, {'code': 'new', 'date': '2026-10-02', 'cash': None}]
    out = exright_calendar.merge_with_history(previous, fresh, '2026-10-02', '2026-07-19')
    assert out == [previous[1], fresh[0], fresh[1]]
    assert exright_calendar.BACK_DAYS == 75  # 與法說會行事曆回看長度一致（stock_map fetch_conference_calendar.mjs）


def test_exright_regression_guard_and_empty_upstream():
    prev = [{'date': '2026-10-10'}] * 40
    with pytest.raises(ValueError):
        exright_calendar.assert_not_regressed(prev, [{'date': '2026-10-10'}] * 10, '2026-10-02')
    exright_calendar.assert_not_regressed(prev, [{'date': '2026-10-10'}] * 20, '2026-10-02')
    with pytest.raises(ValueError):
        exright_calendar.parse([], [])


def test_exright_serialize_one_event_per_line():
    text = exright_calendar.serialize('t', '2026-07-19', '2026-10-02', [{'code': '1', 'cash': 0.39}, {'code': '2', 'cash': 2}])
    assert text == ('{"generatedAt":"t","from":"2026-07-19","to":"2026-10-02","events":[\n'
                    '{"code":"1","cash":0.39},\n{"code":"2","cash":2}\n]}\n')
    assert json.loads(text)['events'][1]['cash'] == 2
