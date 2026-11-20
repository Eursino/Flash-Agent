import socket
import threading
import time

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 59998))
srv.listen(8)
print("blackhole listening on 59998", flush=True)


def handle(conn):
    try:
        conn.recv(4096)
        time.sleep(180)  # never respond
    except Exception:
        pass
    finally:
        conn.close()


while True:
    conn, _ = srv.accept()
    threading.Thread(target=handle, args=(conn,), daemon=True).start()
