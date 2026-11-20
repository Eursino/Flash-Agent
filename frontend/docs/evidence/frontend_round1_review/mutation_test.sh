#!/bin/bash
# Mutation-test the two guard suites in a throwaway copy (never the real tree).
set -u
SRC=/opt/data/projects/flash-agent/frontend/flash-agent-frontend
MUT=/opt/data/profiles/frontend_reviewer/cache/scratch/r1/mut
rm -rf "$MUT"
mkdir -p "$MUT"
cp -a "$SRC/src" "$SRC/tests" "$SRC/package.json" "$SRC/vite.config.ts" "$SRC/index.html" "$MUT"/
cp -a "$SRC"/tsconfig*.json "$MUT"/ 2>/dev/null
cp -a "$SRC/.env" "$MUT"/ 2>/dev/null
ln -s "$SRC/node_modules" "$MUT/node_modules"
cd "$MUT" || exit 1

echo "== baseline guard suites =="
npx vitest run tests/validation.test.ts tests/providerDiscovery.test.ts > base.log 2>&1
echo "BASELINE_EXIT=$?"
grep -E "Tests  |Test Files" base.log | tail -2

echo "== mutation 1: CONTEXT_WINDOW_MAX back to 262144 =="
sed -i 's/CONTEXT_WINDOW_MAX: 1048576,/CONTEXT_WINDOW_MAX: 262144,/' src/utils/validation.ts
grep -n "CONTEXT_WINDOW_MAX" src/utils/validation.ts | head -2
npx vitest run tests/validation.test.ts > mut1.log 2>&1
echo "MUT1_EXIT=$?"
grep -E "Tests  |✕|failed" mut1.log | tail -4
cp "$SRC/src/utils/validation.ts" src/utils/validation.ts

echo "== mutation 2: mock discover 401 message/status drift =="
sed -i "s/return failDiscover(400, 'PROVIDER_DISCOVERY_UNAUTHORIZED'/return failDiscover(502, 'PROVIDER_DISCOVERY_UNAUTHORIZED'/" src/mocks/handlers/resources.ts
grep -n "PROVIDER_DISCOVERY_UNAUTHORIZED" src/mocks/handlers/resources.ts | head -2
npx vitest run tests/providerDiscovery.test.ts > mut2.log 2>&1
echo "MUT2_EXIT=$?"
grep -E "Tests  |✕|failed" mut2.log | tail -4
cp "$SRC/src/mocks/handlers/resources.ts" src/mocks/handlers/resources.ts

echo "== restored copy sanity =="
npx vitest run tests/validation.test.ts tests/providerDiscovery.test.ts > restored.log 2>&1
echo "RESTORED_EXIT=$?"
grep -E "Tests  |Test Files" restored.log | tail -2
