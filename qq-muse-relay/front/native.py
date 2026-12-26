"""QQ C2C native file transport, including multipart upload. No public file server."""
import base64
from contextlib import closing
import hashlib
import http.client
import ipaddress
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit

import qq_transfer as store

CDN = ("qq.com", "qq.com.cn", "qpic.cn", "qlogo.cn", "gtimg.cn")
OBJECT_STORE = ("myqcloud.com", "qq.com")
INLINE = 5 * 1024**2


def target(url, domains):
    store.check(isinstance(url, str) and len(url) <= 16384 and url.isascii()
                and not any(ord(c) <= 32 or c in "#\\\x7f" for c in url))
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    store.check(parsed.scheme == "https" and parsed.netloc.lower() in (host, host + ":443")
                and any(host == d or host.endswith("." + d) for d in domains)
                and parsed.path.startswith("/") and not parsed.path.startswith("//"))
    return host, parsed.path + (("?" + parsed.query) if parsed.query else "")


class _HTTPS(http.client.HTTPSConnection):
    def connect(self):
        # Connect to a checked address while keeping the original TLS and Host name.
        records = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        for family, _, _, _, addr in records:
            ip = ipaddress.ip_address(addr[0])
            store.check(family in (socket.AF_INET, socket.AF_INET6) and ip.is_global
                        and not ip.is_multicast and not ip.is_reserved and not getattr(ip, "ipv4_mapped", None))
        for family, socktype, proto, _, addr in records[:4]:
            with socket.socket(family, socktype, proto) as raw:
                raw.settimeout(self.timeout)
                try:
                    raw.connect(addr)
                except OSError:
                    continue
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
        raise ConnectionError("QQ media unavailable")


def download(attachment):
    """Only for verified private gateway events. Ignore message text and supplied paths."""
    url = attachment["url"]
    filename = attachment.get("filename") or attachment.get("file_name") or "attachment.bin"
    store.safe_name(filename)
    expected = int(attachment.get("size") or 0)
    store.check(0 <= expected <= store.MAX)
    if url.startswith("http://"):
        url = "https://" + url[7:]
    for _ in range(4):
        host, resource = target(url, CDN)
        with closing(_HTTPS(host, timeout=30, context=ssl.create_default_context())) as conn:
            conn.request("GET", resource, headers={"Accept-Encoding": "identity"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.getheader("Location") or "")
                    continue
                store.check(response.status == 200)
                length = int(response.getheader("Content-Length") or 0)
                store.check(0 <= length <= store.MAX and not (expected and length and expected != length))
                return store.stage(store.home() / "inbox-media", filename, response, expected or length or None)
    raise ValueError("too many media redirects")


def _chunks(stream, size):
    while size:
        part = stream.read(min(size, store.CHUNK))
        store.check(part)
        size -= len(part)
        yield part


def _part(url, stream, size):
    host, path = target(url, OBJECT_STORE)
    store.check("?" in path)
    digest = hashlib.md5(usedforsecurity=False)
    with closing(_HTTPS(host, timeout=45, context=ssl.create_default_context())) as conn:
        conn.putrequest("PUT", path)
        conn.putheader("Content-Length", str(size))
        conn.endheaders()
        for data in _chunks(stream, size):
            conn.send(data)
            digest.update(data)
        with conn.getresponse() as reply:
            store.check(200 <= reply.status < 300)
    return digest.hexdigest()


def _multipart(post, base, f, size, name, file_type=4):
    # QQ requires these three legacy checksums for negotiation. Integrity at both
    # private storage endpoints is checked separately using the full SHA-256 digest.
    md5 = hashlib.md5(usedforsecurity=False)
    sha1 = hashlib.sha1(usedforsecurity=False)
    prefix = hashlib.md5(usedforsecurity=False)
    remaining = 10_002_432
    for buf in _chunks(f, size):
        md5.update(buf)
        sha1.update(buf)
        prefix.update(buf[:remaining])
        remaining = max(0, remaining - len(buf))
    f.seek(0)
    plan = post(base + "/upload_prepare", dict(file_name=name, file_type=file_type, file_size=size,
                md5=md5.hexdigest(), sha1=sha1.hexdigest(), md5_10m=prefix.hexdigest()))
    uid, block = plan["upload_id"], int(plan["block_size"])
    store.check(isinstance(uid, str) and uid and 0 < block <= store.MAX)
    parts = sorted(plan["parts"], key=lambda p: int(p["index"]))
    store.check(0 < len(parts) == (size + block - 1) // block <= 10000)
    for i, part in enumerate(parts, 1):
        store.check(int(part["index"]) == i)
        length = min(block, size - (i - 1) * block)
        digest = _part(part["presigned_url"], f, length)
        for attempt in range(4):
            try:
                post(base + "/upload_part_finish", dict(upload_id=uid, part_index=i,
                                                        block_size=length, md5=digest))
                break
            except Exception as exc:
                if getattr(exc, "code", None) != 40093001 or attempt == 3:
                    raise
                time.sleep(1)
    return post(base + "/files", {"upload_id": uid})


def _media_type(name, size, stream):
    """Preview only supported formats whose signature matches the verified original."""
    ext = name.rsplit(".", 1)[-1].lower()
    head = stream.read(16)
    stream.seek(0)
    if ext == "mp4":
        store.check(head[4:8] == b"ftyp")
        return 2
    signatures = {"jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",),
                  "png": (b"\x89PNG\r\n\x1a\n",), "gif": (b"GIF87a", b"GIF89a")}
    if ext in signatures and size <= 30 * 1024**2:
        store.check(head.startswith(signatures[ext]))
        return 1
    return 4


def upload(post, base, bubble):
    store.check(bubble.get("type") == "file" and set(bubble) == {"type", "upload_id", "filename"})
    with store.verified(store.home() / "outbox-media", bubble["upload_id"]) as (item, stream):
        name = item["filename"]
        store.check(bubble["filename"] == name)
        kind = _media_type(name, item["size"], stream)
        if item["size"] < INLINE:
            data = base64.b64encode(stream.read()).decode("ascii")
            payload = dict(file_type=kind, file_data=data, srv_send_msg=False)
            if kind == 4:
                payload["file_name"] = name
            result = post(base + "/files", payload)
        else:
            result = _multipart(post, base, stream, item["size"], name, kind)
        info = result.get("file_info")
        store.check(isinstance(info, str) and info)
        return info
