"""Load the bridge's private user configuration without invoking a shell."""
import hashlib
import os
from pathlib import Path
import re
import stat


def _fingerprint():
    if os.environ.get("QQ_MUSE_ENABLED", "0") not in ("0", "1"):
        raise ValueError("QQ_MUSE_ENABLED must be 0 or 1")
    role = "muse" if os.environ.get("QQ_MUSE_ENABLED") == "1" else "codex"
    parts = [role, os.environ.get("QQ_APP_ID", ""), os.environ.get("QQ_OWNER_OPENID", "")]
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) for value in parts):
        raise ValueError("Configure a single QQ application and private owner")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def verify_home(*, initialize=False):
    """Only the gateway may claim an empty home. Never adopt pre-existing data."""
    digest = _fingerprint()
    home = Path(os.environ["FRONT_HOME"])
    if not home.is_absolute() or ".." in home.parts or not home.name:
        raise ValueError("FRONT_HOME must be an absolute subdirectory")
    if initialize:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not home.exists():
        raise PermissionError("Initialize this FRONT_HOME with the QQ gateway first")
    info = home.lstat()
    if (home.resolve() != home or not stat.S_ISDIR(info.st_mode)
            or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
        raise PermissionError("Expected a private, unredirected FRONT_HOME")
    pin = home / ".identity"
    if initialize and not pin.exists():
        if any(home.iterdir()):
            raise PermissionError("Refusing to bind nonempty storage. Choose an empty FRONT_HOME.")
        # O_EXCL prevents a second gateway from replacing an identity chosen by the first.
        with os.fdopen(os.open(pin, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            f.write(digest)
            f.flush()
            os.fsync(f.fileno())
    if not pin.is_file():
        raise PermissionError("Initialize this FRONT_HOME with the QQ gateway first")
    state = pin.lstat()
    if (not stat.S_ISREG(state.st_mode) or state.st_nlink != 1 or state.st_size != 64
            or (os.name == "posix" and (state.st_uid != os.getuid() or state.st_mode & 0o077))
            or pin.read_bytes() != digest.encode("ascii")):
        raise PermissionError("QQ role, application or owner mismatch. Use a separate FRONT_HOME.")
    return home


def load_env(*, gateway=False):
    names = {"FRONT_HOME", "QQ_APP_ID", "QQ_OWNER_OPENID", "QQ_PROACTIVE", "QQ_MUSE_ENABLED"}
    if gateway:
        names.add("QQ_APP_SECRET")
    config = Path.home() / ".config/qq-codex-bridge/bridge.env"
    if config.is_file():
        info = config.lstat()
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and
                (info.st_uid != os.getuid() or info.st_mode & 0o077)):
            raise PermissionError("bridge.env must be a private file owned by this user")
        for line in config.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() in names and value.strip():
                os.environ.setdefault(name.strip(), value.strip())
    home = Path(os.environ.get("FRONT_HOME") or Path.home() /
                ".local/share/qq-codex-bridge").expanduser()
    if not home.is_absolute() or ".." in home.parts or not home.name:
        raise ValueError("FRONT_HOME must be an absolute subdirectory")
    os.environ["FRONT_HOME"] = str(home)
    if gateway:
        if not os.environ.get("QQ_APP_SECRET"):
            raise ValueError("Missing QQ application credentials")
        verify_home(initialize=True)
    elif (home / ".identity").exists():
        verify_home()
