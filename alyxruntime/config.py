import json
import os
from pathlib import Path


def home() -> Path:
    p = Path(os.environ.get("ALYX_HOME", Path.home() / ".alyxruntime"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def _state_path() -> Path:
    return home() / "session.json"


def load_state():
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return None


def save_state(state: dict) -> None:
    # holds the access token, so make it owner-readable only
    fd = os.open(_state_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=2)


def clear_state() -> None:
    try:
        _state_path().unlink()
    except OSError:
        pass
