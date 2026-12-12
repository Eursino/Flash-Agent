#!/bin/sh
# 核对项：真实 HTTP 服务的 /openapi.json（live）vs scripts/export_openapi.py 产物。
# uvicorn 起在 127.0.0.1:18777，curl 取 spec 落盘，再与仓库契约做双向差集。
set -u
REPO=$(cd "$(dirname "$0")/../../.." && pwd)
cd "$REPO" || exit 1
PORT=18777
WORK=$(mktemp -d /tmp/def012-live.XXXXXX)
export FA_ENV=development
export FA_DATABASE_URL="sqlite:///$WORK/live.db"
export FA_SESSION_SECRET="def012-live-check-secret-at-least-32-chars"
export FA_ALLOWED_ORIGINS="http://localhost:5173"
export FA_CONTROL_ENABLED=false
unset PYTHONPATH

.venv/bin/uvicorn console.main:app --host 127.0.0.1 --port "$PORT" --log-level warning \
  >"$WORK/uvicorn.log" 2>&1 &
SVPID=$!
echo "uvicorn pid=$SVPID work=$WORK"

i=0
while [ $i -lt 60 ]; do
  if curl -fsS "http://127.0.0.1:$PORT/openapi.json" -o "$WORK/live_openapi.json" 2>"$WORK/curl.err"; then
    break
  fi
  i=$((i+1))
  sleep 1
done
echo "wait_seconds=$i"
kill "$SVPID" 2>/dev/null
wait "$SVPID" 2>/dev/null

if [ ! -s "$WORK/live_openapi.json" ]; then
  echo "FAIL: 未取到 /openapi.json"
  tail -20 "$WORK/uvicorn.log"
  exit 1
fi

echo "### live /openapi.json 与仓库契约比对"
.venv/bin/python docs/evidence/def012/check_openapi_drift.py "$WORK/live_openapi.json"
RC=$?
echo "compare_exit=$RC"
echo "### uvicorn 启动日志（尾 10 行）"
tail -10 "$WORK/uvicorn.log"
rm -rf "$WORK"
exit $RC
