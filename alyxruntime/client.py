"""Client side: talk to a remote Jupyter runtime exposed by `alyxruntime stream`."""
import base64
import json
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional
from urllib.parse import parse_qs, urlsplit

import requests
import websocket

from . import hardware


class AlyxError(Exception):
    pass


class AuthError(AlyxError):
    pass


class UnreachableError(AlyxError):
    """Host not reachable *yet* (fresh tunnel DNS / edge not registered). Worth retrying."""


@dataclass
class ExecResult:
    status: str = "ok"
    execution_count: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    results: List[str] = field(default_factory=list)
    images: List[bytes] = field(default_factory=list)
    error: Optional[dict] = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def save_images(self, directory="alyx_outputs") -> List[Path]:
        d = Path(directory)
        paths = []
        for i, data in enumerate(self.images):
            d.mkdir(parents=True, exist_ok=True)
            p = d / ("out_%d_%d.png" % (int(time.time()), i))
            p.write_bytes(data)
            paths.append(p)
        return paths


def split_url(url: str):
    """'https://host:8765/?token=abc' -> ('https://host:8765', 'abc')"""
    if "://" not in url:
        url = "http://" + url
    parts = urlsplit(url)
    token = (parse_qs(parts.query).get("token") or [None])[0]
    base = "%s://%s%s" % (parts.scheme, parts.netloc, parts.path.rstrip("/"))
    # a trailing /lab or /tree from a copied browser URL is not part of the base
    for suffix in ("/lab", "/tree", "/api"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base, token


def _echo(stream, text):
    out = sys.stderr if stream in ("stderr", "error") else sys.stdout
    out.write(text)
    out.flush()


class Runtime:
    """A connection to a remote runtime (a Jupyter server on another machine).

    >>> rt = Runtime.connect("http://203.0.113.7:8765/?token=...")
    >>> rt.run("import torch; print(torch.cuda.is_available())")
    """

    def __init__(self, url, token=None, insecure=False, kernel_name="python3",
                 kernel_id=None, timeout=30):
        import os
        self.base, url_token = split_url(url)
        self.token = token or url_token or os.environ.get("ALYX_TOKEN")
        self.insecure = insecure
        self.kernel_name = kernel_name
        self.kernel_id = kernel_id
        self.timeout = timeout
        self.http = requests.Session()
        self.http.verify = not insecure
        if self.token:
            self.http.headers["Authorization"] = "token " + self.token
        if insecure:
            import urllib3
            urllib3.disable_warnings()

    # ---- construction -------------------------------------------------
    @classmethod
    def connect(cls, url, token=None, insecure=False, kernel_name="python3"):
        rt = cls(url, token=token, insecure=insecure, kernel_name=kernel_name)
        rt.ping()
        rt.ensure_kernel()
        return rt

    @classmethod
    def from_state(cls, state: dict):
        return cls(state["url"], token=state.get("token"), insecure=state.get("insecure", False),
                   kernel_name=state.get("kernel_name", "python3"), kernel_id=state.get("kernel_id"))

    def to_state(self) -> dict:
        return {"url": self.base, "token": self.token, "insecure": self.insecure,
                "kernel_name": self.kernel_name, "kernel_id": self.kernel_id}

    # ---- REST ---------------------------------------------------------
    def _api(self, method, path, **kw):
        kw.setdefault("timeout", self.timeout)
        kw.setdefault("allow_redirects", False)
        try:
            r = self.http.request(method, self.base + path, **kw)
        except requests.exceptions.SSLError as e:
            raise AlyxError("TLS verification failed (%s). For a self-signed host use --insecure." % e)
        except requests.exceptions.ConnectionError as e:
            low = str(e).lower()
            if any(m in low for m in ("name or service not known", "nodename nor servname",
                                      "getaddrinfo", "failed to resolve", "name resolution")):
                raise UnreachableError("Cannot resolve %s (a brand-new tunnel can take a few seconds)." % self.base)
            hint = (" The host closed the connection - your public IP is probably not in its --allowed_ip list."
                    if "reset" in str(e).lower() or "aborted" in str(e).lower() else "")
            raise AlyxError("Cannot reach %s.%s" % (self.base, hint))
        except requests.exceptions.RequestException as e:
            raise AlyxError("Cannot reach %s: %s" % (self.base, e))
        if r.status_code in (301, 302, 401, 403):
            if r.text.startswith("alyxruntime:"):  # the host's own explanation (names the IP to allow)
                raise AuthError(r.text.strip()[len("alyxruntime:"):].strip())
            raise AuthError("Access denied (HTTP %d). Check the token, and that your IP is in the host's --allowed_ip list."
                            % r.status_code)
        if r.status_code in (502, 503, 504, 530):
            raise UnreachableError("Tunnel/host not ready (HTTP %d). Is `alyxruntime stream` still running?"
                                   % r.status_code)
        if r.status_code >= 400:
            raise AlyxError("%s %s -> HTTP %d: %s" % (method, path, r.status_code, r.text[:200]))
        return r

    def ping(self):
        return self._api("GET", "/api/status").json()

    def wait_until_reachable(self, timeout: float = 45, on_wait=None):
        """ping(), retrying while a fresh Cloudflare tunnel finishes coming up."""
        end = time.time() + timeout
        told = False
        while True:
            try:
                return self.ping()
            except UnreachableError:
                if time.time() > end:
                    raise
                if on_wait and not told:
                    on_wait()
                    told = True
                time.sleep(2)

    def ensure_kernel(self) -> str:
        if self.kernel_id:
            try:
                self._api("GET", "/api/kernels/" + self.kernel_id)
                return self.kernel_id
            except AuthError:
                raise
            except AlyxError:
                self.kernel_id = None
        self.kernel_id = self._api("POST", "/api/kernels", json={"name": self.kernel_name}).json()["id"]
        return self.kernel_id

    def restart(self):
        self._api("POST", "/api/kernels/%s/restart" % self.ensure_kernel())

    def interrupt(self):
        if self.kernel_id:
            self._api("POST", "/api/kernels/%s/interrupt" % self.kernel_id)

    def shutdown(self):
        if self.kernel_id:
            try:
                self._api("DELETE", "/api/kernels/" + self.kernel_id)
            except AlyxError:
                pass
            self.kernel_id = None

    # ---- code execution ----------------------------------------------
    def _open_ws(self, kernel_id):
        ws_base = ("wss" if self.base.startswith("https") else "ws") + self.base[self.base.index("://"):]
        url = "%s/api/kernels/%s/channels" % (ws_base, kernel_id)
        if self.token:
            url += "?token=" + self.token
        opts = {"cert_reqs": 0, "check_hostname": False} if self.insecure else {}
        try:
            return websocket.create_connection(
                url, header=["Authorization: token %s" % self.token] if self.token else [],
                sslopt=opts, timeout=self.timeout)
        except websocket.WebSocketBadStatusException as e:
            raise AuthError("WebSocket rejected: %s" % e)
        except Exception as e:
            raise AlyxError("WebSocket connection failed: %s" % e)

    def run(self, code: str, echo: bool = True, timeout: Optional[float] = None,
            on_output: Optional[Callable[[str, str], None]] = None) -> ExecResult:
        """Execute `code` on the remote kernel (state persists between calls)."""
        emit = on_output or (_echo if echo else (lambda s, t: None))
        ws = self._open_ws(self.ensure_kernel())
        ws.settimeout(1.0)
        msg_id = uuid.uuid4().hex
        ws.send(json.dumps({
            "header": {"msg_id": msg_id, "username": "alyx", "session": uuid.uuid4().hex,
                       "msg_type": "execute_request", "version": "5.3",
                       "date": datetime.now(timezone.utc).isoformat()},
            "parent_header": {}, "metadata": {}, "buffers": [], "channel": "shell",
            "content": {"code": code, "silent": False, "store_history": True,
                        "user_expressions": {}, "allow_stdin": False, "stop_on_error": True},
        }))
        res = ExecResult()
        deadline = time.time() + timeout if timeout else None
        idle = replied = False
        try:
            while not (idle and replied):
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    if deadline and time.time() > deadline:
                        self.interrupt()
                        raise AlyxError("Execution timed out after %ss" % timeout)
                    continue
                except websocket.WebSocketConnectionClosedException:
                    raise AlyxError("Connection to the runtime was lost.")
                if not raw:
                    raise AlyxError("Connection to the runtime was lost.")
                msg = json.loads(raw)
                if (msg.get("parent_header") or {}).get("msg_id") != msg_id:
                    continue
                kind = msg.get("msg_type") or msg["header"]["msg_type"]
                c = msg["content"]
                if kind == "stream":
                    if c["name"] == "stderr":
                        res.stderr += c["text"]
                    else:
                        res.stdout += c["text"]
                    emit(c["name"], c["text"])
                elif kind in ("execute_result", "display_data"):
                    data = c.get("data", {})
                    if "image/png" in data:
                        res.images.append(base64.b64decode(data["image/png"]))
                    if "text/plain" in data:
                        res.results.append(data["text/plain"])
                        emit("result", data["text/plain"] + "\n")
                elif kind == "error":
                    res.error = {"ename": c["ename"], "evalue": c["evalue"], "traceback": c["traceback"]}
                    emit("error", "\n".join(c["traceback"]) + "\n")
                elif kind == "status" and c.get("execution_state") == "idle":
                    idle = True
                elif kind == "execute_reply":
                    replied = True
                    res.status = c.get("status", "ok")
                    res.execution_count = c.get("execution_count")
        except KeyboardInterrupt:
            self.interrupt()
            raise
        finally:
            ws.close()
        return res

    def info(self) -> dict:
        r = self.run(hardware.remote_snippet(), echo=False)
        if not r.ok:
            raise AlyxError("Could not read hardware info: %s" % (r.error or {}).get("evalue"))
        return json.loads(r.stdout.strip().splitlines()[-1])

    # ---- files --------------------------------------------------------
    def upload(self, local, remote=None):
        local = Path(local)
        remote = (remote or local.name).lstrip("/")
        body = {"type": "file", "format": "base64",
                "content": base64.b64encode(local.read_bytes()).decode()}
        self._api("PUT", "/api/contents/" + remote, json=body, timeout=600)
        return remote

    def download(self, remote, local=None):
        remote = remote.lstrip("/")
        r = self._api("GET", "/api/contents/" + remote,
                      params={"content": 1, "format": "base64", "type": "file"}, timeout=600).json()
        local = Path(local or Path(remote).name)
        local.write_bytes(base64.b64decode(r["content"]))
        return local
