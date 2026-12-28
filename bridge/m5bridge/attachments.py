"""Convert uploads to bounded model inputs. Never open a user-supplied path."""

import base64
import io
from pathlib import Path
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring
from openpyxl import load_workbook
from PIL import Image, ImageOps
from pypdf import PdfReader

MAX_BYTES = 16 * 1024**2
MAX_TEXT = 24000


def office(stream, suffix):
    with ZipFile(stream) as archive:
        if len(archive.infolist()) > 2000 or sum(f.file_size for f in archive.infolist()) > 48 * 1024**2:
            raise ValueError("Слишком большой документ Office")
        if suffix == ".docx":
            tree = fromstring(archive.read("word/document.xml"))
            for para in tree.findall(".//{*}p"):
                yield "".join(t.text or "" for t in para.findall(".//{*}t"))
            return
    book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in book.worksheets:
            yield "# " + sheet.title
            if (sheet.max_column or 0) > 128 or (sheet.max_row or 0) > 3000:
                yield "[первые 3000 строк и 128 столбцов]"
            for row in sheet.iter_rows(
                values_only=True, max_row=3000, max_col=min(sheet.max_column or 128, 128)
            ):
                if any(c is not None for c in row):
                    yield "\t".join("" if c is None else str(c) for c in row).rstrip()
    finally:
        book.close()


def extract(name, data):
    if not data or len(data) > MAX_BYTES:
        raise ValueError("Пустой или слишком большой файл")
    name = Path(name.replace("\\", "/")).name[-160:]
    suffix = Path(name).suffix.lower()
    item = {"name": name, "size": len(data)}
    stream = io.BytesIO(data)
    if suffix in (".png", ".jpg", ".jpeg", ".webp"):
        with Image.open(stream, formats=["PNG", "JPEG", "WEBP"]) as image:
            if image.width * image.height > 24000000:
                raise ValueError("Предел изображения — 24 Мп")
            image.thumbnail((2048, 2048))
            out = io.BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(out, "JPEG", quality=91)
            item["image"] = "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
        return item
    if suffix in (".xlsx", ".docx"):
        lines = office(stream, suffix)
    elif suffix == ".pdf":
        pdf = PdfReader(stream)
        if pdf.is_encrypted:
            raise ValueError("Снимите пароль с PDF")
        if len(pdf.pages) > 80:
            item["shortened"] = True
        lines = (page.extract_text() for page in pdf.pages[:80])
    elif suffix in (".txt", ".json", ".csv", ".md", ".tsv", ".log", ".xml", ".py", ".js", ".yaml", ".yml"):
        if b"\x00" in data:
            raise ValueError("Нужен текст UTF-8 или Windows-1251")
        try:
            lines = [data.decode("utf-8-sig")]
        except UnicodeDecodeError:
            lines = [data.decode("cp1251")]
    else:
        raise ValueError("Формат файла не поддерживается")
    buf = io.StringIO()
    for line in lines:
        if line:
            buf.write(line + "\n")
        if buf.tell() > MAX_TEXT:
            item["shortened"] = True
            break
    item["text"] = buf.getvalue()[:MAX_TEXT].strip()
    if not item["text"]:
        raise ValueError("Нет читаемого текста. Для скана приложите изображение страницы")
    return item
