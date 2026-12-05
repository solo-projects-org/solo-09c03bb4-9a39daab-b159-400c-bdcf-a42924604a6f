#!/usr/bin/env bash
# 端到端试跑：漏导（缺日不给差额）、重导（同批重复 / 新旧批次混填 / 旧批入账补扣）、
# 发布退回（台账变更后旧基线提交被拒，已发批次照常下载）。
#
# 用法：
#   bash scripts/trial_http.sh                 # 用 .venv 与 data/trial.db，端口 8099
#   PYTHON=/path/to/python PORT=8099 DATABASE_PATH=/tmp/t.db bash scripts/trial_http.sh
#
# 脚本会：重建演示库（app.seed --force）-> 后台启动 gunicorn -> curl 跑全部场景 -> 关闭服务。
# 退出码非 0 表示有断言失败。

set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON:-$ROOT/.venv/bin/python}"
if [ ! -x "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3)"
fi
GUNICORN_BIN="$PYTHON_BIN -m gunicorn"
PORT="${PORT:-8099}"
DB_PATH="${DATABASE_PATH:-$ROOT/data/trial.db}"
BASE="http://127.0.0.1:${PORT}"
ACCESS_LOG="$ROOT/data/trial.access.log"
ERROR_LOG="$ROOT/data/trial.error.log"
WORK="$(mktemp -d)"
FAILS=0
PASSES=0
SERVER_PID=""

mkdir -p "$ROOT/data"

log() { printf '\n========== %s ==========\n' "$*"; }
pass() { printf 'PASS  %s\n' "$1"; PASSES=$((PASSES + 1)); }
fail() { printf 'FAIL  %s\n        期望包含: %s\n' "$1" "$2"; FAILS=$((FAILS + 1)); }

assert_contains() { # name needle file
  if grep -qF -- "$2" "$3"; then pass "$1"; else fail "$1" "$2"; fi
}

assert_code() { # name expected actual
  if [ "$3" = "$2" ]; then pass "$1 (HTTP $2)"; else
    printf 'FAIL  %s: 期望 HTTP %s，实际 HTTP %s\n' "$1" "$2" "$3"
    FAILS=$((FAILS + 1))
  fi
}

location_of() { grep -i '^location:' "$1" | tr -d '\r' | awk '{print $2}'; }

extract_base_version() { # html file -> hidden base_version
  grep -oE 'name="base_version" value="[0-9]+"' "$1" \
    | head -1 | sed -E 's/.*value="([0-9]+)".*/\1/'
}

post_recon() { # start end refs outprefix -> prints http code
  local start="$1" end="$2" refs="$3" prefix="$4"
  curl -sS -o "$WORK/$prefix.body" -D "$WORK/$prefix.hdr" -w '%{http_code}' \
    -X POST "$BASE/reconcile" \
    --data-urlencode "start_date=$start" \
    --data-urlencode "end_date=$end" \
    --data-urlencode "batch_refs=$refs"
}

cleanup() {
  if [ -n "$SERVER_PID" ] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill -TERM "$SERVER_PID" 2>/dev/null || true
    "$PYTHON_BIN" -c 'import time; time.sleep(1)' 2>/dev/null || true
    kill -KILL "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT INT TERM

export DATABASE_PATH="$DB_PATH"
export PORT

LATEST_REFS=$'D20250601-001\nD20250602-001\nD20250603-002\nD20250604-001\nD20250605-001\nD20250606-001\nD20250607-001\nD20250608-001\nD20250609-001'
BOTH_REFS=$'D20250601-001\nD20250602-001\nD20250603-001\nD20250603-002\nD20250604-001\nD20250605-001\nD20250606-001\nD20250607-001\nD20250608-001\nD20250609-001'
OLD_REFS=$'D20250601-001\nD20250602-001\nD20250603-001\nD20250604-001\nD20250605-001\nD20250606-001\nD20250607-001\nD20250608-001\nD20250609-001'

log "1. 重建演示数据库（种子：样例台账 + 6/1~6/9 日批 + 6/3 第二版）"
rm -f "$DB_PATH" "$DB_PATH-wal" "$DB_PATH-shm"
"$PYTHON_BIN" -m app.seed --force

log "2. 启动 gunicorn（$BASE，DATABASE_PATH=$DB_PATH）"
# 前台进程放到脚本后台，$! 即 gunicorn master，trap 负责回收。
# shellcheck disable=SC2086
$GUNICORN_BIN "app.web:create_app()" \
  --bind "127.0.0.1:${PORT}" --workers 1 --threads 4 --timeout 60 \
  --access-logfile "$ACCESS_LOG" --error-logfile "$ERROR_LOG" \
  >"$WORK/gunicorn.stdout" 2>&1 &
SERVER_PID=$!
echo "gunicorn 后台 pid=$SERVER_PID"
"$PYTHON_BIN" - <<'PYWAIT'
import sys, time, urllib.request, os
port = os.environ.get("PORT", "8099")
url = f"http://127.0.0.1:{port}/healthz"
ok = False
for _ in range(80):
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            if r.status == 200:
                ok = True
                break
    except Exception:
        time.sleep(0.5)
sys.exit(0 if ok else 1)
PYWAIT
if [ $? -ne 0 ]; then
  echo "服务器未就绪，错误日志末尾："
  tail -30 "$ERROR_LOG" 2>/dev/null || true
  exit 2
fi
echo "服务器已就绪"

# ---------------------------------------------------------------- 页面/下载
log "3. 页面与旧批原明细下载"
code=$(curl -sS -o "$WORK/batches.html" -w '%{http_code}' "$BASE/batches")
assert_code "日批总览页" 200 "$code"
assert_contains "总览列出 6/3 新版批号" "D20250603-002" "$WORK/batches.html"
assert_contains "总览标记当日最新" "当日最新" "$WORK/batches.html"

code=$(curl -sS -o "$WORK/b1.csv" -w '%{http_code}' "$BASE/download/batch/D20250603-001.csv")
assert_code "旧批 D20250603-001 CSV 下载" 200 "$code"
assert_contains "旧批 A1a 仍为更正前 720 分钟/86,400" "A1a,120,720,86400" "$WORK/b1.csv"
assert_contains "旧批 B2b1 全天 1440/64,800" "B2b1,45,1440,64800" "$WORK/b1.csv"

code=$(curl -sS -o "$WORK/b2.csv" -w '%{http_code}' "$BASE/download/batch/D20250603-002.csv")
assert_code "新版 D20250603-002 CSV 下载" 200 "$code"
assert_contains "新版 A1a 为更正后 1440 分钟/172,800" "A1a,120,1440,172800" "$WORK/b2.csv"

# ---------------------------------------------------------------- 漏导
log "4. 漏导试跑：对账范围 2025-06-01~06-10（06-10 未发布）"
code=$(post_recon "2025-06-01" "2025-06-10" "$LATEST_REFS" "missing")
assert_code "缺日对账提交重定向" 302 "$code"
MISSING_LOC="$(location_of "$WORK/missing.hdr")"
echo "  -> $MISSING_LOC"
curl -sS -o "$WORK/recon_missing.html" "$BASE$MISSING_LOC"
assert_contains "结果页列出缺日 2025-06-10" "2025-06-10" "$WORK/recon_missing.html"
assert_contains "结果页声明暂不给出差额" "暂不给出差额" "$WORK/recon_missing.html"
if grep -q "按末端应补扣户·分钟" "$WORK/recon_missing.html"; then
  fail "缺日时不应渲染差额表" "差额表不应出现"
else
  pass "缺日时不输出差额表"
fi

# ---------------------------------------------------------------- 重导 A
log "5. 重导试跑 A：同一新版批号入账两次（重复填写）"
DUP_REFS="${LATEST_REFS}"$'\nD20250603-002'
code=$(post_recon "2025-06-01" "2025-06-09" "$DUP_REFS" "dup")
assert_code "重复入账对账提交" 302 "$code"
curl -sS -o "$WORK/r2.html" "$BASE$(location_of "$WORK/dup.hdr")"
assert_contains "重复批次诊断（D20250603-002 填写 2 次）" "D20250603-002</a> 填写 2 次" "$WORK/r2.html"
assert_contains "差额合计 -561,600（多入一整版）" "-561,600" "$WORK/r2.html"
assert_contains "A1a 行差额 -172,800" "-172,800" "$WORK/r2.html"

# ---------------------------------------------------------------- 重导 B
log "6. 重导试跑 B：同一天新旧两批都入账"
code=$(post_recon "2025-06-01" "2025-06-09" "$BOTH_REFS" "both")
assert_code "新旧混填对账提交" 302 "$code"
curl -sS -o "$WORK/r3.html" "$BASE$(location_of "$WORK/both.hdr")"
assert_contains "非最新批次提示" "使用了非当日最新批次" "$WORK/r3.html"
assert_contains "旧批 D20250603-001 被标记" "D20250603-001" "$WORK/r3.html"
assert_contains "差额合计 -417,600（等于旧版整批）" "-417,600" "$WORK/r3.html"

# ---------------------------------------------------------------- 重导 C
log "7. 重导试跑 C：账上只入旧批、最新为新版（应补扣）"
code=$(post_recon "2025-06-01" "2025-06-09" "$OLD_REFS" "old")
assert_code "旧批入账对账提交" 302 "$code"
curl -sS -o "$WORK/r4.html" "$BASE$(location_of "$WORK/old.hdr")"
assert_contains "应补扣合计 +144,000" "+144,000" "$WORK/r4.html"
assert_contains "A1a 应补扣 +86,400" "+86,400" "$WORK/r4.html"
assert_contains "A1b 应补扣 +57,600" "+57,600" "$WORK/r4.html"

# ---------------------------------------------------------------- 对照
log "8. 对照：各日最新批号各入一次 -> 零差额"
code=$(post_recon "2025-06-01" "2025-06-09" "$LATEST_REFS" "clean")
assert_code "精确对账提交" 302 "$code"
curl -sS -o "$WORK/r5.html" "$BASE$(location_of "$WORK/clean.hdr")"
ZERO_CELLS=$(grep -c 'diff-zero' "$WORK/r5.html" || true)
if [ "$ZERO_CELLS" -ge 10 ]; then
  pass "零差额行/合计样式齐全（diff-zero ×$ZERO_CELLS）"
else
  fail "零差额结果" "至少 10 个 diff-zero 单元格，实际 $ZERO_CELLS"
fi

# ---------------------------------------------------------------- 发布退回
log "9. 发布退回试跑：取 6/10 基线 -> 台账变更 -> 旧基线提交被拒 -> 新基线重发"
code=$(curl -sS -o "$WORK/day10.html" -w '%{http_code}' "$BASE/days/2025-06-10")
assert_code "6/10 发布工作台" 200 "$code"
BASE_V="$(extract_base_version "$WORK/day10.html")"
echo "  工作台隐藏基线版本 = v${BASE_V}（种子修订后应为 2）"
if [ "$BASE_V" = "2" ]; then pass "发布页基线为台账 v2"; else fail "发布页基线版本" "2（实际 ${BASE_V}）"; fi

# 台账变更：撤回 6/10 当天的根节点单 O-2606（v2 -> v3）
code=$(curl -sS -o "$WORK/withdraw.html" -w '%{http_code}' -X POST \
  "$BASE/outage/O-2606/withdraw" --data-urlencode "note=trial: 发布退回演练")
assert_code "撤回 O-2606 使台账升至 v3" 302 "$code"

# 用旧基线 v2 提交发布 -> 应 400 退回
code=$(curl -sS -o "$WORK/publish_stale.html" -w '%{http_code}' -X POST \
  "$BASE/days/2025-06-10/publish" \
  --data-urlencode "base_version=${BASE_V}" --data-urlencode "note=stale")
assert_code "旧基线发布被退回 HTTP 400" 400 "$code"
assert_contains "退回提示：台账已变更" "台账已变更" "$WORK/publish_stale.html"
assert_contains "退回提示：本次发布已退回" "本次发布已退回" "$WORK/publish_stale.html"
assert_contains "退回页展示当前版本 v3" "当前已提交台账为 v3" "$WORK/publish_stale.html"

# 被退回的发布不得产生批次
code=$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/batches/D20250610-001")
assert_code "被退回后 D20250610-001 不存在（404）" 404 "$code"

# 已发批次照常供数（不受台账变更影响）
code=$(curl -sS -o "$WORK/b1_after.csv" -w '%{http_code}' \
  "$BASE/download/batch/D20250603-001.csv")
assert_code "台账变更后旧批 CSV 仍可下载" 200 "$code"
assert_contains "旧批内容未受台账变更影响" "A1a,120,720,86400" "$WORK/b1_after.csv"
code=$(curl -sS -o "$WORK/b1page.html" -w '%{http_code}' "$BASE/batches/D20250603-001")
assert_code "旧批详情页照常 200" 200 "$code"

# 刷新工作台取新基线 v3，重新发布成功
curl -sS -o "$WORK/day10_fresh.html" "$BASE/days/2025-06-10"
FRESH_V="$(extract_base_version "$WORK/day10_fresh.html")"
echo "  刷新后基线版本 = v${FRESH_V}（应为 3）"
if [ "$FRESH_V" = "3" ]; then pass "刷新后基线为台账 v3"; else fail "刷新后基线版本" "3（实际 ${FRESH_V}）"; fi

code=$(curl -sS -o "$WORK/pub_ok.body" -D "$WORK/pub_ok.hdr" -w '%{http_code}' -X POST \
  "$BASE/days/2025-06-10/publish" \
  --data-urlencode "base_version=${FRESH_V}" \
  --data-urlencode "note=trial: 台账变更后重新发布")
assert_code "新基线发布成功重定向" 302 "$code"
assert_contains "成功重定向到 D20250610-001" "D20250610-001" "$WORK/pub_ok.hdr"
code=$(curl -sS -o "$WORK/b10.csv" -w '%{http_code}' "$BASE/download/batch/D20250610-001.csv")
assert_code "新批 D20250610-001 CSV" 200 "$code"
# 撤回根单后：C1（仅受 O-2606 影响）当天 0 分钟；B1/B2 分支仍被 O-2605/O-2601 全天覆盖
assert_contains "新批反映新台账：C1 为 0 分钟" "C1,150,0,0" "$WORK/b10.csv"
assert_contains "新批保留 B1a 全天 1440/489,600" "B1a,340,1440,489600" "$WORK/b10.csv"

log "试跑汇总"
echo "PASS=${PASSES}  FAIL=${FAILS}"
if [ "$FAILS" -ne 0 ]; then
  echo "有断言失败，gunicorn 错误日志尾部："
  tail -40 "$ERROR_LOG" 2>/dev/null || true
  exit 1
fi
echo "全部端到端断言通过。"
exit 0
