"""Read a document or an image into text.

Word, other OpenDocument files, and plain text stay off the GPU. An ODT
keeps its own words and leaves each picture for GLM-OCR where that picture
sits in the file. Older Office files, slides, and spreadsheets are converted
to PDF first. A PDF keeps its own words and leaves each picture for GLM-OCR,
in reading order. Any raster image Pillow can open is drawn as PNG and read
with OCR. Qwen and GLM-OCR do not fit on the card together, so the caller
runs them one after the other.
"""

import io
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET


# A document call may run for two hours. There is no file-size cap.
EXTRACTION_TIMEOUT = 2 * 60 * 60
OCR_PAGE_CAP = 8
_PAGE_CHARS = 20
_IMAGE_BYTES = 15_000

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_DRAW = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}"
_XLINK = "{http://www.w3.org/1999/xlink}"
_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"

_IMAGE_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "tif": "image/tiff",
    "tiff": "image/tiff",
    "bmp": "image/bmp",
}
_DIRECT_IMAGE = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/tiff"}
_TEXT_SUFFIX = {"txt", "text", "md", "csv", "tsv", "log"}
_HTML_SUFFIX = {"html", "htm", "xhtml"}
_OFFICE_SUFFIX = {
    "doc",
    "dot",
    "docm",
    "ppt",
    "pptx",
    "pps",
    "ppsx",
    "pot",
    "potx",
    "xls",
    "xlsx",
    "xlsm",
    "xlt",
    "xltx",
    "odp",
    "fodp",
    "ods",
    "fods",
    "rtf",
    "wpd",
}
_PIL_SKIP = {
    ".pdf",
    ".ps",
    ".eps",
    ".mpeg",
    ".mpg",
    ".h5",
    ".hdf",
    ".grib",
    ".bufr",
    ".fits",
    ".fit",
    ".ftc",
    ".ftu",
}


class Prepared:
    def __init__(self, kind, blocks, page_count, truncated):
        self.kind = kind
        self.blocks = blocks
        self.page_count = page_count
        self.truncated = truncated

    @property
    def needs_ocr(self):
        return any(block[0] == "ocr" for block in self.blocks)


def prepare(raw, filename=""):
    """Split one uploaded file into text blocks and images that still need OCR."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise ValueError("The file is empty")
    kind = sniff(raw, filename)
    if kind == "docx":
        text, pictures = _office_text(raw, "word/document.xml", _docx_paragraphs, "word/media/")
        return _with_pictures("docx", text, pictures, page_count=1)
    if kind == "odt":
        return _odt(raw)
    if kind == "pdf":
        return _pdf(raw)
    if kind == "text":
        return Prepared("text", [("text", _plain(raw).strip())], 1, False)
    if kind == "html":
        return Prepared("html", [("text", _html_text(raw))], 1, False)
    if kind == "image":
        return _raster(raw, filename)
    if kind == "office":
        return _via_libreoffice(raw, filename)
    raise ValueError("This file is not a document or an image that this computer can open")


def sniff(raw, filename=""):
    if raw[:4] == b"%PDF":
        return "pdf"
    if raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:3] == b"\xff\xd8\xff" or raw[:6] in {b"GIF87a", b"GIF89a"}:
        return "image"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image"
    if raw[:4] in {b"II*\x00", b"MM\x00*"}:
        return "image"
    if _is_bmp(raw) or raw.startswith(b"\x00\x00\x01\x00") or raw.startswith(b"\x00\x00\x02\x00"):
        return "image"
    if raw.startswith(b"{\\rtf"):
        return "office"
    if raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "office"
    suffix = _suffix(filename)
    if suffix in _pil_suffixes() and not raw.startswith(b"PK"):
        return "image"
    if raw.startswith(b"PK"):
        return _zip_kind(raw)
    if suffix == "pdf":
        return "pdf"
    if suffix in {"docx", "docm"}:
        return "docx"
    if suffix in {"odt", "ott", "fodt"}:
        return "odt"
    if suffix in _TEXT_SUFFIX or (not suffix and _looks_like_text(raw)):
        return "text"
    if suffix in _HTML_SUFFIX or raw.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
        return "html"
    if suffix in _OFFICE_SUFFIX:
        return "office"
    if suffix in _pil_suffixes():
        return "image"
    return ""


def assemble(prepared, reader):
    """Join native text with OCR. `reader(mime, blob)` is called only for images."""
    parts = []
    ocr_labels = []
    for block in prepared.blocks:
        if block[0] == "text":
            text = block[1].strip()
            if text:
                parts.append(text)
            continue
        _kind, mime, blob, label = block
        text = (reader(mime, blob) or "").strip()
        ocr_labels.append(label)
        if text:
            parts.append(text)
    return "\n\n".join(parts).strip(), ocr_labels


def _with_pictures(kind, text, pictures, page_count):
    blocks = []
    if text.strip():
        blocks.append(("text", text.strip()))
    kept = pictures[:OCR_PAGE_CAP]
    for index, (mime, blob) in enumerate(kept, start=1):
        blocks.append(("ocr", mime, blob, f"image {index}"))
    return Prepared(kind, blocks, page_count, len(pictures) > len(kept))


def _is_bmp(raw):
    if not raw.startswith(b"BM") or len(raw) < 26:
        return False
    size = int.from_bytes(raw[2:6], "little")
    return abs(size - len(raw)) < 32


def _suffix(filename):
    return Path(filename or "").suffix.lower().lstrip(".")


def _pil_suffixes():
    try:
        from PIL import Image
    except ImportError:
        return set(_IMAGE_MIME)
    return {ext.lstrip(".").lower() for ext in Image.registered_extensions() if ext.lower() not in _PIL_SKIP}


def _looks_like_text(raw):
    if not raw or b"\x00" in raw[:4096]:
        return False
    sample = raw[:4096]
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return False
    printable = sum(1 for byte in sample if byte in b"\t\r\n" or 32 <= byte < 127)
    return printable / len(sample) > 0.9


def _zip_kind(raw):
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = set(archive.namelist())
    except zipfile.BadZipFile as exc:
        raise ValueError("The file is not a valid document") from exc
    if "word/document.xml" in names:
        return "docx"
    if "content.xml" in names:
        return "odt"
    if any(name.startswith(("ppt/", "xl/", "word/")) for name in names):
        return "office"
    raise ValueError("This file is not a document or an image that this computer can open")


def _plain(raw):
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.decode("utf-8", "replace")


def _html_text(raw):
    text = _plain(raw)
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"[ \t]+\n", "\n", re.sub(r"[ \t]{2,}", " ", text)).strip()


def _raster(raw, filename):
    mime = _image_mime(raw, filename)
    if mime in _DIRECT_IMAGE:
        return Prepared("image", [("ocr", mime, bytes(raw), "image")], 1, False)
    frames, truncated = _png_frames(raw)
    blocks = [("ocr", "image/png", blob, f"image {index}") for index, blob in enumerate(frames, start=1)]
    return Prepared("image", blocks, len(frames) or 1, truncated)


def _png_frames(raw):
    from PIL import Image, ImageSequence

    try:
        image = Image.open(io.BytesIO(raw))
    except Exception as exc:
        raise ValueError("This image could not be opened") from exc
    frames = []
    truncated = False
    for index, frame in enumerate(ImageSequence.Iterator(image)):
        if index >= OCR_PAGE_CAP:
            truncated = True
            break
        if frame.mode not in {"RGB", "L"}:
            frame = frame.convert("RGB")
        buf = io.BytesIO()
        frame.save(buf, format="PNG")
        frames.append(buf.getvalue())
    if not frames:
        raise ValueError("This image could not be opened")
    return frames, truncated


def _via_libreoffice(raw, filename):
    if shutil.which("libreoffice") is None and shutil.which("soffice") is None:
        raise ValueError("LibreOffice is not installed, so this document cannot be converted")
    import tempfile

    suffix = _suffix(filename) or "bin"
    program = shutil.which("libreoffice") or shutil.which("soffice")
    with tempfile.TemporaryDirectory(prefix="brief-office-") as folder:
        profile = Path(folder) / "profile"
        source = Path(folder) / f"input.{suffix}"
        source.write_bytes(raw)
        result = subprocess.run(
            [
                program,
                "--headless",
                "--norestore",
                f"-env:UserInstallation={profile.as_uri()}",
                "--convert-to",
                "pdf",
                "--outdir",
                folder,
                str(source),
            ],
            check=False,
            capture_output=True,
            timeout=EXTRACTION_TIMEOUT,
        )
        pdfs = list(Path(folder).glob("*.pdf"))
        if result.returncode != 0 or not pdfs:
            detail = (result.stderr or result.stdout or b"").decode("utf-8", "replace")[:200]
            raise ValueError(detail or "LibreOffice could not open this document")
        prepared = _pdf(pdfs[0].read_bytes())
    prepared.kind = suffix
    return prepared


def _office_text(raw, xml_name, paragraphs, media_prefix):
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            xml = archive.read(xml_name)
            pictures = []
            for name in archive.namelist():
                if not name.startswith(media_prefix) or name.endswith("/"):
                    continue
                blob = archive.read(name)
                mime = _image_mime(blob, name)
                if mime and len(blob) >= _IMAGE_BYTES:
                    pictures.append((mime, blob))
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ValueError("The document could not be read") from exc
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError("The document text could not be read") from exc
    return paragraphs(root), pictures


def _docx_paragraphs(root):
    lines = []
    for paragraph in root.iter(_W + "p"):
        chunks = []
        for node in paragraph.iter():
            if node.tag == _W + "t" and node.text:
                chunks.append(node.text)
            elif node.tag == _W + "tab":
                chunks.append(" ")
        line = "".join(chunks).strip()
        if line:
            lines.append(line)
    return "\n\n".join(lines)


def _odt(raw):
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            xml = archive.read("content.xml")
            blobs = {}
            for name in archive.namelist():
                if name.endswith("/"):
                    continue
                blob = archive.read(name)
                mime = _image_mime(blob, name)
                if mime:
                    blobs[name] = (mime, blob)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ValueError("The document could not be read") from exc
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError("The document text could not be read") from exc
    blocks, truncated = _odt_flow(root, blobs)
    return Prepared("odt", blocks, 1, truncated)


def _odt_flow(root, blobs):
    """Document order: paragraph text, then a picture that sits there, then the next paragraph."""
    blocks = []
    used = 0
    truncated = False

    def emit_text(parts):
        line = re.sub(r"[ \t\r\n]+", " ", "".join(parts)).strip()
        if line:
            blocks.append(("text", line))

    def emit_picture(mime, blob):
        nonlocal used, truncated
        if len(blob) < _IMAGE_BYTES:
            return
        if used >= OCR_PAGE_CAP:
            truncated = True
            return
        used += 1
        blocks.append(("ocr", mime, blob, f"image {used}"))

    def emit_image(node):
        href = _odt_href(node)
        found = _odt_blob(blobs, href) if href else None
        if found is None:
            for child in list(node):
                if child.tag != _OFFICE + "binary-data" or not (child.text or "").strip():
                    continue
                import base64

                try:
                    data = base64.b64decode("".join(child.text.split()), validate=False)
                except Exception:
                    return
                mime = _image_mime(data, "picture.bin") or "image/png"
                emit_picture(mime, data)
                return
            return
        emit_picture(*found)

    def paragraph(node):
        if node.tag == _DRAW + "image":
            emit_image(node)
            return
        parts = []

        def flush():
            emit_text(parts)
            parts.clear()

        def consume(current):
            if current.tag == _DRAW + "image":
                flush()
                emit_image(current)
                return
            if current.tag == _DRAW + "frame":
                if current.text:
                    parts.append(current.text)
                for child in list(current):
                    consume(child)
                    if child.tail:
                        parts.append(child.tail)
                return
            if current.tag in {_TEXT + "p", _TEXT + "h"}:
                flush()
                paragraph(current)
                return
            if current.tag == _TEXT + "s":
                count = current.get(_TEXT + "c") or "1"
                try:
                    parts.append(" " * max(int(count), 1))
                except ValueError:
                    parts.append(" ")
            elif current.tag in {_TEXT + "tab", _TEXT + "line-break"}:
                parts.append(" ")
            else:
                if current.text:
                    parts.append(current.text)
                for child in list(current):
                    consume(child)
                    if child.tail:
                        parts.append(child.tail)

        if node.text:
            parts.append(node.text)
        for child in list(node):
            consume(child)
            if child.tail:
                parts.append(child.tail)
        flush()

    def walk(node):
        if node.tag in {_TEXT + "p", _TEXT + "h", _DRAW + "frame", _DRAW + "image"}:
            paragraph(node)
            return
        for child in list(node):
            walk(child)

    walk(root)
    return blocks, truncated


def _odt_href(node):
    href = node.get(_XLINK + "href")
    if href:
        return href
    for key, value in node.attrib.items():
        if key == "href" or key.endswith("}href"):
            return value
    return ""


def _odt_blob(blobs, href):
    name = unquote((href or "").split("?", 1)[0]).replace("\\", "/").strip()
    while name.startswith("./"):
        name = name[2:]
    name = name.lstrip("/")
    if name in blobs:
        return blobs[name]
    base = name.rsplit("/", 1)[-1]
    for key, value in blobs.items():
        if key.rsplit("/", 1)[-1] == base:
            return value
    return None


def _pdf(raw):
    if shutil.which("pdftotext") is None or shutil.which("pdftoppm") is None:
        raise ValueError("PDF tools are not installed on this computer")
    import tempfile

    with tempfile.TemporaryDirectory(prefix="brief-pdf-") as folder:
        path = Path(folder) / "document.pdf"
        path.write_bytes(raw)
        count = _pdf_pages(path)
        if count < 1:
            raise ValueError("The PDF has no pages")
        blocks, truncated = _pdf_flow(path, count, folder)
        if not blocks:
            for number in range(1, min(count, OCR_PAGE_CAP) + 1):
                image = _pdf_page_image(path, number, folder)
                blocks.append(("ocr", "image/png", image, f"page {number}"))
            truncated = count > OCR_PAGE_CAP
        return Prepared("pdf", blocks, count, truncated)


def flow_from_xml(xml, load_image):
    """Reading order for one pdftohtml document: text, then a picture, then the text below it."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError("The PDF layout could not be read") from exc
    blocks = []
    used = 0
    truncated = False
    for page in root.findall("page"):
        number = page.get("number") or "?"
        page_area = float(page.get("width") or 0) * float(page.get("height") or 0)
        items = []
        for child in list(page):
            top = float(child.get("top") or 0)
            left = float(child.get("left") or 0)
            if child.tag == "text":
                text = "".join(child.itertext()).strip()
                if text:
                    items.append(("text", top, left, text))
            elif child.tag == "image":
                items.append(
                    (
                        "image",
                        top,
                        left,
                        child.get("src") or "",
                        float(child.get("width") or 0),
                        float(child.get("height") or 0),
                    )
                )
        items.sort(key=lambda item: (item[1], item[2]))
        page_has_text = any(item[0] == "text" for item in items)
        pending = []
        for item in items:
            if item[0] == "text":
                pending.append(item[1:])
                continue
            _kind, _top, _left, src, width, height = item
            if _skip_image(width, height, page_area, page_has_text):
                continue
            if used >= OCR_PAGE_CAP:
                truncated = True
                continue
            _flush_text(pending, blocks)
            pending = []
            blob = load_image(src)
            if not blob:
                continue
            used += 1
            blocks.append(("ocr", "image/png", blob, f"page {number}"))
        _flush_text(pending, blocks)
    return blocks, truncated


def _pdf_flow(path, count, folder):
    if shutil.which("pdftohtml") is None:
        return _pdf_text_only(path, count), False
    stem = str(Path(folder) / "layout")
    result = subprocess.run(
        ["pdftohtml", "-xml", "-c", "-nodrm", str(path), stem],
        check=False,
        capture_output=True,
        timeout=EXTRACTION_TIMEOUT,
    )
    xml_path = Path(stem + ".xml")
    if result.returncode != 0 or not xml_path.exists():
        return _pdf_text_only(path, count), False

    def load_image(src):
        candidate = Path(src)
        if not candidate.is_file():
            candidate = Path(folder) / Path(src).name
        if not candidate.is_file():
            return b""
        return candidate.read_bytes()

    blocks, truncated = flow_from_xml(xml_path.read_text(encoding="utf-8", errors="replace"), load_image)
    if blocks:
        return blocks, truncated
    return _pdf_text_only(path, count), False


def _pdf_text_only(path, count):
    blocks = []
    for number in range(1, count + 1):
        page = _pdf_page_text(path, number)
        if _enough(page):
            blocks.append(("text", page.strip()))
    return blocks


def _skip_image(width, height, page_area, page_has_text):
    if width < 32 or height < 32:
        return True
    if page_has_text and page_area and width * height > page_area * 0.85:
        return True
    return False


def _flush_text(pending, blocks):
    if not pending:
        return
    lines = []
    line_top = None
    line = []
    for top, _left, text in pending:
        if line_top is None or abs(top - line_top) <= 4:
            line.append(text)
            if line_top is None:
                line_top = top
            continue
        lines.append(" ".join(line))
        if top - line_top > 22:
            lines.append("")
        line = [text]
        line_top = top
    if line:
        lines.append(" ".join(line))
    joined = "\n".join(lines).strip()
    if joined:
        blocks.append(("text", joined))
    pending.clear()


def _pdf_pages(path):
    if shutil.which("pdfinfo"):
        result = subprocess.run(
            ["pdfinfo", str(path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        match = re.search(r"^Pages:\s+(\d+)", result.stdout or "", re.M)
        if match:
            return int(match.group(1))
    text = _run(["pdftotext", "-enc", "UTF-8", str(path), "-"])
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return max(len(pages), 1 if text.strip() else 0)


def _pdf_page_text(path, number):
    return _run(["pdftotext", "-enc", "UTF-8", "-f", str(number), "-l", str(number), "-layout", str(path), "-"])


def _pdf_page_image(path, number, folder):
    base = str(Path(folder) / f"page-{number}")
    result = subprocess.run(
        ["pdftoppm", "-png", "-r", "140", "-f", str(number), "-l", str(number), "-singlefile", str(path), base],
        check=False,
        capture_output=True,
        timeout=EXTRACTION_TIMEOUT,
    )
    image = Path(base + ".png")
    if result.returncode != 0 or not image.exists():
        detail = (result.stderr or b"").decode("utf-8", "replace")[:200]
        raise ValueError(detail or f"Could not render PDF page {number}")
    return image.read_bytes()


def _run(command):
    result = subprocess.run(command, check=False, capture_output=True, timeout=EXTRACTION_TIMEOUT)
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace")[:200]
        raise ValueError(detail or "Could not read the PDF")
    return (result.stdout or b"").decode("utf-8", "replace")


def _enough(text):
    return len(re.findall(r"[A-Za-z0-9]", text or "")) >= _PAGE_CHARS


def _image_mime(raw, name):
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    if raw[:4] == b"RIFF" and len(raw) >= 12 and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:4] in {b"II*\x00", b"MM\x00*"}:
        return "image/tiff"
    if raw.startswith(b"BM"):
        return "image/bmp"
    return _IMAGE_MIME.get(_suffix(name), "")
