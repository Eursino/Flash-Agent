import json
import socket
import urllib.request

res = {}
for host, port in [("qyapi.weixin.qq.com", 443), ("open.work.weixin.qq.com", 443)]:
    try:
        res[host + "_dns"] = sorted({a[4][0] for a in socket.getaddrinfo(host, port)})[:4]
    except Exception as e:  # noqa: BLE001
        res[host + "_dns"] = "ERR:%s" % e
    try:
        s = socket.create_connection((host, port), timeout=5)
        res[host + "_tcp%d" % port] = "ok"
        s.close()
    except Exception as e:  # noqa: BLE001
        res[host + "_tcp%d" % port] = "ERR:%s" % e
try:
    res["runtime_ready"] = urllib.request.urlopen("http://127.0.0.1:8080/ready", timeout=5).read().decode()[:800]
except Exception as e:  # noqa: BLE001
    res["runtime_ready"] = "ERR:%s" % e
print(json.dumps(res, ensure_ascii=False, indent=1))
