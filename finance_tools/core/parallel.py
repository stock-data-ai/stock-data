"""
逐檔查 FinMind 的並行工具——**唯一入口**。

時間幾乎都在等網路回應；SponsorPro 每小時 20,000 次，10 檔一起查不會碰到額度
（2026-12-09 實測 50 檔 7 秒，2,600 檔約 2～3 分鐘；原本一檔一檔約 20 分鐘）。
財報、月營收、三大法人等「全市場一次查」的不需要這個（core/market_fetch.py）。

只有查詢並行：`fn` 只做網路請求、不寫檔；結果照原順序交回主執行緒，寫檔由呼叫端依序做
（財報檔有多支程式在寫，不在這裡開並行寫入）。
"""

from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, Iterator, Optional, Tuple, TypeVar

T = TypeVar("T")
R = TypeVar("R")

#: 同時查幾檔
WORKERS = 10


def map_parallel(fn: Callable[[T], R], items: Iterable[T], workers: int = WORKERS) -> Iterator[Tuple[T, Optional[R], Optional[Exception]]]:
    """`fn(item)` 並行執行，照 `items` 原順序產出 (item, 結果, 例外)。單檔例外不中斷整批。"""
    def run(item):
        try:
            return item, fn(item), None
        except Exception as err:  # 交給呼叫端決定怎麼算失敗
            return item, None, err

    with ThreadPoolExecutor(max_workers=workers) as pool:
        yield from pool.map(run, items)
