"""Opaque file handles shared by the QQ gateway and the SSH transfer helper."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
import unicodedata

MAX = 100 * 1024**2
CHUNK = 256 * 1024
TTL = 24 * 3600
QUOTA = 1024**3
HANDLE = re.compile(r"[a-f0-9]{40}")


def home():
    return Path(os.environ.get("FRONT_HOME") or
                Path.home() / ".local/share/qq-codex-bridge").expanduser().absolute()


def check(condition):
    if not condition:
        raise ValueError("invalid or expired QQ transfer")


def safe_name(name):
    check(isinstance(name, str) and 1 <= len(name.encode()) <= 180)
    check(name.strip(". ") == name and not any(
        c in '/\\:*?"<>|' or unicodedata.category(c).startswith("C") for c in name))
    check(not re.search(r"(?i)(^id_(?:rsa|ed25519)|password|secret|credential|"
                        r"\.(?:key|pem|p12|pfx|env)$|^(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|$))", name))
    return name


def _private(path):
    st = path.lstat()
    check(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    if os.name == "posix":
        check(st.st_uid == os.getuid() and not st.st_mode & 0o077)
    return st.st_size


@contextmanager
def locked(out):
    """On the VPS use a directory lock, also shared by the independent SSH process."""
    root = Path(out).absolute() / "originals"
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    check(root.resolve() == root)
    if os.name != "posix":  # Windows only runs synthetic offline tests here.
        yield root
        return
    import fcntl
    info = root.stat()
    check(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield root
    finally:
        os.close(fd)


def _collect(root):
    now, used = time.time(), 0
    keys = {p.stem for p in root.iterdir() if HANDLE.fullmatch(p.stem)}
    for key in keys:
        record = root / (key + ".json")
        blob = root / (key + ".blob")
        part = root / (key + ".part")
        # All writers hold the same lock. An incomplete pair cannot be in flight.
        if part.is_file() and not part.is_symlink():
            part.unlink()
        entries = {p: _private(p) for p in (record, blob) if p.is_file()}
        expired = len(entries) != 2 or any(now - p.stat().st_mtime >= TTL for p in entries)
        if not expired:
            try:
                expiry = json.loads(record.read_bytes())["expires"] if entries[record] <= 4096 else None
                expired = type(expiry) is not int or expiry <= now
            except (KeyError, TypeError, ValueError):
                expired = True
        if expired:
            for entry in entries:
                entry.unlink()
        else:
            used += sum(entries.values())
    return used


def cleanup():
    """Run periodically, even when clients stop uploading or listing files."""
    for area in ("inbox-media", "outbox-media"):
        out = home() / area
        if out.is_dir():
            with locked(out) as root:
                _collect(root)


def meta(root, key):
    check(isinstance(key, str) and HANDLE.fullmatch(key))
    record = root / (key + ".json")
    check(_private(record) <= 4096)
    item = json.loads(record.read_bytes())
    check(item["upload_id"] == key and item["complete"] is True and item["expires"] > time.time())
    safe_name(item["filename"])
    check(0 < item["size"] == _private(record.with_suffix(".blob")) <= MAX)
    return item


def stage(out, filename, source, size=None, digest=None):
    """Publish only a complete, size-bounded file. Never use a display name as a path."""
    safe_name(filename)
    check(size is None or type(size) is int and 0 < size <= MAX)
    key = secrets.token_hex(20)
    with locked(out) as root:
        available = min(MAX, QUOTA - _collect(root))
        check(available > 0 and (size is None or size <= available))
        blob = root / (key + ".blob")
        partial = root / (key + ".part")
        record = root / (key + ".json")
        try:
            sha, count = hashlib.sha256(), 0
            with partial.open("xb") as dst:
                partial.chmod(0o600)
                while buf := source.read(CHUNK):
                    count += len(buf)
                    check(count <= available and (size is None or count <= size))
                    sha.update(buf)
                    dst.write(buf)
                dst.flush()
                os.fsync(dst.fileno())
            check(count and (size is None or count == size))
            check(digest is None or sha.hexdigest() == digest)
            receipt = dict(upload_id=key, filename=filename, size=count, complete=True,
                           sha256=sha.hexdigest(), expires=int(time.time()) + TTL)
            partial.replace(blob)
            with partial.open("xb") as dst:
                partial.chmod(0o600)
                dst.write(json.dumps(receipt).encode())
                dst.flush()
                os.fsync(dst.fileno())
            partial.replace(record)
            return receipt
        finally:
            partial.unlink(missing_ok=True)
            if not record.exists():
                blob.unlink(missing_ok=True)


@contextmanager
def verified(out, key):
    with locked(out) as root:
        item = meta(root, key)
        source = (root / (key + ".blob")).open("rb")
    with source:
        check(hashlib.file_digest(source, "sha256").hexdigest() == item["sha256"])
        source.seek(0)
        yield item, source


def prepare(out, item, sniff=None, *, allow_path=False):
    """Only an opaque staged upload may become a native QQ file."""
    check(not allow_path and not (set(item) - {"kind", "delivery", "upload_id", "filename"}))
    check(item.get("delivery", "native") == "native" and item.get("kind", "file") == "file")
    with locked(out) as root:
        receipt = meta(root, item["upload_id"])
    check(item.get("filename", receipt["filename"]) == receipt["filename"])
    return {"type": "file", "upload_id": receipt["upload_id"], "filename": receipt["filename"]}


def serve(mode, src, dst):
    from public_config import verify_home
    inbound = verify_home() / "inbox-media"
    if mode == "list":
        with locked(inbound) as root:
            _collect(root)
            files = [meta(root, p.stem) for p in root.glob("*.json") if HANDLE.fullmatch(p.stem)]
        dst.write(json.dumps(files).encode() + b"\n")
        return
    header = json.loads(src.readline(4097))
    if mode == "put":
        check(isinstance(header.get("sha256"), str) and type(header.get("size")) is int)
        item = stage(home() / "outbox-media", header["filename"], src, header["size"], header["sha256"])
        dst.write(json.dumps(item).encode() + b"\n")
    elif mode == "get":
        with verified(inbound, header["upload_id"]) as (item, source):
            dst.write(json.dumps(item).encode() + b"\n")
            while buf := source.read(CHUNK):
                dst.write(buf)
    else:
        raise ValueError("unsupported operation")


if __name__ == "__main__":
    os.umask(0o077)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from public_config import load_env
    load_env()
    try:
        serve(sys.argv[1], sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        sys.exit("Transfer unavailable. Check the file handle, size, name and storage quota.")
