#!/usr/bin/env bash
# 被動式 ETF 持股：週日本機補抓（Mac launchd）。
#
# 為什麼在本機：兆豐官網（megafunds.com.tw）擋 GitHub runner（403），週六「ETF 週更」
# （.github/workflows/etf-holdings-update.yml）一定抓不到；住宅網路連得到。其他投信週六偶爾失敗也在這裡補。
# run_passive_etf.py 只抓還沒到應有日期的，週六已成功的直接跳過，不會重跑。
#
# 觸發：stock_map scripts/cron/local/jobs.sh 的 etf-passive（週日）。
# launcher 已把這份專用 clone 同步到 origin/main，這裡直接在 clone 內工作。
# 這不是唯讀測試：會寫檔、commit、push 到 stock-data main。
#
# 結束碼：0＝全部到應有日期；1＝仍有缺或失敗（launcher 寄信，信裡附 run_passive_etf.py 的摘要）。
# 有缺時已抓到的照樣 commit、push，不因少數幾檔卡住全部。

set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 1

ts() { date '+%Y-%m-%d %H:%M:%S'; }
fail() { echo "[$(ts)] ❌ $1"; exit 1; }

uv sync --quiet --all-extras || fail "uv sync 失敗"

# ── 1. 抓（只抓還沒到應有日期的）────────────────────────────────────
uv run python etf_Crawler/run_passive_etf.py --strict
RC=$?

# ── 2. commit 持股、重建個股反向索引（同 workflow）──────────────────
TODAY=$(uv run --quiet python -c "from finance_tools.core.timezone import taipei_today; print(taipei_today())")
git add src/data/etf/
if git diff --cached --quiet; then
  echo "[$(ts)] 被動式持股沒有變更"
else
  git commit -q -m "被動式 ETF 持股補抓 ${TODAY}（本機排程）" || fail "commit 失敗"
  uv run python etf_Crawler/generate_stock_etf_index.py > /tmp/etf-passive-weekly.index.log 2>&1 \
    || { tail -n 20 /tmp/etf-passive-weekly.index.log; fail "generate_stock_etf_index 失敗"; }
  git add src/data/etf-by-stock/
  git diff --cached --quiet || git commit -q -m "ETF 個股反向索引更新 ${TODAY}（本機排程）" || fail "commit 失敗"
fi

# ── 3. push（與 workflow 相同：rebase -X ours，三次）───────────────
if [ "$(git rev-list --count origin/main..HEAD)" -gt 0 ]; then
  pushed=0
  for i in 1 2 3; do
    if git pull -q --rebase -X ours origin main && git push -q origin HEAD:main; then pushed=1; break; fi
    echo "[$(ts)] push 第 $i 次失敗"; sleep $((i * 5))
  done
  [ "$pushed" = 1 ] || fail "推送失敗三次，被動式持股沒有發布出去"
fi

[ "$RC" = 0 ] || fail "仍有被動式 ETF 沒拿到本週持股（見上方摘要）"
echo "[$(ts)] ✅ 完成：被動式 ETF 持股都已到應有日期"
exit 0
