# NOTE: this file is also sent as source to the remote kernel, so keep it
# self-contained and compatible with old Pythons (no walrus, no f-string "=").
import json
import os
import platform
import shutil
import subprocess


def summary():
    info = {
        "hostname": platform.node(),
        "os": platform.platform(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "ram_gb": None,
        "gpus": [],
    }
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    info["ram_gb"] = round(int(line.split()[1]) / 1024 / 1024, 1)
                    break
    except OSError:
        try:
            import psutil

            info["ram_gb"] = round(psutil.virtual_memory().total / 1024 ** 3, 1)
        except Exception:
            pass
    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            out = subprocess.run(
                [exe, "--query-gpu=index,name,memory.total,driver_version", "--format=csv,noheader"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=10,
            ).stdout
            for line in out.strip().splitlines():
                idx, name, mem, drv = [p.strip() for p in line.split(",")]
                info["gpus"].append({"index": idx, "name": name, "memory": mem, "driver": drv})
            vis = os.environ.get("CUDA_VISIBLE_DEVICES")
            if vis is not None:
                want = [v.strip() for v in vis.split(",") if v.strip()]
                if all(v.isdigit() for v in want):
                    info["gpus"] = [g for g in info["gpus"] if g["index"] in want]
        except Exception:
            pass
    return info


def format_summary(info):
    gpus = info.get("gpus") or []
    gpu_txt = ", ".join("#%s %s (%s)" % (g.get("index", "?"), g["name"], g["memory"]) for g in gpus) or "none detected"
    return "  host:   %s\n  cpu:    %s cores\n  ram:    %s GB\n  gpu:    %s\n  python: %s" % (
        info.get("hostname"), info.get("cpu_count"), info.get("ram_gb"), gpu_txt, info.get("python"))


def remote_snippet():
    """Python source that prints summary() as JSON when run inside a kernel."""
    with open(__file__, "r") as f:
        src = f.read()
    return src + "\nprint(json.dumps(summary()))\n"
