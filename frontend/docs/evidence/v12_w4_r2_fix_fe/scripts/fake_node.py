"""P2-1 fake Node agent：HELLO→WELCOME→HEARTBEAT(15s)；NODE_OPERATION(deprovision)
→ OPERATION_PROGRESS succeeded（details.container_removed=True，镜像 Node supervisor
终态形状，见 backend tests/test_v12_w26_deprovision_purge.py）。只连本卡隔离实例。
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
NODE_ID = ST["node_id"]
CRED = ST["node_credential"]
WIRE = SMOKE / "ws_wire_node.jsonl"


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def log(direction, msg):
    with WIRE.open("a") as f:
        f.write(json.dumps({"t": now(), "dir": direction, "msg": msg}, ensure_ascii=False) + "\n")


def env(t, payload, seq, corr=None):
    return {"protocol_version": "1.0", "message_id": str(uuid.uuid4()), "type": t,
            "node_id": NODE_ID, "sent_at": now(),
            "expires_at": (datetime.datetime.now(datetime.timezone.utc)
                           + datetime.timedelta(seconds=60)).isoformat(),
            "sequence": seq, "correlation_id": corr, "payload": payload}


async def main():
    seq = 0
    uri = f"ws://127.0.0.1:{PORT}/api/v1/control/connect/node"
    async with websockets.connect(uri, additional_headers={"x-device-credential": CRED}) as ws:
        seq += 1
        hello = env("HELLO", {"device_id": NODE_ID, "device_type": "node",
                              "protocol_version": "1.0", "version": "p21-fake-node-1.0",
                              "capabilities": ["docker_api", "supervisor", "labels",
                                               "container_provision"]}, seq)
        await ws.send(json.dumps(hello)); log("send", hello)
        welcome = json.loads(await ws.recv()); log("recv", welcome)
        print("NODE WELCOME:", welcome.get("type"), flush=True)

        async def heartbeat():
            nonlocal seq
            while True:
                await asyncio.sleep(15)
                seq += 1
                hb = env("HEARTBEAT", {"status": "online"}, seq)
                await ws.send(json.dumps(hb)); log("send", hb)

        hb_task = asyncio.create_task(heartbeat())
        try:
            async for raw in ws:
                msg = json.loads(raw); log("recv", msg)
                t = msg.get("type")
                if t == "NODE_OPERATION":
                    p = msg.get("payload", {})
                    op_id = p.get("operation_id")
                    op_type = p.get("operation_type")
                    seq += 1
                    section = p.get("deprovision") or {}
                    details = {"container_removed": True,
                               "container_name": section.get("container_name", ""),
                               "removed_volumes": (section.get("volume_names") or [])
                               if section.get("remove_volumes") else []}
                    prog = env("OPERATION_PROGRESS",
                               {"operation_id": op_id, "status": "succeeded",
                                "phase": "deprovisioned",
                                "message": f"{op_type} 完成（fake node）",
                                "details": details},
                               seq, corr=msg.get("correlation_id"))
                    await ws.send(json.dumps(prog)); log("send", prog)
                    print("NODE OPERATION done:", op_type, op_id, flush=True)
                elif t in ("ACK", "NACK"):
                    print("NODE", t, json.dumps(msg.get("payload"), ensure_ascii=False)[:200], flush=True)
        finally:
            hb_task.cancel()


asyncio.run(main())
