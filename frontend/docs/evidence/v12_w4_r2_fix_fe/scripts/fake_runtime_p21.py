"""P2-1 fake Runtime agent：HELLO→WELCOME→HEARTBEAT(15s)。只连本卡隔离实例。
revoked 后 Console 主动 close(4001)（P1-1）；本脚本记录断连事件后退出（不重连，
避免对已注销设备反复 HELLO 刷 403 —— 那正是要在证据里观察的行为）。
"""
import asyncio
import datetime
import json
import pathlib
import uuid

import websockets

SMOKE = pathlib.Path(__file__).resolve().parent
ST = json.loads((SMOKE / "state.json").read_text())
PORT = ST["port"]
RUNTIME_ID = ST["runtime_id"]
CRED = ST["device_credential"]
WIRE = SMOKE / "ws_wire_runtime.jsonl"


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def log(direction, msg):
    with WIRE.open("a") as f:
        f.write(json.dumps({"t": now(), "dir": direction, "msg": msg}, ensure_ascii=False) + "\n")


def env(t, payload, seq, corr=None):
    return {"protocol_version": "1.0", "message_id": str(uuid.uuid4()), "type": t,
            "runtime_id": RUNTIME_ID, "sent_at": now(),
            "expires_at": (datetime.datetime.now(datetime.timezone.utc)
                           + datetime.timedelta(seconds=60)).isoformat(),
            "sequence": seq, "correlation_id": corr, "payload": payload}


async def main():
    seq = 0
    uri = f"ws://127.0.0.1:{PORT}/api/v1/control/connect/runtime"
    async with websockets.connect(uri, additional_headers={"x-device-credential": CRED}) as ws:
        seq += 1
        hello = env("HELLO", {"device_id": RUNTIME_ID, "protocol_version": "1.0",
                              "capabilities": ["config_apply"], "version": "p21-fake-1.0",
                              "in_flight_tasks": 0}, seq)
        await ws.send(json.dumps(hello)); log("send", hello)
        welcome = json.loads(await ws.recv()); log("recv", welcome)
        print("RUNTIME WELCOME:", welcome.get("type"), flush=True)

        async def heartbeat():
            nonlocal seq
            while True:
                await asyncio.sleep(15)
                seq += 1
                hb = env("HEARTBEAT", {"status": "online", "in_flight_tasks": 0}, seq)
                await ws.send(json.dumps(hb)); log("send", hb)
                log("info", {"event": "heartbeat_sent", "after_revoke_check": True})

        hb_task = asyncio.create_task(heartbeat())
        try:
            async for raw in ws:
                msg = json.loads(raw); log("recv", msg)
                t = msg.get("type")
                if t in ("ACK", "NACK"):
                    print("RUNTIME", t, json.dumps(msg.get("payload"), ensure_ascii=False)[:200], flush=True)
        except websockets.ConnectionClosed as exc:
            log("info", {"event": "connection_closed", "code": exc.code, "reason": exc.reason})
            print(f"RUNTIME WS CLOSED code={exc.code} reason={exc.reason}", flush=True)
        finally:
            hb_task.cancel()


asyncio.run(main())
