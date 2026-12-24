"""Local deployment values. No command argument or QQ message sets these paths."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys


REPO = Path(__file__).resolve().parent.parent


def _directory(key: str, fallback: Path) -> Path:
    root = Path(os.environ.get(key) or fallback).expanduser()
    if not root.is_absolute() or ".." in root.parts or not root.name:
        raise ValueError(f"{key} must name an absolute subdirectory")
    return root


_DEFAULT = Path.home() / ".local" / "share" / "qq-codex-bridge"
JOBS = _directory("CODEX_BRIDGE_ROOT", _DEFAULT / "jobs")
STATE = _directory("CODEX_BRIDGE_STATE", Path.home() / ".local" / "state" / "qq-codex-bridge")
CODEX_HOME = _directory("CODEX_HOME", Path.home() / ".codex")
ANSWER = "answer.txt"


def attachments_enabled() -> bool:
    return os.environ.get("CODEX_BRIDGE_ATTACHMENTS") == "1"


def front_home() -> Path:
    return _directory("FRONT_HOME", _DEFAULT)


def owner() -> str:
    value = os.environ.get("QQ_OWNER_OPENID", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("Set QQ_OWNER_OPENID to a single private-chat user ID")
    return value


def check_worker_config():
    """Only SSH entry points may load local configuration, never module imports."""
    library = str(REPO / "qq-mcp")
    if library not in sys.path:
        sys.path.insert(0, library)
    from public_config import load_env, verify_home

    load_env()
    if os.environ.get("QQ_MUSE_ENABLED") == "1":
        raise SystemExit("Use a dedicated Codex gateway for the worker and desktop relay")
    owner()
    verify_home()


def ssh_alias() -> str:
    alias = os.environ.get("CODEX_BRIDGE_SSH", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", alias):
        raise ValueError("Set CODEX_BRIDGE_SSH to an OpenSSH host alias")
    return alias


def remote_command(mode: str) -> str:
    # Only a trusted SSH alias and a constrained repo location are configurable.
    root = os.environ.get("CODEX_BRIDGE_REMOTE_DIR") or "~/qq-codex-bridge"
    if not re.fullmatch(r"~?/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*", root):
        raise ValueError("Invalid CODEX_BRIDGE_REMOTE_DIR")
    entry = {"worker": "server.py serve", "check": "server.py status",
             "desktop": "desktop_relay.py"}[mode]
    return f"cd {root}/mobile_codex && exec python3 -I -B -u {entry}"
