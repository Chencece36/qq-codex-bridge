"""Verify the private staged copy of a user deliverable before giving it to SSH.

Runs in a short-lived local process. Success, rejection reasons and timeouts
are coarse constants. Never forward parser errors, raw paths or file contents.
"""

from __future__ import annotations

import codecs
import hashlib
from pathlib import Path
import re
import struct
import subprocess
import sys
import warnings
import wave
import zipfile

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
if __package__:
    from . import desktop_phone as phone
else:
    import desktop_phone as phone

REASONS = {
    11: "内容与文件格式不符，或文件不完整",
    12: "文件需要密码，无法验证内容",
    13: "检测到受保护的凭据或本地引用",
    14: "当前电脑缺少该格式的校验组件",
    15: "文件完整性校验超时",
    16: "校验期间文件有变化",
    17: "无法安全校验该文件",
    18: "文档含宏或嵌入程序",
}


class Invalid(ValueError):
    def __init__(self, code=11):
        self.code = code
        super().__init__(REASONS[code])


def need(ok, code=11):
    if not ok:
        raise Invalid(code)


def _text_check(text):
    need(
        not (
            phone._CRED.search(text)
            or phone._ASSIGN.search(text)
            or phone._COOKIE.search(text)
            or phone._URL_SECRET.search(text)
        ),
        13,
    )
    # Do not rewrite a document and still call it the original.
    need(not phone._ABS.search(phone._WEB.sub("", text)), 13)


def _text(path):
    with path.open("rb") as f:
        prefix = f.read(4)
    encs = ("utf-16",) if prefix.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for enc in encs:
        try:
            decoder = codecs.getincrementaldecoder(enc)()
            seen = False
            tail = ""
            with path.open("rb") as f:
                while True:
                    data = f.read(128 * 1024)
                    text = decoder.decode(data, final=not data)
                    need(not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text))
                    _text_check(tail + text)
                    seen |= bool(text.strip())
                    tail = (tail + text)[-512:]
                    if not data:
                        break
            need(seen)
            return
        except UnicodeError:
            continue
    raise Invalid()


def _image(path, ext):
    from PIL import Image

    fmt = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".gif": "GIF", ".webp": "WEBP"}[ext]
    with path.open("rb") as f:
        if fmt == "WEBP":
            h = f.read(12)
            need(
                h[:4] == b"RIFF"
                and h[8:12] == b"WEBP"
                and int.from_bytes(h[4:8], "little") + 8 == path.stat().st_size
            )
        else:
            end = {"PNG": b"\x00\x00\x00\x00IEND\xaeB\x60\x82", "GIF": b";", "JPEG": b"\xff\xd9"}[fmt]
            f.seek(-len(end), 2)
            need(f.read() == end)
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(path, formats=[fmt]) as img:
            need(img.format == fmt and min(img.size) > 0)
            img.verify()
        with Image.open(path, formats=[fmt]) as img:
            for i in range(getattr(img, "n_frames", 1)):
                img.seek(i)
                img.load()


def _pdf(path):
    with path.open("rb") as f:
        need(f.read(5) == b"%PDF-")
        f.seek(max(0, path.stat().st_size - 4096))
        need(re.search(rb"startxref\s+\d+\s+%%EOF\s*\Z", f.read()))
    from pypdf import PdfReader

    with path.open("rb") as f:
        pdf = PdfReader(f, strict=True)
        need(not pdf.is_encrypted, 12)
        need(len(pdf.pages) > 0)
        for page in pdf.pages:
            need(page.get("/Type") == "/Page" and page.mediabox.width > 0 and page.mediabox.height > 0)
            stream = page.get_contents()
            if stream is not None:
                stream.get_data()
            annots = page.get("/Annots", [])
            if hasattr(annots, "get_object"):
                annots = annots.get_object()
            for ref in annots or ():
                obj = ref.get_object()
                action = obj.get("/A") if isinstance(obj, dict) else None
                if action:
                    action = action.get_object()
                    need(action.get("/S") not in ("/Launch", "/JavaScript", "/GoToR"), 18)
                    if action.get("/URI"):
                        _text_check(str(action["/URI"]))


def _office(path, ext):
    from defusedxml.ElementTree import fromstring

    parts = {
        ".docx": ("word/document.xml", "document", "wordprocessingml.document"),
        ".xlsx": ("xl/workbook.xml", "workbook", "spreadsheetml.sheet"),
        ".pptx": ("ppt/presentation.xml", "presentation", "presentationml.presentation"),
    }
    ods = {".odt": "text", ".ods": "spreadsheet", ".odp": "presentation"}
    with zipfile.ZipFile(path) as z:
        members = z.infolist()
        names = set(z.namelist())
        need(len(names) == len(members))
        need(sum(m.file_size for m in members) <= 1024**3, 17)
        for item in members:
            need(not item.flag_bits & 1, 12)
            need(
                not item.filename.startswith(("/", "\\"))
                and ".." not in item.filename.replace("\\", "/").split("/")
            )
            need(
                not re.search(
                    r"(?i)(?:vbaProject\.bin|/activeX/|(?:^|/)Basic/|\.exe$|\.dll$)", item.filename
                ),
                18,
            )
        need(z.testzip() is None)
        if ext in parts:
            main, tag, mime = parts[ext]
            need({main, "[Content_Types].xml", "_rels/.rels"} <= names)
            types = fromstring(z.read("[Content_Types].xml"))
            need(
                any(
                    t.get("PartName") == "/" + main
                    and t.get("ContentType", "").endswith(mime + ".main+xml")
                    for t in types
                )
            )
            need(
                any(t.get("Target", "").lstrip("/") == main for t in fromstring(z.read("_rels/.rels")))
            )
        else:
            main, tag = "content.xml", "document-content"
            need(
                z.read("mimetype").strip()
                == ("application/vnd.oasis.opendocument." + ods[ext]).encode()
            )
        for item in members:
            if not item.filename.lower().endswith((".xml", ".rels")):
                continue
            need(item.file_size <= 256 * 1024**2, 17)
            node = fromstring(z.read(item))
            if item.filename == main:
                need(node.tag.rsplit("}", 1)[-1] == tag)
            if item.filename.endswith(".rels"):
                for child in node:
                    if child.get("TargetMode") == "External":
                        _text_check(child.get("Target", ""))
            elif not item.filename.startswith("docProps/"):
                _text_check("".join(node.itertext()))


def _mp4(path):
    def boxes(f, begin, end):
        pos = begin
        while pos < end:
            f.seek(pos)
            size, typ = struct.unpack(">I4s", f.read(8))
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
            elif size == 0:
                size = end - pos
            start = f.tell()
            need(start <= pos + size <= end)
            yield typ, start, pos + size
            pos += size

    with path.open("rb") as f:
        outer = list(boxes(f, 0, path.stat().st_size))
        need(outer and outer[0][0] == b"ftyp" and outer[0][2] - outer[0][1] >= 8)
        need(any(k == b"mdat" and end > start for k, start, end in outer))
        tracks = []
        for kind, a, b in outer:
            if kind == b"moov":
                tracks.extend((i, j) for k, i, j in boxes(f, a, b) if k == b"trak")
        need(any(k == b"mdia" and j > i for a, b in tracks for k, i, j in boxes(f, a, b)))


def _mp3(path):
    size = path.stat().st_size
    with path.open("rb") as f:
        h = f.read(10)
        pos = 0
        if h[:3] == b"ID3":
            need(len(h) == 10 and all(b < 128 for b in h[6:]))
            pos = 10 + sum(x << (7 * (3 - i)) for i, x in enumerate(h[6:]))
            if h[3] == 4 and h[5] & 16:
                pos += 10
        frames = 0
        while pos < size:
            f.seek(pos)
            h = f.read(4)
            if h[:3] == b"TAG" and size - pos == 128:
                break
            if h[:1] == b"\0":
                need(not any(h) and not any(f.read()))
                break
            need(len(h) == 4 and h[0] == 255 and h[1] & 0xE6 == 0xE2)
            version = (h[1] >> 3) & 3
            rate = (h[2] >> 2) & 3
            kb = h[2] >> 4
            need(version != 1 and 0 < kb < 15 and rate < 3)
            hz = (44100, 48000, 32000)[rate] // {3: 1, 2: 2, 0: 4}[version]
            bps = (
                (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
                if version == 3
                else (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
            )[kb] * 1000
            pos += (144 if version == 3 else 72) * bps // hz + ((h[2] >> 1) & 1)
            need(pos <= size)
            frames += 1
        need(frames > 0)


def check(path):
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
        _image(path, ext)
    elif ext == ".pdf":
        _pdf(path)
    elif ext in (".docx", ".pptx", ".xlsx", ".odt", ".ods", ".odp"):
        _office(path, ext)
    elif ext in (".txt", ".md", ".csv", ".tsv"):
        _text(path)
    elif ext == ".mp4":
        _mp4(path)
    elif ext == ".mp3":
        _mp3(path)
    elif ext == ".wav":
        with wave.open(str(path), "rb") as f:
            n = f.getnframes()
            need(n > 0 and f.getframerate() > 0)
            need(len(f.readframes(n)) == n * f.getnchannels() * f.getsampwidth())
    else:
        raise Invalid()


def validate(path, digest):
    """The child validates the exact bytes that will be staged, with a time limit."""
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    try:
        p = subprocess.run(
            [str(python), "-I", "-B", str(HERE / "desktop_media.py"), str(path), digest],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise Invalid(15) from None
    if p.returncode in REASONS:
        raise Invalid(p.returncode)
    need(p.returncode == 0 and p.stdout.strip() == b"checked", 17)


def run():
    path = Path(sys.argv[1])
    try:
        if not 0 < path.stat().st_size <= 100 * 1024**2:
            raise Invalid(16)
        with path.open("rb") as f:
            need(hashlib.file_digest(f, "sha256").hexdigest() == sys.argv[2], 16)
        check(path)
    except Invalid as e:
        return e.code
    except ImportError:
        return 14
    except Exception:
        return 11
    print("checked", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run())
