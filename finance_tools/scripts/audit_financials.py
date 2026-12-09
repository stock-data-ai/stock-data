#!/usr/bin/env python3
"""
掃全部財報檔，列出不可能與可疑的數字（規則在 finance_tools/core/financial_checks.py）。只讀不改。

    uv run finance_tools/scripts/audit_financials.py                # 台美日韓
    uv run finance_tools/scripts/audit_financials.py --market us jp

有 $GITHUB_STEP_SUMMARY 時另寫一份表格進排程摘要。永遠回 0：這是待確認清單，不是擋發布的關卡。
"""

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from finance_tools.core import financial_checks  # noqa: E402

DIRS = {
    "tw": "company-financials",
    "us": "company-financials-us",
    "jp": "company-financials-jp",
    "kr": "company-financials-kr",
}
#: 摘要每個市場最多列幾筆（全部筆數在 log）
SUMMARY_LIMIT = 40


def scan(market: str, today):
    base = PROJECT_ROOT / "src" / "data" / "layer3" / DIRS[market]
    impossible, suspicious = [], []
    for f in sorted(base.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            suspicious.append({"code": f.stem, "period": "", "field": "file", "message": "檔案讀不回來"})
            continue
        data.setdefault("companyCode", f.stem)
        # sanitize 會改資料：在副本上跑，只拿「會清掉什麼」
        impossible += financial_checks.sanitize(json.loads(json.dumps(data)))
        suspicious += financial_checks.audit(data, today)
    return impossible, suspicious


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--market", nargs="*", choices=sorted(DIRS), default=list(DIRS))
    args = parser.parse_args()
    today = datetime.now(tz=timezone.utc).date()

    lines = ["## 財報數字檢查", "", "| 市場 | 不可能（美日韓寫檔前已清掉） | 可疑（待確認） | 可疑的種類 |", "|---|---|---|---|"]
    details = []
    for market in args.market:
        impossible, suspicious = scan(market, today)
        kinds = Counter(i["message"].split("，")[0].split(" ")[0] for i in suspicious)
        print(f"[{market}] 不可能 {len(impossible)}、可疑 {len(suspicious)}")
        for i in impossible + suspicious:
            print(f"  {market} {i['code']} {i['period']} {i['field']}：{i['message']}")
        lines.append(f"| {market} | {len(impossible)} | {len(suspicious)} | "
                     + "、".join(f"{k} {v}" for k, v in kinds.most_common(4)) + " |")
        for i in (impossible + suspicious)[:SUMMARY_LIMIT]:
            details.append(f"| {market} | {i['code']} | {i['period']} | {i['message']} |")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines + ["", "| 市場 | 代號 | 期別 | 說明 |", "|---|---|---|---|", *details]) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
