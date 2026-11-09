"""Host side: share this machine's CPU/GPU as a Jupyter runtime.

Architecture:  client --TCP--> [IP-allowlist proxy :8765] --> [Jupyter server 127.0.0.1:random]

The Jupyter server only ever listens on loopback. The proxy is the only public
socket: it drops any connection whose source IP is not allowed *before* a single
byte reaches Jupyter, and Jupyter then still demands the access token.
"""
import asyncio
import importlib.util
import ipaddress
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional

import requests

from . import hardware
from .config import home
from .tunnel import INSTALL_HELP, Tunnel, TunnelError, find_cloudflared, install_cloudflared


ALL_WORDS = {"all", "any", "*"}


def wants_all(values: Optional[Iterable[str]]) -> bool:
    """True if --allowed_ip contains the keyword all / any / *  (= allow every IP)."""
    for raw in values or []:
        for item in str(raw).replace(",", " ").split():
            if item.strip("{}'\"").lower() in ALL_WORDS:
                return True
    return False


def parse_allowed(values: Optional[Iterable[str]]) -> list:
    nets = []
    for raw in values or []:
        for item in str(raw).replace(",", " ").split():
            item = item.strip("{}'\"")
            if not item or item.lower() in ALL_WORDS:
                continue
            try:
                nets.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                raise ValueError("%r is not a valid IP address or CIDR range "
                                 "(examples: 203.0.113.7  or  10.0.0.0/24)" % item)
    return nets


def is_allowed(addr: str, nets: list, allow_any: bool = False, loopback_ok: bool = True) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if allow_any:
        return True
    if loopback_ok and ip.is_loopback:  # the machine's own user (direct mode only)
        return True
    return any(ip in n for n in nets if n.version == ip.version)


def inspect_head(head: bytes):
    """Inspect one HTTP request head arriving through cloudflared.

    Returns (client_ip_or_None, rewritten_head). The client IP comes from the
    CF-Connecting-IP header, which Cloudflare's edge sets itself (clients can't forge it).
    The head is rewritten to `Connection: close` (except WebSocket upgrades) so that every
    TCP connection carries exactly ONE request - otherwise cloudflared could reuse a
    connection for a different visitor after we've only vetted the first one.
    """
    lines = [l for l in head.split(b"\r\n") if l]
    out, ips, upgrade = [lines[0]], [], False
    kept = []
    for ln in lines[1:]:
        name, _, value = ln.partition(b":")
        n = name.strip().lower()
        if n == b"cf-connecting-ip":
            ips.append(value.strip().decode("ascii", "ignore"))
        elif n == b"upgrade" and b"websocket" in value.lower():
            upgrade = True
        kept.append((n, ln))
    for n, ln in kept:
        if n == b"connection" and not upgrade:
            continue
        out.append(ln)
    if not upgrade:
        out.append(b"Connection: close")
    ip = ips[0] if len(ips) == 1 else None  # missing or ambiguous -> deny
    return ip, b"\r\n".join(out) + b"\r\n\r\n"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _guess_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return socket.gethostname()


class AllowlistProxy:
    """Public-facing gate in front of Jupyter.

    direct mode (trust_cf_header=False): raw TCP proxy, filters on the socket's peer IP.
    tunnel mode (trust_cf_header=True):  listens on loopback for cloudflared and filters on
                                         the CF-Connecting-IP header of every request.
    """

    def __init__(self, host, port, target_port, nets, allow_any=False, ssl_ctx=None,
                 trust_cf_header=False):
        self.host, self.port, self.target_port = host, port, target_port
        self.nets, self.allow_any, self.ssl_ctx = nets, allow_any, ssl_ctx
        self.cf = trust_cf_header
        self.seen = set()

    @staticmethod
    def _log(msg):
        print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)

    async def _pipe(self, reader, writer):
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (ConnectionError, ssl.SSLError, asyncio.CancelledError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _deny(self, writer, who, reason):
        self._log("DENIED   %s (%s)" % (who or "unknown", reason))
        if self.cf:
            body = ("alyxruntime: access denied for IP %s. Ask the host to add it with "
                    "--allowed_ip %s\n" % (who, who)).encode() if who else \
                   b"alyxruntime: request did not come through the Cloudflare tunnel.\n"
            try:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n"
                             b"Content-Length: %d\r\n\r\n" % len(body) + body)
                await writer.drain()
            except Exception:
                pass
        writer.close()

    async def _handle(self, creader, cwriter):
        head = None
        if self.cf:
            try:
                raw = await asyncio.wait_for(creader.readuntil(b"\r\n\r\n"), 15)
            except Exception:
                cwriter.close()
                return
            who, head = inspect_head(raw)
            if not who:
                return await self._deny(cwriter, None, "no single CF-Connecting-IP header")
            ok = is_allowed(who, self.nets, self.allow_any, loopback_ok=False)
        else:
            who = (cwriter.get_extra_info("peername") or ("?",))[0]
            ok = is_allowed(who, self.nets, self.allow_any)
        if not ok:
            return await self._deny(cwriter, who, "not in --allowed_ip")
        if who not in self.seen:
            self.seen.add(who)
            self._log("accepted %s" % who)
        try:
            ureader, uwriter = await asyncio.open_connection("127.0.0.1", self.target_port)
            if head:
                uwriter.write(head)
                await uwriter.drain()
        except OSError:
            cwriter.close()
            return
        await asyncio.gather(self._pipe(creader, uwriter), self._pipe(ureader, cwriter))

    async def start(self):
        return await asyncio.start_server(self._handle, self.host, self.port, ssl=self.ssl_ctx)


def _wait_ready(port, token, proc, timeout=90) -> bool:
    s = requests.Session()
    s.trust_env = False
    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            return False
        try:
            if s.get("http://127.0.0.1:%d/api/status" % port,
                     headers={"Authorization": "token " + token}, timeout=2).status_code == 200:
                return True
        except requests.RequestException:
            pass
        time.sleep(0.5)
    return False


def _ensure_cloudflared(auto_install: bool) -> str:
    exe = find_cloudflared()
    if exe:
        return exe
    want = auto_install
    if not want and sys.stdin.isatty():
        ans = input("cloudflared not found. Download the official binary from Cloudflare's GitHub "
                    "releases into ~/.alyxruntime/bin? [Y/n] ")
        want = ans.strip().lower() in ("", "y", "yes")
    if not want:
        raise SystemExit(INSTALL_HELP)
    try:
        return install_cloudflared()
    except TunnelError as e:
        raise SystemExit(str(e))


def serve(allowed_ip: Optional[List[str]] = None, host: str = "0.0.0.0", port: Optional[int] = None,
          token: Optional[str] = None, root_dir: Optional[str] = None,
          tls_cert: Optional[str] = None, tls_key: Optional[str] = None,
          allow_any: bool = False, public_host: Optional[str] = None,
          tunnel: bool = True, tunnel_token: Optional[str] = None,
          public_url: Optional[str] = None, auto_install: bool = False,
          gpus: Optional[str] = None) -> None:
    """Start sharing this machine. Blocks until Ctrl+C.

    tunnel=True (default): expose it through a Cloudflare tunnel - no open ports, HTTPS included.
    tunnel=False: listen directly on host:port (you handle NAT / TLS).
    """
    missing = [m for m in ("jupyter_server", "ipykernel") if importlib.util.find_spec(m) is None]
    if missing:
        raise SystemExit("Missing %s on this machine. Install with:  pip install 'alyxruntime[host]'"
                         % ", ".join(missing))
    nets = parse_allowed(allowed_ip)
    allow_any = allow_any or wants_all(allowed_ip)  # `--allowed_ip all`
    token = token or secrets.token_urlsafe(24)
    root = str(Path(root_dir or os.getcwd()).resolve())

    exe = None
    if tunnel:
        if tls_cert or tls_key:
            raise SystemExit("--tls-cert/--tls-key are not needed with a tunnel (Cloudflare terminates "
                             "HTTPS). Use --no-tunnel to serve TLS yourself.")
        if not nets and not allow_any:
            raise SystemExit("Through a tunnel, nobody counts as 'local', so say who may connect:\n"
                             "  --allowed_ip <client public IP> [more IPs / CIDRs]\n"
                             "or --allow-any to rely on the token alone.")
        if tunnel_token and (not public_url or not port):
            raise SystemExit("A named tunnel needs --public-url https://your.hostname and --port <N>, "
                             "where N matches the service URL (http://localhost:N) set for it in the "
                             "Cloudflare dashboard.")
        exe = _ensure_cloudflared(auto_install)
        host, port = "127.0.0.1", port or _free_port()  # only cloudflared may reach the gate
    else:
        port = port or 8765

    ssl_ctx = None
    if tls_cert:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(tls_cert, tls_key)

    if gpus is not None:  # e.g. "0,1" or "none": limits what every kernel on this share can see
        gpus = gpus.strip()
        gpus = "" if gpus.lower() in ("none", "cpu") else gpus
        if not re.fullmatch(r"[\w.,-]*", gpus):
            raise SystemExit("--gpus expects device indices like 0,1 (or 'none' for CPU only)")
        os.environ["CUDA_VISIBLE_DEVICES"] = gpus
    internal = _free_port()
    env = dict(os.environ, JUPYTER_TOKEN=token)  # env, not argv, so it's not visible in `ps`
    logf = open(home() / "jupyter.log", "w")
    cmd = [
        sys.executable,
        "-m", "jupyter_server",
        "--no-browser",
        "--ServerApp.ip=127.0.0.1",
        "--ServerApp.port=%d" % internal,
        "--ServerApp.port_retries=0",
        "--ServerApp.allow_remote_access=True",
        "--ServerApp.allow_origin=*",
        "--ServerApp.root_dir=" + root,
    ]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        cmd.append("--allow-root")  # common on Docker / cloud GPU boxes
        print("! Running as root: connected clients get root-level code execution.", flush=True)
    proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, env=env, cwd=root)
    tun = Tunnel(exe, port, tunnel_token, public_url) if tunnel else None

    def _stop(*_):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _stop)
    except (ValueError, AttributeError):
        pass

    async def _amain():
        proxy = AllowlistProxy(host, port, internal, nets, allow_any, ssl_ctx, trust_cf_header=tunnel)
        server = await proxy.start()
        if tunnel:
            print("Opening Cloudflare tunnel ...", flush=True)
            base = await asyncio.get_running_loop().run_in_executor(None, tun.start)
        else:
            base = "%s://%s:%d" % ("https" if ssl_ctx else "http", public_host or _guess_ip(), port)
        print("\nRuntime is up.  This machine:")
        print(hardware.format_summary(hardware.summary()))
        print("\nWorking dir : " + root)
        if gpus is not None:
            print("GPUs shared : %s" % (gpus or "none (CPU only)"))
        if allow_any:
            print("Allowed IPs : ANY  (token is the only protection!)")
        elif tunnel:
            print("Allowed IPs : %s  (as seen by Cloudflare)" % ", ".join(str(n) for n in nets))
        elif nets:
            print("Allowed IPs : %s  (+ loopback)" % ", ".join(str(n) for n in nets))
        else:
            print("Allowed IPs : loopback only  (pass --allowed_ip <your client IP> to let others in)")
        if tunnel:
            print("Transport   : Cloudflare tunnel (HTTPS, no open ports)")
        elif not ssl_ctx and (nets or allow_any):
            print("\n! Plain HTTP: the token and your code cross the network unencrypted.\n"
                  "  Use --tls-cert/--tls-key, drop --no-tunnel, or tunnel it yourself.")
        print(f'\nOn the client, run:\n\n    alyxruntime connect "{base}/?token={token}"\n')
        print("Ctrl+C to stop sharing.\n", flush=True)
        async with server:
            await server.serve_forever()

    try:
        print("Starting Jupyter runtime ...", flush=True)
        if not _wait_ready(internal, token, proc):
            tail = (home() / "jupyter.log").read_text()[-1500:]
            raise SystemExit("Jupyter failed to start. Log (%s):\n%s" % (home() / "jupyter.log", tail))
        asyncio.run(_amain())
    except TunnelError as e:
        print("\nTunnel error: %s" % e, file=sys.stderr)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nShutting down ...")
        if tun:
            tun.stop()
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        logf.close()
