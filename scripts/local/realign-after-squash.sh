#!/bin/sh
# 每月壓縮 git 歷史（cleanup-workflow-runs.yml 的 squash-history）之後，把手動開發用的 clone 自動對齊遠端。
#
#   sh scripts/local/realign-after-squash.sh [repo 目錄]
#
# 由兩邊的 pre-push 呼叫（stock-data 自己的、stock_map 的——它的測試讀並列的 ../stock-data）。
# 排程用的專用 clone 每次執行前就強制對齊，不需要這支。
#
# 只在「確定不會弄丟東西」時才動：
#   - 目前在 main、已追蹤的檔案沒有改到一半；
#   - 本機的 commit 都已經在壓縮前的遠端裡，或內容已經和遠端最新版相同（例如另外疊在新歷史上推過的）。
# 動之前先把原本的 main 存成 backup/pre-squash-{日期}。不安全時只印出原因與手動指令，什麼都不改。
#
# 結束碼：0＝不需要或沒動；10＝已對齊；11＝需要手動處理（沒動）。

REPO="${1:-$(git rev-parse --show-toplevel 2>/dev/null)}"
[ -n "$REPO" ] && [ -d "$REPO/.git" ] || exit 0
g() { git -C "$REPO" -c core.quotePath=false "$@"; }  # 中文檔名不加引號，否則下面比對內容會拿到空值

[ "$(g symbolic-ref --quiet --short HEAD 2>/dev/null)" = "main" ] || exit 0
g fetch --quiet origin main 2>/dev/null || exit 0   # 離線：下次再說
REMOTE=$(g rev-parse FETCH_HEAD) || exit 0
g merge-base HEAD "$REMOTE" >/dev/null 2>&1 && exit 0  # 還接得上：沒有壓縮過，不用處理

manual() {
  echo "⚠️  stock-data（${REPO}）在網路上整理過歷史，你電腦上這份已經接不上。${1}"
  echo "   確認沒有要保留的東西後，手動執行："
  echo "   cd \"$REPO\" && git branch backup/pre-squash-$(date +%Y%m%d) && git reset --hard origin/main"
  exit 11
}

[ -z "$(g status --porcelain --untracked-files=no)" ] || manual "有改到一半、還沒 commit 的檔案，沒有自動更新。"

# 壓縮 commit 的訊息寫著壓縮前的 tip
OLDTIP=$(g log --format=%s "$REMOTE" | grep -o '壓縮前 tip [0-9a-f]\{40\}' | head -1 | sed 's/.* //')
[ -n "$OLDTIP" ] || manual "找不到壓縮前的版本，無法確認本機的 commit 都推上去了。"
g cat-file -e "${OLDTIP}^{commit}" 2>/dev/null || g fetch --quiet origin "$OLDTIP" 2>/dev/null
g cat-file -e "${OLDTIP}^{commit}" 2>/dev/null || manual "抓不到壓縮前的版本，無法確認本機的 commit 都推上去了。"

# 壓縮前沒推上去的 commit：改到的每個檔，現在的內容都要和遠端最新版一樣（另外推過了）才算安全
UNPUSHED=$(g rev-list HEAD --not "$OLDTIP" | while read -r c; do g diff-tree --no-commit-id --name-only -r "$c"; done | sort -u |
  while IFS= read -r f; do
    a=$(g rev-parse --quiet --verify "HEAD:$f" 2>/dev/null)
    b=$(g rev-parse --quiet --verify "$REMOTE:$f" 2>/dev/null)
    [ "$a" = "$b" ] || { echo "$f"; break; }
  done)
[ -z "$UNPUSHED" ] || manual "有還沒推上去的改動（${UNPUSHED}），沒有自動更新。"

# reset --hard 會直接蓋掉和遠端同名的未追蹤檔：有的話不動
CLASH=$(g ls-files --others | sort > "$REPO/.git/realign-untracked.tmp"
  g ls-tree -r --name-only "$REMOTE" | sort | comm -12 - "$REPO/.git/realign-untracked.tmp" | head -1
  rm -f "$REPO/.git/realign-untracked.tmp")
[ -z "$CLASH" ] || manual "有未追蹤的檔案會被蓋掉（${CLASH}），沒有自動更新。"

BACKUP="backup/pre-squash-$(date +%Y%m%d)"
g rev-parse --quiet --verify "refs/heads/$BACKUP" >/dev/null && BACKUP="$BACKUP-$(date +%H%M%S)"
g branch "$BACKUP" HEAD || manual "建立備份分支失敗。"
g reset --quiet --hard "$REMOTE" || manual "更新失敗（備份在 ${BACKUP}）。"
echo "✅ stock-data 已自動更新成網路最新版（原本的版本備份在 ${BACKUP}）"
exit 10
