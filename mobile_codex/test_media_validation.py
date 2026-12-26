"""Validate real copies in isolated child processes, without SSH or bot credentials."""

import hashlib
from io import BytesIO
import wave
import zipfile

import pytest

import desktop_media as media


def verify(path, code=None, digest=None):
    digest = digest or hashlib.sha256(path.read_bytes()).hexdigest()
    if code is None:
        media.validate(path, digest)
        return
    with pytest.raises(media.Invalid) as exc:
        media.validate(path, digest)
    assert exc.value.code == code


def test_real_image_mismatch_and_damage(tmp_path):
    image = pytest.importorskip("PIL.Image")
    photo = tmp_path / "plot.png"
    image.new("RGB", (12, 9), "#115588").save(photo)
    verify(photo)
    verify(photo, 16, "0" * 64)
    mismatch = tmp_path / "plot.jpg"
    mismatch.write_bytes(photo.read_bytes())
    verify(mismatch, 11)
    photo.write_bytes(photo.read_bytes()[:-5])
    verify(photo, 11)


def test_real_pdf_and_incomplete_copy(tmp_path):
    pdf = pytest.importorskip("pypdf")
    writer = pdf.PdfWriter()
    writer.add_blank_page(width=144, height=144)
    doc = tmp_path / "report.pdf"
    with doc.open("wb") as output:
        writer.write(output)
    verify(doc)
    doc.write_bytes(doc.read_bytes()[:-20])
    verify(doc, 11)


def test_word_package_and_embedded_macro(tmp_path):
    pytest.importorskip("defusedxml")
    doc = tmp_path / "notes.docx"
    with zipfile.ZipFile(doc, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<Types><Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        z.writestr(
            "_rels/.rels", '<Relationships><Relationship Target="word/document.xml"/></Relationships>'
        )
        z.writestr("word/document.xml", "<document><body>Example</body></document>")
    verify(doc)
    with zipfile.ZipFile(doc, "a") as z:
        z.writestr("word/vbaProject.bin", b"synthetic data")
    verify(doc, 18)
    doc.write_bytes(b"not an Office file")
    verify(doc, 11)


def test_text_and_local_reference(tmp_path):
    doc = tmp_path / "memo.txt"
    doc.write_text("统计结果 3.14159，https://example.org/results\n", encoding="utf8")
    verify(doc)
    doc.write_text("保存在 D:/project/private/report.pdf", encoding="utf8")
    verify(doc, 13)
    doc.write_bytes(b"password=synthetic-example")
    verify(doc, 13)


def test_pcm_audio(tmp_path):
    content = BytesIO()
    with wave.open(content, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0" * 1600)
    doc = tmp_path / "sound.wav"
    doc.write_bytes(content.getvalue())
    verify(doc)
    doc.write_bytes(doc.read_bytes()[:-100])
    verify(doc, 11)
