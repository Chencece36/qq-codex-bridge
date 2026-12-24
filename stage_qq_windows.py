"""Stage or retrieve original files over an existing OpenSSH alias. This never sends a QQ message."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

LIMIT = 100 * 1024**2


def ssh_args(operation):
    scripts = {"put": "qq-mcp/qq_transfer.py put", "get": "qq-mcp/qq_transfer.py get",
               "list": "qq-mcp/qq_transfer.py list", "muse": "qq-muse-relay/muse.py serve"}
    alias = os.environ.get("CODEX_BRIDGE_SSH", "")
    remote = os.environ.get("CODEX_BRIDGE_REMOTE_DIR", "~/qq-codex-bridge")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", alias):
        raise ValueError("set CODEX_BRIDGE_SSH to an OpenSSH alias")
    if not re.fullmatch(r"~?/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*", remote):
        raise ValueError("invalid remote directory")
    ssh = str(Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe") if os.name == "nt" else "ssh"
    return [ssh, "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", alias,
            f"cd {remote} && exec python3 -I -B {scripts[operation]}"]


def exchange(operation, src, dst):
    src.seek(0)
    subprocess.run(ssh_args(operation), stdin=src, stdout=dst, stderr=subprocess.DEVNULL,
                   timeout=2100, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    dst.seek(0)


def put(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path.absolute()
            or getattr(info, "st_file_attributes", 0) & 0x400 or not 0 < info.st_size <= LIMIT):
        raise ValueError("invalid attachment")
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst, path.open("rb") as f:
        if not os.path.samestat(info, os.fstat(f.fileno())):
            raise ValueError("changed file")
        header = {"filename": path.name, "size": info.st_size,
                  "sha256": hashlib.file_digest(f, "sha256").hexdigest()}
        src.write(json.dumps(header).encode() + b"\n")
        f.seek(0)
        shutil.copyfileobj(f, src)
        exchange("put", src, dst)
        result = json.loads(dst.read(4096))
        if result.get("complete") is not True or any(result.get(k) != v for k, v in header.items()):
            raise ValueError("invalid transfer receipt")
        return result


def retrieve(key=None, output=None):
    """A destination must be explicitly chosen. Never open downloaded content."""
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dst:
        if key is None:
            exchange("list", src, dst)
            return json.load(dst)
        if not re.fullmatch(r"[a-f0-9]{40}", key):
            raise ValueError("bad file handle")
        src.write(json.dumps({"upload_id": key}).encode() + b"\n")
        exchange("get", src, dst)
        meta = json.loads(dst.readline(4097))
        start = dst.tell()
        if (meta.get("upload_id") != key or not 0 < meta["size"] <= LIMIT
                or dst.seek(0, 2) - start != meta["size"]):
            raise ValueError("unexpected file")
        dst.seek(start)
        sha = hashlib.sha256()
        while chunk := dst.read(256 * 1024):
            sha.update(chunk)
        if sha.hexdigest() != meta["sha256"]:
            raise ValueError("integrity mismatch")
        dst.seek(start)
        with output.open("xb") as f:
            shutil.copyfileobj(dst, f)
        return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path)
    parser.add_argument("--list", action="store_true", help="list stored inbound QQ files")
    parser.add_argument("--get", nargs=2, metavar=("HANDLE", "NEW_PATH"))
    args = parser.parse_args()
    if sum(map(bool, (args.file, args.list, args.get))) != 1:
        parser.error("choose a file, --list, or --get HANDLE NEW_PATH")
    if args.file:
        result = put(args.file)
    elif args.get:
        result = retrieve(args.get[0], Path(args.get[1]))
    else:
        result = retrieve()
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError):
        sys.exit("QQ staging failed. Check your SSH alias, input, quota and destination.")
