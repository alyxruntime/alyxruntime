"""Colab-style notebook UI:  `alyxruntime ui`.  Browser -> local server -> remote runtime."""
import base64, json, secrets, tempfile, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .client import AlyxError, Runtime
from .config import load_state, save_state


def serve_ui(port=8899, open_browser=True):
    secret = secrets.token_urlsafe(16)
    S = {"rt": None, "info": None}
    st = load_state()
    if st:  # reuse the session saved by `alyxruntime connect`
        try:
            rt = Runtime.from_state(st)
            rt.ping()
            S["rt"], S["info"] = rt, rt.info()
        except AlyxError:
            pass
    page = (Path(__file__).parent / "ui" / "index.html").read_bytes()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body=b"", ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def js(self, obj, code=200):
            self.send(code, json.dumps(obj).encode())

        def allowed(self, api):
            # Host check blocks DNS-rebinding; secret header blocks other websites from driving the runtime
            if self.headers.get("Host", "").split(":")[0] not in ("127.0.0.1", "localhost"):
                return False
            return not api or self.headers.get("X-Alyx") == secret

        def state(self):
            rt = S["rt"]
            return {"connected": bool(rt), "url": rt.base if rt else None, "info": S["info"]}

        def do_GET(self):
            u = urlparse(self.path)
            if not self.allowed(u.path.startswith("/api/")):
                return self.js({"error": "forbidden"}, 403)
            if u.path == "/":
                return self.send(200, page, "text/html; charset=utf-8")
            q = parse_qs(u.query)
            p = (q.get("path") or [""])[0]
            try:
                if u.path == "/api/state":
                    return self.js(self.state())
                if u.path == "/api/files":
                    items = S["rt"]._api("GET", "/api/contents/" + p.strip("/")).json()["content"]
                    items.sort(key=lambda i: (i["type"] != "directory", i["name"].lower()))
                    return self.js([{"name": i["name"], "type": i["type"], "path": i["path"]} for i in items])
                if u.path == "/api/download":
                    with tempfile.TemporaryDirectory() as d:
                        return self.send(200, S["rt"].download(p, Path(d) / "f").read_bytes(), "application/octet-stream")
            except Exception as e:
                return self.js({"error": str(e)}, 400)
            self.js({"error": "not found"}, 404)

        def do_POST(self):
            u = urlparse(self.path)
            if not self.allowed(True):
                return self.js({"error": "forbidden"}, 403)
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            rt = S["rt"]
            try:
                if u.path == "/api/connect":
                    b = json.loads(raw)
                    rt = Runtime(b["url"], token=b.get("token") or None, insecure=bool(b.get("insecure")))
                    rt.wait_until_reachable(20)
                    rt.ensure_kernel()
                    S["rt"], S["info"] = rt, rt.info()
                    save_state(rt.to_state())
                    return self.js(self.state())
                if not rt:
                    return self.js({"error": "Not connected"}, 400)
                if u.path == "/api/run":
                    return self.run(rt, json.loads(raw)["code"])
                if u.path == "/api/interrupt":
                    rt.interrupt()
                elif u.path == "/api/restart":
                    rt.restart()
                elif u.path == "/api/upload":
                    with tempfile.TemporaryDirectory() as d:
                        f = Path(d) / "f"
                        f.write_bytes(raw)
                        rt.upload(f, parse_qs(u.query)["path"][0])
                return self.js({"ok": True})
            except Exception as e:
                return self.js({"error": str(e)}, 400)

        def run(self, rt, code):
            self.send_response(200)  # NDJSON stream, closed when the cell finishes
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")  # keep streaming output unbuffered behind proxies
            self.end_headers()

            def emit(o):
                self.wfile.write((json.dumps(o) + "\n").encode())
                self.wfile.flush()

            try:
                res = rt.run(code, on_output=lambda n, t: emit({"t": n, "x": t}))
                for im in res.images:
                    if isinstance(im, str):  # already base64
                        im = im.encode()
                    else:
                        im = base64.b64encode(im)
                    emit({"t": "img", "x": im.decode()})
                emit({"t": "done", "ok": res.ok, "n": res.execution_count})
            except (BrokenPipeError, ConnectionResetError):
                pass  # browser tab closed mid-run; the kernel keeps going
            except Exception as e:
                try:
                    emit({"t": "error", "x": str(e)})
                    emit({"t": "done", "ok": False})
                except (BrokenPipeError, ConnectionResetError):
                    pass
            save_state(rt.to_state())

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    srv.daemon_threads = True
    url = "http://127.0.0.1:%d/?k=%s" % (port, secret)
    print("Notebook UI: %s\nCtrl+C to stop." % url, flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
