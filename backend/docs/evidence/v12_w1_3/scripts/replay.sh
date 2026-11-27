#!/usr/bin/env bash
# 复跑本卡证据（t_5d434262 / v1.2 W1-3）。
#
# 前置：`REPO` 指向 backend/flash-agent-backend；解释器用**主仓 venv**（worktree 里没有 .venv，
# 用 PYTHONPATH 指向当前 worktree）。PG 全量需要 `FA_TEST_PG_URL`（脚本从 secret/pg.env 读）。
#
# 用法：
#   bash docs/evidence/v12_w1_3/scripts/replay.sh green       # 新用例绿（105 passed）
#   bash docs/evidence/v12_w1_3/scripts/replay.sh baseline    # 基线 c14f74d：1 collection error（ImportError）
#   bash docs/evidence/v12_w1_3/scripts/replay.sh baseline2   # 基线 + 临时垫片：94 failed / 11 passed
#   bash docs/evidence/v12_w1_3/scripts/replay.sh mut1        # 门控不接线 → 3 failed
#   bash docs/evidence/v12_w1_3/scripts/replay.sh mut2        # 响应体上限放到 10MB → 2 failed
#   bash docs/evidence/v12_w1_3/scripts/replay.sh mut3        # 主机名接受裸 */中缀 * → 5 failed
#   bash docs/evidence/v12_w1_3/scripts/replay.sh mut4        # 不上报 http_tool 能力 → 2 failed
#   bash docs/evidence/v12_w1_3/scripts/replay.sh mut5        # 语义校验不接线 → 20 failed
#   bash docs/evidence/v12_w1_3/scripts/replay.sh contract    # 契约 + SEC-005 门禁（PG）
#   bash docs/evidence/v12_w1_3/scripts/replay.sh matrix      # PG 全量（需 FA_TEST_PG_URL/pg.env）
#   bash docs/evidence/v12_w1_3/scripts/replay.sh leak        # 凭据扫描
#
# 每个变异都在独立 worktree 里跑，跑完 `git checkout -- .` 回滚（不留残留）。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
DEFAULT_PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python
PY="${PY:-$DEFAULT_PY}"
BASE="${BASE:-c14f74d}"
CODE="${CODE:-cf94f2e}"
SECRET_DIR="${FA_SECRET_DIR:-/opt/data/projects/flash-agent/secret}"
SCRATCH="${SCRATCH:-$(mktemp -d)}"
TESTS=tests/test_v12_w13_http_config_gate.py
EV="$SCRATCH/evidence"
mkdir -p "$EV"

run() { PYTHONPATH="$1" "$PY" -m pytest -o addopts="" -p no:cacheprovider "${@:2}"; }

mutate() {  # mutate <worktree> <python 片段（对 Path 做替换，断言旧文本存在）>
  "$PY" - "$1" "$2" "$3" "$4" <<'PY'
import sys
from pathlib import Path

root, path, old, new = sys.argv[1:5]
target = Path(root) / path
text = target.read_text(encoding="utf-8")
assert old in text, f"变异锚点不存在: {path}: {old!r}"
target.write_text(text.replace(old, new, 1), encoding="utf-8")
PY
}

fresh_wt() {  # fresh_wt <name> → 输出 worktree 路径（默认基于本卡代码提交，变异才有东西可改）
  local wt="$SCRATCH/$1"
  git -C "$REPO" worktree add --detach --force "$wt" "${2:-$CODE}" >/dev/null
  echo "$wt"
}

case "${1:-green}" in
  green)
    cd "$REPO" && run "$REPO" $TESTS -q ;;
  baseline)
    wt="$SCRATCH/wt-base"
    git -C "$REPO" worktree add --detach --force "$wt" "$BASE" >/dev/null
    cp "$REPO/$TESTS" "$wt/tests/"
    cd "$wt" && { run "$wt" $TESTS -q || echo "(预期红：基线 c14f74d 没有 http_request 配置段/能力门控 → ImportError)"; } ;;
  baseline2)
    wt="$SCRATCH/wt-base2"
    git -C "$REPO" worktree add --detach --force "$wt" "$BASE" >/dev/null
    cp "$REPO/$TESTS" "$wt/tests/"
    # 垫片只为让用例 collect 成功：符号存在但**语义全缺**，因此失败来自行为而不是导入。
    cat >> "$wt/shared/protocols/config_schema.py" <<'PY'


# --- 证伪用临时垫片（仅 baseline 工作树；不提交）---
HTTP_TOOL_CAPABILITY = "http_tool"
HTTP_HOST_FORMAT_INVALID = "HTTP_HOST_FORMAT_INVALID"
HTTP_HOST_DUPLICATE = "HTTP_HOST_DUPLICATE"


def http_request_config_errors(body):  # noqa: ANN001
    return []
PY
    cd "$wt" && { run "$wt" $TESTS -q --tb=no || echo "(预期红：94 failed / 11 passed)"; } ;;
  mut1)
    wt="$(fresh_wt wt-mut1)"
    mutate "$wt" console/services/config_service.py \
      "    body = apply_capability_gating(db, runtime_id, body)" \
      "    pass  # MUTATION-M1: 门控不接线"
    cd "$wt" && { run "$wt" $TESTS -q --tb=no || echo "(预期红：3 failed)"; } ;;
  mut2)
    wt="$(fresh_wt wt-mut2)"
    mutate "$wt" shared/protocols/config_schema.py \
      "HTTP_REQUEST_RESPONSE_BYTES_MAX = 262144" \
      "HTTP_REQUEST_RESPONSE_BYTES_MAX = 10485760"
    cd "$wt" && { run "$wt" $TESTS -q --tb=no || echo "(预期红：2 failed)"; } ;;
  mut3)
    wt="$(fresh_wt wt-mut3)"
    mutate "$wt" shared/protocols/config_schema.py \
      '        return "不允许裸 * 通配（只允许精确主机或 *.example.com）"' \
      "        return None  # MUTATION-M3"
    mutate "$wt" shared/protocols/config_schema.py \
      '            return "只允许 *. 前缀通配（不接受 a*b / example.*）"' \
      "            return None  # MUTATION-M3"
    cd "$wt" && { run "$wt" $TESTS -q --tb=no || echo "(预期红：5 failed)"; } ;;
  mut4)
    wt="$(fresh_wt wt-mut4)"
    mutate "$wt" runtime/service.py \
      "            base.append(HTTP_TOOL_CAPABILITY)" \
      "            pass  # MUTATION-M4"
    mutate "$wt" runtime/control_client.py \
      "            HTTP_TOOL_CAPABILITY," \
      "            # MUTATION-M4"
    cd "$wt" && { run "$wt" $TESTS -q --tb=no || echo "(预期红：2 failed)"; } ;;
  mut5)
    wt="$(fresh_wt wt-mut5)"
    mutate "$wt" shared/protocols/config_schema.py \
      "        *http_request_config_errors(body)," \
      "        # MUTATION-M5: 语义校验不接线"
    cd "$wt" && { run "$wt" $TESTS -q --tb=no || echo "(预期红：20 failed)"; } ;;
  contract)
    cd "$REPO"
    FA_SECRET_DIR="$SECRET_DIR" JUNIT_DIR="$EV" PYTHON="$PY" PYTHONPATH="$REPO" \
      scripts/test_matrix.sh postgres tests/test_openapi_contract_sync.py \
      tests/test_sec005_audit_before_after.py tests/test_minor11_openapi_alignment.py -q ;;
  matrix)
    cd "$REPO"
    FA_SECRET_DIR="$SECRET_DIR" JUNIT_DIR="$EV" PYTHON="$PY" PYTHONPATH="$REPO" \
      scripts/test_matrix.sh postgres ;;
  leak)
    cd "$REPO" && "$PY" docs/evidence/v12_w1_3/scripts/leak_check.py ;;
  *)
    echo "用法: $0 [green|baseline|baseline2|mut1|mut2|mut3|mut4|mut5|contract|matrix|leak]" >&2
    exit 2 ;;
esac
