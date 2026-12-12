#!/usr/bin/env bash
# 变异对照：把「修复版工作树」复制一份，去掉 advisory lock，跑新并发用例 → 必须红。
set -euo pipefail
SRC=/opt/data/profiles/backend_dev/cache/scratch/w4-3b
DST=/opt/data/profiles/backend_dev/cache/scratch/w4-3b-mut
PY=/opt/data/projects/flash-agent/backend/flash-agent-backend/.venv/bin/python

rm -rf "$DST"
cp -a "$SRC" "$DST"
rm -f "$DST/scripts/_probe_mut_no_lock.py"
"$PY" /opt/data/profiles/backend_dev/cache/scratch/w4_3b_make_mutation.py \
    "$SRC/scripts/migrate_and_bootstrap.py" "$DST/scripts/migrate_and_bootstrap.py"
grep -n "MUTATION" "$DST/scripts/migrate_and_bootstrap.py"

set +e
WT="$DST" /opt/data/profiles/backend_dev/cache/scratch/w4_3b_pytest.sh -v \
    tests/test_migrate_bootstrap_lock.py -k "two_processes or waiter_blocks"
rc=$?
set -e
echo "MUTATION_PYTEST_EXIT=$rc"
exit 0
