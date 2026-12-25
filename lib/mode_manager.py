#!/usr/bin/env python3
"""
Mode manager and secure runtime directory helper for linux-reader-writer.

Modes:
  - local:  Offline-only (Piper TTS + faster-whisper STT)
  - hybrid: Balanced online-first with offline English fallback (default)
  - api:    Fast BYOK OpenAI/Groq-compatible cloud APIs (clean notice if key missing)

Runtime directory uses $XDG_RUNTIME_DIR/linux-reader-writer (per-user 0700)
with a safe fallback to /tmp/linux-reader-writer-<uid> verified non-symlink and 0700.
"""

import json
import os
import stat
import tempfile

MODES = ("local", "hybrid", "api")
DEFAULT_MODE = "hybrid"

MODE_LABELS = {
    "local": "LOCAL",
    "hybrid": "HYBRID",
    "api": "API",
}

CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".config", "linux-reader-writer")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")


def get_runtime_dir() -> str:
    """Return a private 0700 per-user runtime directory (no predictable shared /tmp races)."""
    uid = os.getuid()
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg and os.path.isdir(xdg):
        st = os.lstat(xdg)
        if not stat.S_ISLNK(st.st_mode) and st.st_uid == uid:
            base = os.path.join(xdg, "linux-reader-writer")
        else:
            base = os.path.join("/tmp", f"linux-reader-writer-{uid}")
    else:
        base = os.path.join("/tmp", f"linux-reader-writer-{uid}")

    if os.path.lexists(base):
        st = os.lstat(base)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            raise RuntimeError(f"Unsafe runtime directory: {base}")
        os.chmod(base, 0o700)
    else:
        os.makedirs(base, mode=0o700, exist_ok=True)
        os.chmod(base, 0o700)
    return base


def get_session_dir() -> str:
    sess = os.path.join(get_runtime_dir(), "session")
    os.makedirs(sess, mode=0o700, exist_ok=True)
    os.chmod(sess, 0o700)
    return sess


def get_mode_file() -> str:
    return os.path.join(get_runtime_dir(), "mode")


def get_page_cache_file() -> str:
    return os.path.join(get_runtime_dir(), "page.json")


def get_dictate_paths() -> dict:
    rd = get_runtime_dir()
    return {
        "pid": os.path.join(rd, "dictate.pid"),
        "lang": os.path.join(rd, "dictate.lang"),
        "paused": os.path.join(rd, "dictate.paused"),
        "pill_pid": os.path.join(rd, "dictate-pill.pid"),
    }


def write_private_file(path: str, content: str):
    """Atomically write text to a file with 0600 permissions inside its parent dir."""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if os.path.islink(path):
        raise RuntimeError(f"Refusing to write through symlink: {path}")
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_private_json(path: str, data: dict):
    write_private_file(path, json.dumps(data, ensure_ascii=False))


def load_config() -> dict:
    """Load optional user config from ~/.config/linux-reader-writer/config.json."""
    if not os.path.isfile(CONFIG_FILE) or os.path.islink(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_mode() -> str:
    """Return active mode: 'local', 'hybrid', or 'api'."""
    env_mode = os.environ.get("LRW_MODE", "").strip().lower()
    if env_mode in MODES:
        return env_mode
    mf = get_mode_file()
    if os.path.isfile(mf) and not os.path.islink(mf):
        try:
            with open(mf, "r", encoding="utf-8") as f:
                val = f.read().strip().lower()
            if val in MODES:
                return val
        except OSError:
            pass
    cfg_mode = str(load_config().get("mode", "")).strip().lower()
    if cfg_mode in MODES:
        return cfg_mode
    return DEFAULT_MODE


def set_mode(mode: str) -> str:
    """Persist active mode ('local', 'hybrid', or 'api')."""
    mode = (mode or "").strip().lower()
    if mode not in MODES:
        raise ValueError(f"Invalid mode '{mode}'. Expected one of: {', '.join(MODES)}")
    write_private_file(get_mode_file(), mode + "\n")
    return mode


def cycle_mode() -> str:
    """Cycle local -> hybrid -> api -> local."""
    cur = get_mode()
    idx = (MODES.index(cur) + 1) % len(MODES)
    return set_mode(MODES[idx])


def mode_label(mode: str = None) -> str:
    m = mode if mode in MODES else get_mode()
    return MODE_LABELS.get(m, "HYBRID")


if __name__ == "__main__":
    import sys

    arg = sys.argv[1].lower() if len(sys.argv) > 1 else "get"
    if arg == "get":
        print(get_mode())
    elif arg == "cycle":
        print(cycle_mode())
    elif arg in MODES:
        print(set_mode(arg))
    else:
        print(f"Usage: mode_manager.py [get|cycle|{'|'.join(MODES)}]", file=sys.stderr)
        sys.exit(1)
