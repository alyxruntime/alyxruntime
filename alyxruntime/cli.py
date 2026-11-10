import argparse
import getpass
import json
import sys

from . import __version__, hardware
from .client import AlyxError, AuthError, Runtime
from .config import clear_state, load_state, save_state


def die(msg, code=1):
    print("alyxruntime: " + msg, file=sys.stderr)
    sys.exit(code)


def _current() -> Runtime:
    st = load_state()
    if not st:
        die("not connected. Run:  alyxruntime connect <url>")
    return Runtime.from_state(st)


def _persist(rt: Runtime):
    save_state(rt.to_state())


# ---------------------------------------------------------------- commands
def cmd_connect(a):
    rt = Runtime(a.url, token=a.token, insecure=a.insecure, kernel_name=a.kernel)
    try:
        wait = lambda: print("Waiting for the tunnel to come up ...", file=sys.stderr)
        try:
            rt.wait_until_reachable(on_wait=wait)
        except AuthError:
            if rt.token or not sys.stdin.isatty():
                raise
            rt.token = getpass.getpass("Access token: ")
            rt.http.headers["Authorization"] = "token " + rt.token
            rt.ping()
        rt.ensure_kernel()
        info = rt.info()
    except AlyxError as e:
        die(str(e))
    _persist(rt)  # save first, so a closed stdout can't lose the session
    print("Connected to %s\n%s\n  kernel: %s (%s)" % (rt.base, hardware.format_summary(info),
                                                      rt.kernel_id[:8], rt.kernel_name))
    print("\nNext:  alyxruntime run train.py   |   alyxruntime shell   |   alyxruntime info")
    print("VS Code / JupyterLab: choose 'Existing Jupyter Server' and paste the same URL.")


def _cells(path):
    if path.endswith(".ipynb"):
        nb = json.load(open(path))
        for c in nb.get("cells", []):
            if c.get("cell_type") == "code":
                yield "".join(c["source"])
    else:
        yield open(path).read()


def cmd_run(a):
    rt = _current()
    if a.code is not None:
        sources = [a.code]
    elif a.file == "-" or (a.file is None and not sys.stdin.isatty()):
        sources = [sys.stdin.read()]
    elif a.file:
        sources = list(_cells(a.file))
    else:
        die("give a file, -c CODE, or pipe code on stdin")
    try:
        for src in sources:
            res = rt.run(src, timeout=a.timeout)
            for p in res.save_images():
                print("[saved plot -> %s]" % p, file=sys.stderr)
            if not res.ok:
                _persist(rt)
                sys.exit(1)
    except KeyboardInterrupt:
        die("interrupted (sent interrupt to remote kernel)", 130)
    except AlyxError as e:
        die(str(e))
    _persist(rt)


def cmd_shell(a):
    import codeop
    rt = _current()
    print("Remote shell on %s  (Ctrl+D to leave)" % rt.base)
    buf = []
    while True:
        try:
            line = input("... " if buf else ">>> ")
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print("\nKeyboardInterrupt")
            buf = []
            continue
        buf.append(line)
        src = "\n".join(buf)
        try:
            if line.strip() and codeop.compile_command(src) is None:
                continue  # statement incomplete, keep reading
        except (SyntaxError, ValueError, OverflowError):
            pass  # %magics, !shell etc: let the remote IPython deal with it
        buf = []
        if not src.strip():
            continue
        try:
            for p in rt.run(src).save_images():
                print("[saved plot -> %s]" % p)
        except KeyboardInterrupt:
            print("\nKeyboardInterrupt")
        except AlyxError as e:
            print("error: %s" % e, file=sys.stderr)
    _persist(rt)


def cmd_info(a):
    rt = _current()
    try:
        print(hardware.format_summary(rt.info()))
    except AlyxError as e:
        die(str(e))


def cmd_status(a):
    st = load_state()
    if not st:
        print("Not connected.")
        return
    rt = Runtime.from_state(st)
    try:
        rt.ping()
        print("Connected to %s\n  kernel: %s" % (rt.base, (rt.kernel_id or "none")[:8]))
    except AlyxError as e:
        print("Saved session for %s but it is not reachable: %s" % (rt.base, e))
        sys.exit(1)


def cmd_restart(a):
    rt = _current()
    try:
        rt.restart()
    except AlyxError as e:
        die(str(e))
    print("Kernel restarted (variables cleared).")


def cmd_upload(a):
    rt = _current()
    try:
        print("uploaded -> " + rt.upload(a.local, a.remote))
    except (AlyxError, OSError) as e:
        die(str(e))


def cmd_download(a):
    rt = _current()
    try:
        print("saved -> %s" % rt.download(a.remote, a.local))
    except (AlyxError, OSError) as e:
        die(str(e))


def cmd_disconnect(a):
    st = load_state()
    if st and a.kill_kernel:
        rt = Runtime.from_state(st)
        rt.shutdown()
    clear_state()
    print("Disconnected.")


def cmd_stream(a):
    from .server import serve
    try:
        serve(allowed_ip=a.allowed_ip, host=a.host, port=a.port, token=a.token, root_dir=a.root_dir,
              tls_cert=a.tls_cert, tls_key=a.tls_key, allow_any=a.allow_any, public_host=a.public_host,
              tunnel=a.tunnel, tunnel_token=a.tunnel_token, public_url=a.public_url,
              auto_install=a.install_cloudflared, gpus=a.gpus)
    except ValueError as e:
        die(str(e))


def cmd_ui(a):
    from .webui import serve_ui
    serve_ui(port=a.port, open_browser=not a.no_open)


# ------------------------------------------------------------------ parser
def build_parser():
    p = argparse.ArgumentParser(prog="alyxruntime",
                                description="Use another computer's CPU/GPU as your Jupyter runtime.")
    p.add_argument("--version", action="version", version="alyxruntime " + __version__)
    sub = p.add_subparsers(dest="cmd", metavar="<command>")
    sub.required = True

    c = sub.add_parser("connect", help="connect to a runtime shared with `stream`")
    c.add_argument("url", help="e.g. https://host:8765/?token=XXXX")
    c.add_argument("--token", help="access token (or put it in the URL / $ALYX_TOKEN)")
    c.add_argument("--insecure", action="store_true", help="skip TLS verification (self-signed certs)")
    c.add_argument("--kernel", default="python3", help="kernelspec name (default python3)")
    c.set_defaults(fn=cmd_connect)

    s = sub.add_parser("stream", help="share THIS machine's CPU/GPU as a runtime")
    s.add_argument("--allowed_ip", "--allowed-ip", nargs="+", action="extend", metavar="IP",
                   help="client IP(s) or CIDR range(s) allowed to connect, e.g. 203.0.113.7 10.0.0.0/24; "
                        "or the word 'all' to allow any IP (token is then the only protection)")
    s.add_argument("--allow_any", action="store_true", help="accept any IP (token is the only protection)")
    s.add_argument("--no-tunnel", dest="tunnel", action="store_false",
                   help="don't use Cloudflare; listen directly on --host:--port (you handle NAT/TLS)")
    s.add_argument("--tunnel-token", help="run a NAMED Cloudflare tunnel (stable hostname) with this token; "
                   "needs --public-url and --port")
    s.add_argument("--public-url", help="the https URL of your named tunnel, e.g. https://gpu.example.com")
    s.add_argument("--install-cloudflared", action="store_true",
                   help="download cloudflared automatically if it's missing (no prompt)")
    s.add_argument("--port", type=int, help="local port (default: random with tunnel, 8765 with --no-tunnel)")
    s.add_argument("--host", default="0.0.0.0", help="interface to bind with --no-tunnel (default all)")
    s.add_argument("--gpus", help="only share these GPU indices, e.g. 0,1 (or 'none' for CPU only); default: all")
    s.add_argument("--token", help="use a fixed token instead of a random one")
    s.add_argument("--root-dir", help="working directory exposed to the client (default: cwd)")
    s.add_argument("--tls-cert", help="PEM certificate to serve HTTPS")
    s.add_argument("--tls-key", help="PEM private key for --tls-cert")
    s.add_argument("--public-host", help="hostname/IP to print in the connect URL (with --no-tunnel)")
    s.set_defaults(fn=cmd_stream)

    r = sub.add_parser("run", help="run a .py/.ipynb file or code on the remote runtime")
    r.add_argument("file", nargs="?", help="script, notebook, or - for stdin")
    r.add_argument("-c", "--code", help="code string to run")
    r.add_argument("--timeout", type=float, help="seconds before interrupting")
    r.set_defaults(fn=cmd_run)

    for name, fn, h in (("shell", cmd_shell, "interactive Python prompt on the remote runtime"),
                        ("info", cmd_info, "show remote CPU/RAM/GPU"),
                        ("status", cmd_status, "show current connection"),
                        ("restart", cmd_restart, "restart the remote kernel")):
        sub.add_parser(name, help=h).set_defaults(fn=fn)

    u = sub.add_parser("upload", help="copy a local file to the host")
    u.add_argument("local"); u.add_argument("remote", nargs="?")
    u.set_defaults(fn=cmd_upload)
    d = sub.add_parser("download", help="copy a file from the host")
    d.add_argument("remote"); d.add_argument("local", nargs="?")
    d.set_defaults(fn=cmd_download)

    ui = sub.add_parser("ui", help="open the Colab-style notebook web UI in your browser")
    ui.add_argument("--port", type=int, default=8899)
    ui.add_argument("--no-open", action="store_true", help="don't open the browser automatically")
    ui.set_defaults(fn=cmd_ui)

    x = sub.add_parser("disconnect", help="forget the saved connection")
    x.add_argument("--kill-kernel", action="store_true", help="also shut down the remote kernel")
    x.set_defaults(fn=cmd_disconnect)
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
