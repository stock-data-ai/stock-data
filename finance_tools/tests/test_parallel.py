"""逐檔查 FinMind 的並行工具（core/parallel.py）。"""

import threading
import time

from finance_tools.core.parallel import map_parallel


def test_order_kept_and_errors_collected():
    def fn(x):
        if x == 3:
            raise ValueError("bad")
        time.sleep(0.01 * (5 - x))  # 晚開始的先做完，結果仍照原順序
        return x * 10
    out = list(map_parallel(fn, [1, 2, 3, 4]))
    assert [o[0] for o in out] == [1, 2, 3, 4]
    assert [o[1] for o in out] == [10, 20, None, 40]
    assert isinstance(out[2][2], ValueError)


def test_runs_ten_at_a_time():
    active, peak, lock = [0], [0], threading.Lock()

    def fn(_):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
    list(map_parallel(fn, range(30)))
    assert peak[0] == 10
