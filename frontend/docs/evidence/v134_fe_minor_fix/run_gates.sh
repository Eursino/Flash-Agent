#!/bin/sh
# t_33d987ed 收尾门禁复跑（最终提交树 31b7d0d + 基线 5bd2eb3 证伪复测）
WT=/opt/data/projects/flash-agent/frontend/flash-agent-frontend/.worktrees/t_33d987ed
EV=$WT/docs/evidence/v134_fe_minor_fix
BASE=/opt/data/projects/flash-agent/frontend/flash-agent-frontend/.worktrees/t_33d987ed_base
mkdir -p "$EV"

echo "=== [0] 契约 md5 三方对账 ==="
{
  echo "# contract md5 reconciliation @ $(date -u +%FT%TZ)"
  echo "## FE snapshot (worktree t_33d987ed @ 31b7d0d)"
  md5sum "$WT/tests/contract-snapshot/openapi.json"
  echo "## FE repo docs/contracts (worktree)"
  md5sum "$WT/docs/contracts/openapi.json"
  echo "## monorepo root docs/contracts"
  md5sum /opt/data/projects/flash-agent/docs/contracts/openapi.json
  echo "## backend branch v1.3.4/be-minor-fix @ 33d0040 (git show)"
  cd /opt/data/projects/flash-agent/backend/flash-agent-backend && git show v1.3.4/be-minor-fix:docs/contracts/openapi.json | md5sum
  echo "## paths count"
  node /opt/data/profiles/frontend_dev/cache/scratch/t33d987ed/count_paths.mjs "$WT/tests/contract-snapshot/openapi.json"
} > "$EV/08_contract_md5.txt" 2>&1

echo "=== [1] 基线证伪复测（detached worktree @ 5bd2eb3）==="
cd "$WT"
git worktree add --detach "$BASE" 5bd2eb3 2>&1
ln -sfn ../../node_modules "$BASE/node_modules"
ln -sfn ../../.env "$BASE/.env"
cd "$BASE"
npx vitest run tests/v134FeMinorFix.test.ts > "$EV/01_baseline_red.txt" 2>&1
echo "baseline targeted rc=$?"
npx vitest run --exclude 'tests/v134FeMinorFix.test.ts' > "$EV/02_baseline_full.txt" 2>&1
echo "baseline full rc=$?"

echo "=== [2] 修复树四门禁（31b7d0d）==="
cd "$WT"
npx vitest run tests/v134FeMinorFix.test.ts > "$EV/03_after_targeted_green.txt" 2>&1
echo "after targeted rc=$?"
npx vitest run > "$EV/04_vitest_full.txt" 2>&1
echo "vitest full rc=$?"
npx vue-tsc --noEmit > "$EV/05_vuetsc.txt" 2>&1
echo "vue-tsc rc=$?"
npx eslint . > "$EV/06_eslint.txt" 2>&1
echo "eslint rc=$?"
npm run build > "$EV/07_build.txt" 2>&1
echo "build rc=$?"

echo "=== [3] 清理基线 worktree ==="
cd "$WT"
git worktree remove --force "$BASE" 2>&1
echo "=== GATES DONE ==="
tail -3 "$EV/01_baseline_red.txt" "$EV/02_baseline_full.txt" "$EV/03_after_targeted_green.txt" "$EV/04_vitest_full.txt"
