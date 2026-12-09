"""
財報數字檢查——**唯一入口**。台股（company-financials）與美日韓（company-financials-{us,jp,kr}）同一套。

兩層：
- `sanitize`：**不可能**的數字寫檔前清空（毛利大於營收、營收是負數），畫面顯示「—」，不放錯的數字。
  目前只有美日韓管線（單一寫入者）在寫檔前呼叫；台股多支程式共寫同一檔，先只列清單。
- `audit`：**可疑**的數字不改，列清單給人看（單季跟全年差太多、四季加總對不上全年、資料停更）。
  `finance_tools/scripts/audit_financials.py` 每週財報排程跑完掃全部檔案，寫進排程摘要。

為什麼集中：2026-12-09 一天內陸續在畫面上發現 PLXS 第 4 季＝全年、IBKR 毛利率 147%、NTAP 108%、
SLDP 負營收——一家一家發現、一家一家補不完。規則寫在這裡，新的異常會自己出現在清單上。
"""

from datetime import date

#: 單季營收跟「該年度平均一季」比，超出這個範圍列為可疑（同 sec_facts.QUARTER_VS_YEAR_RANGE 的精神，
#: 那邊是 SEC 抽取時直接不收；這裡是所有來源寫好之後的總檢查）
QUARTER_VS_YEAR = (0.01, 3.0)
#: 四季加總跟全年差超過這個比例列為可疑
YEAR_SUM_TOLERANCE = 0.05
#: 最新一季季末超過這麼多天沒有新的一季，列為停更
STALE_DAYS = 200


def _rows(data, kind):
    return ((data or {}).get("historical") or {}).get(kind) or []


def sanitize(data) -> list:
    """清掉不可能的數字（就地修改），回傳清了哪些（同 audit 的格式）。"""
    fixed = []
    for kind in ("quarterly", "annual"):
        kept = []
        for r in _rows(data, kind):
            rev, gp = r.get("revenue"), r.get("grossProfit")
            if rev is not None and rev < 0:
                fixed.append(_issue(data, r, "revenue", f"營收是負數（{rev:,.0f}），這一期不收"))
                continue
            if gp is not None and rev and rev > 0 and gp > rev:
                fixed.append(_issue(data, r, "grossProfit", f"毛利 {gp:,.0f} 大於營收 {rev:,.0f}，清空"))
                r["grossProfit"] = None
                r["grossMargin"] = None
            kept.append(r)
        if (data.get("historical") or {}).get(kind) is not None:
            data["historical"][kind] = kept
    return fixed


def audit(data, today: date) -> list:
    """列出可疑的地方，不改資料。"""
    issues = []
    annual = _rows(data, "annual")
    quarterly = _rows(data, "quarterly")
    by_year = {a.get("year"): a for a in annual}
    by_year_q = {}
    for q in quarterly:
        by_year_q.setdefault(q.get("year"), []).append(q)

    # 只跟「四季都在」的年度比：台股當年度的 annual 是年初至今累計（2026 只有 Q1～Q3 加總），
    # 資料第一年也常只有一季——拿來除以 4 會把正常的季判成「全年的 4 倍」（2026-12-09 首次掃台股 1,160 筆全是這種）
    complete = {y for y, qs in by_year_q.items() if {q.get("quarter") for q in qs} == {1, 2, 3, 4}}
    for q in quarterly:
        a = by_year.get(q.get("year")) if q.get("year") in complete else None
        rev, a_rev = q.get("revenue"), (a or {}).get("revenue")
        if rev is not None and a_rev and a_rev > 0:
            ratio = rev / (a_rev / 4)
            lo, hi = QUARTER_VS_YEAR
            if not lo <= ratio <= hi:
                issues.append(_issue(data, q, "revenue", f"單季營收是全年平均一季的 {ratio:.2f} 倍"))

    for year, qs in by_year_q.items():
        a = by_year.get(year)
        revs = [q.get("revenue") for q in qs]
        has_all_four = {q.get("quarter") for q in qs} == {1, 2, 3, 4}
        if a and a.get("revenue") and has_all_four and all(v is not None for v in revs):
            total = sum(revs)
            if abs(total - a["revenue"]) > abs(a["revenue"]) * YEAR_SUM_TOLERANCE:
                issues.append(_issue(data, {"year": year}, "revenue",
                                     f"四季加總 {total:,.0f} 跟全年 {a['revenue']:,.0f} 差 {abs(total / a['revenue'] - 1):.0%}"))

    ends = [q.get("periodEnd") for q in quarterly if q.get("periodEnd")]
    if ends:
        latest = max(ends)
        try:
            days = (today - date.fromisoformat(latest)).days
        except ValueError:
            days = 0
        if days > STALE_DAYS:
            issues.append(_issue(data, {}, "quarterly", f"最新一季季末 {latest}，已 {days} 天沒有新季"))
    return issues


def _issue(data, row, field, message):
    period = f"{row.get('year')}Q{row['quarter']}" if row.get("quarter") else (str(row["year"]) if row.get("year") else "")
    return {"code": (data or {}).get("companyCode"), "period": period, "field": field, "message": message}
