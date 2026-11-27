#!/usr/bin/env bash
# 复跑本卡证据（t_92a4d069 / v1.2 W1-4）。
#
# 前置：`REPO` 指向 backend/flash-agent-backend；解释器用**主仓 venv**（worktree 里没有
# .venv，用 PYTHONPATH 指向当前 worktree）。PG 全量需要 `FA_TEST_PG_URL`（脚本从
# secret/pg.env 读）。
#
# 用法：
#   bash docs/evidence/v12_w1_4/scripts/replay.sh green       # 新用例绿
#   bash docs/evidence/v12_w1_4/scripts/replay.sh baseline    # 基线 66b2c3f：ImportError（1 error）
#   bash docs/evidence/v12_w1_4/scripts/replay.sh mut1        # 不发审计事件 → 运行时用例红
#   bash docs/evidence/v12_w1_4/scripts/replay.sh mut2        # 不做 call_id 去重 → 重复用例红
#   bash docs/evidence/v12_w1_4/scripts/replay.sh mut3        # URL 不脱敏 → 脱敏用例红
#   bash docs/evidence/v12_w1_4/scripts/replay.sh mut4        # 不注册 TOOL_AUDIT handler → 落库用例红
#   bash docs/evidence/v12_w1_4/scripts/replay.sh mut5        # 不上报 tool_audit 能力 → 能力用例红
#   bash docs/evidence/v12_w1_4/scripts/replay.sh contract    # 契约 + SEC-005 门禁（PG）
#   bash docs/evidence/v12_w1_4/scripts/replay.sh matrix      # PG 全量
#   bash docs/evidence/v12_w1_4/scripts/replay.sh leak        # 凭据扫描
#
# 每个变异都在独立 worktree 里跑，跑完丢弃（不留残留）。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
DEFAULT_PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
PY="${PY:-$DEFAULT_PY}"
BASE="${BASE:-66b2c3f}"
CODE="${CODE:-$(git -C "$REPO" rev-parse HEAD)}"
SECRET_DIR="${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}"
SCRATCH="${SCRATCH:-$(mktemp -d)}"
TESTS=tests/test_v12_w14_tool_audit.py
EV="$SCRATCH/evidence"
mkdir -p "$EV"

run() { PYTHONPATH="$1" "$PY" -m pytest -o addopts="" -p no:cacheprovider "${@:2}"; }

mutate() {  # mutate <worktree> <path> <old> <new>
  "$PY" "$SCRATCH/mutate.py" "$1" "$2" "$3" "$4"
}

cat > "$SCRATCH/mutate.py" <<'PY'
import sys
from pathlib import Path

root, path, old, new = sys.argv[1:5]
target = Path(root) / path
text = target.read_text(encoding="utf-8")
assert old in text, f"变异锚点不存在: {path}: {old!r}"
target.write_text(text.replace(old, new, 1), encoding="utf-8")
PY

fresh_wt() {  # fresh_wt <name> [commit] → 输出 worktree 路径
  local wt="$SCRATCH/$1"
  git -C "$REPO" worktree add --detach --force "$wt" "${2:-$CODE}" >/dev/null
  echo "$wt"
}

case "${1:-green}" in
  green)
    cd "$REPO" && run "$REPO" "$TESTS" -q ;;
  baseline)
    wt="$SCRATCH/wt-base"
    git -C "$REPO" worktree add --detach --force "$wt" "$BASE" >/dev/null
    cp "$REPO/$TESTS" "$wt/tests/"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=line || echo "(预期红：基线没有 shared.protocols.tool_audit → ImportError)"; } ;;
  mut1)
    wt="$(fresh_wt wt-mut1)"
    mutate "$wt" runtime/http_tool.py \
      "        if audit_sink is not None:" \
      "        if False:  # MUTATION-M1: 不发审计事件"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：运行时审计用例)"; } ;;
  mut2)
    wt="$(fresh_wt wt-mut2)"
    mutate "$wt" console/services/tool_audit_service.py \
      "        if _already_recorded(db, runtime_id=runtime_id, tool=tool, call_id=call_id):" \
      "        if False:  # MUTATION-M2: 不做幂等去重"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：去重用例)"; } ;;
  mut3)
    wt="$(fresh_wt wt-mut3)"
    mutate "$wt" shared/protocols/tool_audit.py \
      '        "url": redact_url(_text(raw.get("url"), _STRING_LIMITS["url"])),' \
      '        "url": _text(raw.get("url"), _STRING_LIMITS["url"]),  # MUTATION-M3'
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：脱敏用例)"; } ;;
  mut4)
    wt="$(fresh_wt wt-mut4)"
    mutate "$wt" console/control/handlers.py \
      "    EnvelopeType.TOOL_AUDIT: _handle_tool_audit," \
      "    # MUTATION-M4: 不注册 TOOL_AUDIT"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：落库/查询用例)"; } ;;
  mut5)
    wt="$(fresh_wt wt-mut5)"
    mutate "$wt" runtime/control_client.py \
      "            TOOL_AUDIT_CAPABILITY," \
      "            # MUTATION-M5: 不上报 tool_audit"
    mutate "$wt" runtime/service.py \
      "        if TOOL_AUDIT_CAPABILITY not in base:" \
      "        if False:  # MUTATION-M5"
    cd "$wt" && { run "$wt" "$TESTS" -q --tb=no || echo "(预期红：能力上报用例)"; } ;;
  contract)
    cd "$REPO"
    FA_SECRET_DIR="$SECRET_DIR" JUNIT_DIR="$EV" PYTHON="$PY" PYTHONPATH="$REPO" \
      scripts/test_matrix.sh postgres tests/test_openapi_contract_sync.py \
      tests/test_sec005_audit_before_after.py -q ;;
  matrix)
    cd "$REPO"
    FA_SECRET_DIR="$SECRET_DIR" JUNIT_DIR="$EV" PYTHON="$PY" PYTHONPATH="$REPO" \
      scripts/test_matrix.sh postgres ;;
  leak)
    cd "$REPO" && "$PY" docs/evidence/v12_w1_4/scripts/leak_check.py ;;
  *)
    echo "用法: $0 [green|baseline|mut1|mut2|mut3|mut4|mut5|contract|matrix|leak]" >&2
    exit 2 ;;
esac
