"""Cloudflare tunnel (cloudflared) management: find / install / run."""
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

import requests

from .config import home

QUICK_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
REGISTERED_RE = re.compile(r"Registered tunnel connection", re.I)
RELEASES = "https://github.com/cloudflare/cloudflared/releases/latest/download/"

INSTALL_HELP = (
    "cloudflared not found. Install it, or let alyxruntime fetch it:\n"
    "  macOS:    brew install cloudflared\n"
    "  Debian:   https://pkg.cloudflare.com/  (apt)\n"
    "  Windows:  winget install Cloudflare.cloudflared\n"
    "  or re-run with --install-cloudflared to download the official binary into ~/.alyxruntime/bin"
)


class TunnelError(Exception):
    pass


def _exe_name() -> str:
    return "cloudflared.exe" if platform.system() == "Windows" else "cloudflared"


def find_cloudflared() -> Optional[str]:
    env = os.environ.get("ALYX_CLOUDFLARED")
    if env and Path(env).exists():
        return env
    found = shutil.which("cloudflared")
    if found:
        return found
    local = home() / "bin" / _exe_name()
    return str(local) if local.exists() else None


def _asset() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64",
            "armv7l": "arm", "armv6l": "arm", "i386": "386", "i686": "386"}.get(machine)
    if not arch:
        raise TunnelError("No official cloudflared build for CPU %r - install it manually." % machine)
    if system == "linux":
        return "cloudflared-linux-" + arch
    if system == "darwin" and arch in ("amd64", "arm64"):
        return "cloudflared-darwin-%s.tgz" % arch
    if system == "windows" and arch in ("amd64", "386"):
        return "cloudflared-windows-%s.exe" % arch
    raise TunnelError("No official cloudflared build for %s/%s - install it manually." % (system, machine))


def install_cloudflared() -> str:
    """Download the official cloudflared release from GitHub into ~/.alyxruntime/bin."""
    asset = _asset()
    dest_dir = home() / "bin"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / _exe_name()
    url = RELEASES + asset
    print("Downloading %s ..." % url, flush=True)
    try:
        with requests.get(url, stream=True, timeout=60) as r:
            r.raise_for_status()
            with tempfile.NamedTemporaryFile(delete=False, dir=str(dest_dir)) as tmp:
                for chunk in r.iter_content(1 << 20):
                    tmp.write(chunk)
                tmp_path = Path(tmp.name)
    except requests.RequestException as e:
        raise TunnelError("Download failed: %s\n%s" % (e, INSTALL_HELP))
    if asset.endswith(".tgz"):
        with tarfile.open(tmp_path) as tf:
            member = next(m for m in tf.getmembers() if m.name.endswith("cloudflared"))
            member.name = dest.name  # never trust archive paths
            tf.extract(member, str(dest_dir))
        tmp_path.unlink()
    else:
        os.replace(tmp_path, dest)
    dest.chmod(0o755)
    return str(dest)


class Tunnel:
    """Runs `cloudflared` and exposes a public https URL for a local port.

    * quick tunnel (default): free, no account, random *.trycloudflare.com URL
    * named tunnel (token + public_url): stable hostname on your Cloudflare account
    """

    def __init__(self, exe: str, local_port: int, token: Optional[str] = None,
                 public_url: Optional[str] = None):
        self.exe, self.port, self.token, self.public_url = exe, local_port, token, public_url
        self.proc = None
        self._url = None
        self._url_evt = threading.Event()
        self._reg_evt = threading.Event()
        self.log_path = home() / "cloudflared.log"

    def _reader(self):
        with open(self.log_path, "w") as log:
            for line in self.proc.stdout:
                log.write(line)
                log.flush()
                if not self.token and not self._url:
                    m = QUICK_URL_RE.search(line)
                    if m:
                        self._url = m.group(0)
                        self._url_evt.set()
                if REGISTERED_RE.search(line):
                    self._reg_evt.set()
                    if self.token:
                        self._url_evt.set()

    def start(self, timeout: float = 60) -> str:
        env = dict(os.environ)
        if self.token:
            env["TUNNEL_TOKEN"] = self.token  # via env, not argv, so it's not visible in `ps`
            cmd = [self.exe, "tunnel", "--no-autoupdate", "run"]
        else:
            cmd = [self.exe, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:%d" % self.port]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     universal_newlines=True, env=env)
        threading.Thread(target=self._reader, daemon=True).start()
        end = time.time() + timeout
        while not self._url_evt.wait(0.5):
            if self.proc.poll() is not None or time.time() > end:
                tail = self.log_path.read_text()[-1200:] if self.log_path.exists() else ""
                self.stop()
                raise TunnelError("cloudflared did not come up (log: %s):\n%s" % (self.log_path, tail))
        # URL is known; give the edge a moment to register so the client doesn't hit a 530
        self._reg_evt.wait(20)
        return (self.public_url if self.token else self._url).rstrip("/")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
