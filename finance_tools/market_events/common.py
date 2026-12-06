"""市場事件共用：輸出位置、讀寫與抓取重試。"""
import json
import time
from pathlib import Path

from finance_tools.utils.http_fetch import get_json

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / 'src/data/market/events'
# stock_map 照這個檔名清單讀取；改名或新增要同步 stock_map scripts/finance/import_market_events.py
STATUS_PATH = OUT_DIR / 'status.json'

HEADERS = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}


def fetch(url, timeout=30):
    """開放資料 JSON；暫時性錯誤重試三次（櫃買偶爾斷線、證交所偶爾回空）。"""
    for attempt in range(3):
        try:
            return get_json(url, headers=HEADERS, timeout=timeout)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(attempt + 1)


def load(path, default):
    """上一版輸出＝累積狀態。檔案不存在回 default；壞檔直接拋錯，不可拿空白覆寫累積。"""
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data, text=None):
    """原子寫入。allow_nan=False：Python 寫得出 NaN，Node 讀不回來。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(text if text is not None else
                   json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False),
                   encoding='utf-8')
    tmp.replace(path)
    print(f'→ {path.name}（{path.stat().st_size / 1024:.1f} KB）')
