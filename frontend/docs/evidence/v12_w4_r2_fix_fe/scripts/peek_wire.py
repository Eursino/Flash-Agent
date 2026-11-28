import json
import pathlib

S = pathlib.Path(__file__).resolve().parent
for f in ["ws_wire_node.jsonl", "ws_wire_runtime.jsonl"]:
    for line in (S / f).read_text().splitlines():
        d = json.loads(line)
        if d["dir"] == "recv":
            print(f, "->", json.dumps(d["msg"], ensure_ascii=False)[:500])
            break