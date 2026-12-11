# /// script
# requires-python = ">=3.9"
# dependencies = [
#   "requests",
#   "beautifulsoup4",
# ]
# ///
"""
fetch_active_etf_yuanta.py

從元大投信官網 (yuantaetfs.com) 爬取主動型 ETF 每日持股明細，
更新 src/data/etf/{code}.json 的 topHoldings 與 holdingsHistory 欄位。
另有被動式入口 fetch_passive()（PASSIVE_ETFS，由 run_passive_etf.py 呼叫，股票＋期貨）。

原理：
  頁面使用 Nuxt SSR，持股資料已嵌入 HTML 的 window.__NUXT__ 中，
  透過 Node.js subprocess 解析後取得 FundWeights.StockWeights 陣列，
  無需模擬「展開」按鈕操作。

支援 ETF：
  主動式 00990A  元大全球AI新經濟主動式ETF基金
  被動式 見 PASSIVE_ETFS

被動式持股日用 PCF.trandate：台股型 predate 與 trandate 相同（2026-12-10 對過 9 檔，
有些 predate 是 null）；海外型 predate 會晚一天。主動式沿用 predate 優先，不動。
期貨在同一份 weightData.FundWeights.FutureWeights：{code, ym, name, weights, qty}，
qty 已帶正負號（反向為負）。現金、保證金在 weightData.Cash，不抓。

用法：
    uv run etf_Crawler/fetch_active_etf_yuanta.py          # 更新全部
    uv run etf_Crawler/fetch_active_etf_yuanta.py 00990A   # 更新指定
"""

import json
import subprocess
import sys
import tempfile
import time
from datetime import date
from etf_utils import create_session, futures_holding, parse_number, write_github_output, write_holdings_update, classify_holding_code
from pathlib import Path
from typing import Optional

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print("缺少依賴，請先執行：uv add requests beautifulsoup4")
    sys.exit(1)

REPO_ROOT = Path(__file__).parent.parent
ETF_DATA_DIR = REPO_ROOT / "src/data/etf"

BASE_URL = "https://www.yuantaetfs.com/product/detail/{code}/ratio"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

# 元大投信主動型 ETF 清單
YUANTA_ACTIVE_ETFS = [
    "00990A",  # 元大全球AI新經濟主動式ETF基金
]

# Node.js 腳本：解析 window.__NUXT__ 並輸出 JSON
_NODE_SCRIPT = r"""
const vm = require('vm');
const fs = require('fs');
const data = fs.readFileSync(process.argv[2], 'utf8');

const code = 'var window = {}; ' + data + '; module.exports = window.__NUXT__;';
const ctx = vm.createContext({ module: { exports: {} }, exports: {} });

try {
  new vm.Script(code).runInContext(ctx);
} catch (e) {
  process.stderr.write('eval error: ' + e.message + '\n');
  process.exit(1);
}

const nuxt = ctx.module.exports;
if (!nuxt || !nuxt.data) {
  process.stderr.write('no nuxt.data\n');
  process.exit(1);
}

// Find weightData in data array
let wd = null;
for (const item of nuxt.data) {
  if (item && item.weightData) { wd = item.weightData; break; }
}
if (!wd) {
  process.stderr.write('weightData not found\n');
  process.exit(1);
}

const trandate = (wd.PCF && wd.PCF.predate) || (wd.PCF && wd.PCF.trandate) || '';
const fw = wd.FundWeights || {};
const sw = fw.StockWeights || [];

// pcfTrandate／etfs／futures 只給被動式（fetch_passive）用
process.stdout.write(JSON.stringify({
  trandate,
  stocks: sw,
  pcfTrandate: (wd.PCF && wd.PCF.trandate) || '',
  etfs: fw.ETFWeights || [],
  futures: fw.FutureWeights || [],
}));
"""

session = create_session()


def _find_node() -> Optional[str]:
    """找可用的 node 執行檔。"""
    for candidate in ["node", "/opt/homebrew/bin/node", "/usr/local/bin/node"]:
        try:
            result = subprocess.run(
                [candidate, "--version"], capture_output=True, timeout=5
            )
            if result.returncode == 0:
                return candidate
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return None


def _parse_nuxt_via_node(nuxt_js: str, node_bin: str) -> Optional[dict]:
    """用 Node.js 解析 window.__NUXT__ 字串，回傳 {trandate, stocks}。"""
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".js", delete=False, encoding="utf-8"
    ) as f:
        f.write(_NODE_SCRIPT)
        script_path = f.name

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False, encoding="utf-8"
    ) as df:
        df.write(nuxt_js)
        data_path = df.name

    try:
        result = subprocess.run(
            [node_bin, script_path, data_path],
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
        )
        if result.returncode != 0:
            print(f"  [WARN] Node.js 解析錯誤: {result.stderr[:200]}")
            return None
        return json.loads(result.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        print(f"  [WARN] Node.js 執行失敗: {e}")
        return None
    finally:
        Path(script_path).unlink(missing_ok=True)
        Path(data_path).unlink(missing_ok=True)


def _parse_trandate(trandate: str) -> Optional[str]:
    """將 '20260408' 轉為 '2026-04-08'。"""
    if len(trandate) == 8 and trandate.isdigit():
        return f"{trandate[:4]}-{trandate[4:6]}-{trandate[6:8]}"
    return None


def _stock_entries(stocks: list) -> list:
    """weightData 的 StockWeights（或 ETFWeights）列 → holdings；權重四捨五入後 ≤ 0 的不放。"""
    holdings = []
    for s in stocks:
        code_raw = str(s.get("code", "")).strip()
        name = str(s.get("name", "")).strip()
        weight = s.get("weights")
        qty = s.get("qty")

        if weight is None:
            continue
        try:
            weight = round(float(weight), 2)
        except (ValueError, TypeError):
            continue
        if weight <= 0:
            continue

        entry: dict = {
            "name": name,
            "weight": weight,
            "shares": int(qty) if qty is not None else None,
        }

        tw_code, foreign_code = classify_holding_code(code_raw, entry["name"])
        if tw_code:
            entry["code"] = tw_code
        elif foreign_code:
            entry["foreignCode"] = foreign_code

        holdings.append(entry)
    return holdings


def _fetch_parsed(etf_code: str, node_bin: str) -> Optional[dict]:
    """抓 ratio 頁並解析 window.__NUXT__；有股票持股才回傳（失敗重試 3 次），否則 None。"""
    url = BASE_URL.format(code=etf_code)
    print(f"  抓取 {url}")

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=45)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            nuxt_js = None
            for script in soup.find_all("script"):
                text = script.string or ""
                if "window.__NUXT__" in text:
                    nuxt_js = text.strip()
                    break

            if not nuxt_js:
                print(f"  [WARN] 找不到 window.__NUXT__ 資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return None

            parsed = _parse_nuxt_via_node(nuxt_js, node_bin)
            if not parsed:
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return None

            if not parsed.get("stocks", []):
                print(f"  [WARN] 無持股資料（第 {attempt}/{max_attempts} 次）")
                if attempt < max_attempts:
                    time.sleep(attempt * 10)
                    continue
                return None

            return parsed

        except Exception as e:
            print(f"  [ERROR] 抓取失敗: {e}（第 {attempt}/{max_attempts} 次）")
            if attempt < max_attempts:
                time.sleep(attempt * 10)

    return None


def fetch_holdings(etf_code: str, node_bin: str) -> tuple:
    """
    回傳 (holdings, tran_date_str)
    holdings: [{"name": ..., "weight": ..., "code": ..., "shares": ...}, ...]
    tran_date_str: "2026-04-08" 或 None
    """
    parsed = _fetch_parsed(etf_code, node_bin)
    if not parsed:
        return [], None
    return _stock_entries(parsed.get("stocks", [])), _parse_trandate(parsed.get("trandate", ""))


# ─── 被動式 ────────────────────────────────────────────────────────────────────
# 被動式 ETF（run_passive_etf.py 使用）：代號 → 官網編號（網址直接帶代號）
PASSIVE_ETFS = {
    "0050": "0050",      # 元大台灣50
    "0051": "0051",      # 元大中型100
    "0053": "0053",      # 元大電子
    "0055": "0055",      # 元大MSCI金融
    "0056": "0056",      # 元大高股息
    "006203": "006203",  # 元大MSCI台灣
    "00713": "00713",    # 元大台灣高息低波
    "00850": "00850",    # 元大臺灣ESG永續
    "00940": "00940",    # 元大台灣價值高息
}


def _futures_entries(etf_code: str, futures: list) -> list:
    """FutureWeights → holdings：foreignCode＝契約年月＋商品代碼（202612TX），組法見 futures_holding。"""
    holdings = []
    for f in futures:
        h = futures_holding(etf_code, f.get("name"), parse_number(f.get("weights")), parse_number(f.get("qty")),
                            f"{str(f.get('ym') or '').strip()}{str(f.get('code') or '').strip()}")
        if h:
            holdings.append(h)
    return holdings


def fetch_passive(etf_code: str) -> tuple:
    """被動式：回傳 (holdings, 持股日 YYYY-MM-DD)；抓不到回 ([], None)。"""
    node_bin = _find_node()
    if not node_bin:
        print("  [ERROR] 找不到 node，請先安裝 Node.js")
        return [], None
    parsed = _fetch_parsed(PASSIVE_ETFS[etf_code], node_bin)
    if not parsed:
        return [], None
    holdings = _stock_entries(parsed.get("stocks", []) + parsed.get("etfs", []))
    holdings += _futures_entries(etf_code, parsed.get("futures", []))
    holdings.sort(key=lambda h: h["weight"], reverse=True)
    return holdings, _parse_trandate(parsed.get("pcfTrandate") or parsed.get("trandate", ""))

def update_etf_json(etf_code: str, holdings: list, tran_date: Optional[str]) -> bool:
    return write_holdings_update(
        ETF_DATA_DIR / f"{etf_code}.json",
        etf_code, holdings, tran_date,
        has_foreign_code=True,
    )



def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(YUANTA_ACTIVE_ETFS)
    unknown = [t for t in targets if t not in YUANTA_ACTIVE_ETFS]
    if unknown:
        print(f"[ERROR] 不支援的 ETF：{', '.join(unknown)}")
        print(f"支援清單：{', '.join(YUANTA_ACTIVE_ETFS)}")
        sys.exit(1)

    node_bin = _find_node()
    if not node_bin:
        print("[ERROR] 找不到 node，請先安裝 Node.js")
        sys.exit(1)
    print(f"使用 Node.js: {node_bin}")

    success, failed, unchanged = 0, [], 0
    results: dict = {}

    for i, etf_code in enumerate(targets):
        print(f"\n[{i+1}/{len(targets)}] {etf_code}")

        holdings, tran_date = fetch_holdings(etf_code, node_bin)
        if holdings:
            result = update_etf_json(etf_code, holdings, tran_date)
            if result is True:
                success += 1
                results[etf_code] = ("updated", tran_date or "")
            elif result == "unchanged":
                unchanged += 1
                results[etf_code] = ("unchanged", tran_date or "")
            else:
                failed.append(etf_code)
                results[etf_code] = ("failed", "")
        else:
            failed.append(etf_code)
            results[etf_code] = ("failed", "")

        if i < len(targets) - 1:
            time.sleep(1)

    write_github_output(results)
    print(f"\n元大投信主動 ETF 更新完成 — 已更新: {success}，無變化: {unchanged}，失敗: {len(failed)}/{len(targets)}")
    if failed:
        print(f"失敗: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
