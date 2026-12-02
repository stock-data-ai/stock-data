"""台股市場事件：內部人申報轉讓、經營權異動、暫停交易與股東會、停券回補、除權息預告。

2026-12 起由 stock-data 抓取與累積（原本在 stock_map 的 scripts/finance、scripts/market）。
stock_map 每班從本 repo 讀 `src/data/market/events/` 的結果，補上只能在私有端算的欄位
（停券的回補天數要用它的收盤歷史）後發布到 `/live`，網站與 App 讀的檔名與格式不變。

    uv run finance_tools/cli.py update-market-events            # 依台北時間決定早班／晚班
    uv run finance_tools/cli.py update-market-events --dry-run  # 只印不寫

每份輸出的累積狀態就是輸出檔本身（下一班讀上一版再合併），所以**輸出檔不可刪**：
內部人申報、停券的端點只回最新一天，刪掉就補不回來。
"""
