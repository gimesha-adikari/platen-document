"""Generated structure fixtures for the 0.2.2 Markdown/robustness work.

No PyMuPDF and no private documents: text pages are written byte by byte with
the standard Helvetica / Helvetica-Bold fonts, embedded images are drawn with
Pillow and stored as Flate-compressed grey XObjects, the scanned copy of the
structured page is rasterized with pypdfium2, and encryption uses pypdf
(test-only dependency).

Ground truth lives next to the generators (``STRUCTURED_TRUTH`` and
``MIXED_IMAGE_LINES``) so tests and the evaluation script share it.
"""

from __future__ import annotations

import io
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

__all__ = [
    "STRUCTURED_TRUTH",
    "MIXED_NATIVE_LINES",
    "MIXED_IMAGE_LINES",
    "ROTATED_LINES",
    "make_structured_pdf",
    "make_mixed_pdf",
    "make_scanned_structured_pdf",
    "make_rotated_scan_pdf",
    "make_encrypted_pdf",
    "make_all",
]

PAGE_WIDTH, PAGE_HEIGHT = 612, 792


@dataclass
class _Page:
    content: list[str] = field(default_factory=list)
    images: dict[str, tuple[int, int, bytes]] = field(default_factory=dict)  # name -> (w, h, flate grey)
    rotate: int = 0
    width: float = PAGE_WIDTH
    height: float = PAGE_HEIGHT


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _text(page: _Page, x: float, y_top: float, size: float, text: str, *, bold: bool = False) -> None:
    """Draw ``text`` with its top at ``y_top`` (points from the page top)."""
    baseline = page.height - y_top - size * 0.8
    font = "F2" if bold else "F1"
    encoded = _escape(text).encode("cp1252").decode("latin-1")
    page.content.append(f"BT /{font} {size:g} Tf {x:g} {baseline:.2f} Td ({encoded}) Tj ET")


def _image(page: _Page, name: str, image: Image.Image, x: float, y_top: float, width: float, height: float) -> None:
    grey = image.convert("L")
    page.images[name] = (grey.width, grey.height, zlib.compress(grey.tobytes()))
    page.content.append(f"q {width:g} 0 0 {height:g} {x:g} {page.height - y_top - height:.2f} cm /{name} Do Q")


def _write_pdf(path: Path, pages: list[_Page]) -> Path:
    objects: list[bytes] = [b"", b""]  # 1: catalog, 2: pages (filled in below)
    font_regular = font_bold = 0
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    font_regular = len(objects)
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    font_bold = len(objects)
    kids: list[int] = []
    for page in pages:
        xobjects: list[str] = []
        for name, (width, height, data) in page.images.items():
            objects.append(
                f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace /DeviceGray "
                f"/BitsPerComponent 8 /Filter /FlateDecode /Length {len(data)} >>\nstream\n".encode()
                + data + b"\nendstream"
            )
            xobjects.append(f"/{name} {len(objects)} 0 R")
        stream = "\n".join(page.content).encode("latin-1")
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_id = len(objects)
        resources = f"/Font << /F1 {font_regular} 0 R /F2 {font_bold} 0 R >>"
        if xobjects:
            resources += f" /XObject << {' '.join(xobjects)} >>"
        rotate = f" /Rotate {page.rotate}" if page.rotate else ""
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page.width:g} {page.height:g}]{rotate} "
            f"/Contents {content_id} 0 R /Resources << {resources} >> >>".encode()
        )
        kids.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(f'{kid} 0 R' for kid in kids)}] /Count {len(kids)} >>".encode()
    body = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(body)
    body += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    body += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    body += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(body))
    return path


# -- structured page ----------------------------------------------------------------------

STRUCTURED_TRUTH = {
    "headings": (
        (1, "Annual Operations Review"),
        (2, "Regional Results"),
        (3, "Northern Office"),
        (2, "Planned Changes"),
    ),
    "bullets": ("Hire two field engineers", "Replace the delivery vans", "Open a second warehouse"),
    "numbered": ("Approve the budget", "Sign the lease", "Start the training"),
    "dashes": ("Weekly reports stay", "Monthly audits move"),
    "table": (("Region", "Staff", "Sites"), ("North", "41", "6"), ("South", "38", "5"), ("East", "27", "4")),
    "pipe_prose": (
        "Use the a | b form when listing options.",
        "| this sentence starts with a pipe but is ordinary prose.",
    ),
}


def _structured_page() -> _Page:
    page = _Page()
    truth = STRUCTURED_TRUTH
    sizes = {1: 24, 2: 17, 3: 13.5}
    y = 60.0
    level, heading = truth["headings"][0]
    _text(page, 72, y, sizes[level], heading, bold=True)
    y += 42
    _text(page, 72, y, 10.5, "This review summarises staffing, sites and the plans agreed for next year.")
    y += 16
    _text(page, 72, y, 10.5, "Figures are rounded and cover the twelve months to the end of June.")
    y += 34
    level, heading = truth["headings"][1]
    _text(page, 72, y, sizes[level], heading, bold=True)
    y += 30
    # A ruled table that pdfplumber detects.
    rows = truth["table"]
    x0, top, col_w, row_h = 72.0, y, 120.0, 20.0
    parts = ["0.8 w"]
    for row in range(len(rows) + 1):
        yy = PAGE_HEIGHT - (top + row * row_h)
        parts.append(f"{x0:g} {yy:.2f} m {x0 + col_w * 3:g} {yy:.2f} l S")
    for column in range(4):
        xx = x0 + column * col_w
        parts.append(f"{xx:g} {PAGE_HEIGHT - top:.2f} m {xx:g} {PAGE_HEIGHT - (top + row_h * len(rows)):.2f} l S")
    page.content.extend(parts)
    for row_index, values in enumerate(rows):
        for column, value in enumerate(values):
            _text(page, x0 + column * col_w + 6, top + row_index * row_h + 5, 10.5, value, bold=row_index == 0)
    y = top + row_h * len(rows) + 26
    level, heading = truth["headings"][2]
    _text(page, 72, y, sizes[level], heading, bold=True)
    y += 24
    _text(page, 72, y, 10.5, "The northern office agreed three priorities for the coming year:")
    y += 18
    for item in truth["bullets"]:
        _text(page, 84, y, 10.5, f"• {item}")
        y += 15
    y += 10
    _text(page, 72, y, 10.5, "The board then fixed the order of the next steps:")
    y += 18
    for index, item in enumerate(truth["numbered"], start=1):
        _text(page, 84, y, 10.5, f"{index}. {item}")
        y += 15
    y += 22
    level, heading = truth["headings"][3]
    _text(page, 72, y, sizes[level], heading, bold=True)
    y += 28
    for item in truth["dashes"]:
        _text(page, 84, y, 10.5, f"- {item}")
        y += 15
    y += 10
    for line in truth["pipe_prose"]:
        _text(page, 72, y, 10.5, line)
        y += 16
    return page


def make_structured_pdf(path: Path) -> Path:
    return _write_pdf(path, [_structured_page()])


# -- mixed page -------------------------------------------------------------------------------

MIXED_NATIVE_LINES = (
    "Quarterly Summary",
    "The native text layer of this page describes the quarter in plain words.",
    "The chart below is an embedded picture and carries its own caption text.",
    "Readers should compare it with the figures in the appendix.",
)
MIXED_IMAGE_LINES = (
    "Revenue grew by twelve percent",
    "Warehouse costs fell sharply",
)


def _picture(lines: tuple[str, ...], size: tuple[int, int] = (1500, 420)) -> Image.Image:
    image = Image.new("L", size, 255)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=56)
    draw.rectangle((8, 8, size[0] - 8, size[1] - 8), outline=0, width=4)
    for index, line in enumerate(lines):
        draw.text((60, 90 + index * 130), line, font=font, fill=0)
    return image


def _mixed_page() -> _Page:
    page = _Page()
    _text(page, 72, 60, 20, MIXED_NATIVE_LINES[0], bold=True)
    y = 100.0
    for line in MIXED_NATIVE_LINES[1:]:
        _text(page, 72, y, 11, line)
        y += 17
    _image(page, "Im1", _picture(MIXED_IMAGE_LINES), 72, y + 30, 450, 126)
    _text(page, 72, y + 190, 11, "End of the quarterly summary page.")
    return page


def make_mixed_pdf(path: Path) -> Path:
    return _write_pdf(path, [_mixed_page()])


# -- scanned copy of the structured page -----------------------------------------------------

def make_scanned_structured_pdf(path: Path, *, dpi: int = 200) -> Path:
    """Rasterize the structured page with pypdfium2 and store it as an image-only PDF."""
    import pypdfium2 as pdfium

    buffer = io.BytesIO()
    source = path.with_suffix(".source.pdf")
    make_structured_pdf(source)
    document = pdfium.PdfDocument(str(source))
    try:
        image = document[0].render(scale=dpi / 72).to_pil().convert("L")
    finally:
        document.close()
        source.unlink(missing_ok=True)
    image.save(buffer, format="PDF", resolution=dpi)
    path.write_bytes(buffer.getvalue())
    return path


# -- scanned page with /Rotate ------------------------------------------------------------------

ROTATED_LINES = (
    "Rotated scan check page",
    "The delivery arrived on Monday morning",
    "Invoice 4471 was paid in full",
)


def _upright_scan(lines: tuple[str, ...] = ROTATED_LINES, size: tuple[int, int] = (1400, 1000)) -> Image.Image:
    image = Image.new("L", size, 255)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=44)
    for index, line in enumerate(lines):
        draw.text((70, 90 + index * 110), line, font=font, fill=0)
    return image


def make_rotated_scan_pdf(path: Path, rotation: int = 90, *, dpi: int = 200) -> Path:
    """One image-only page with ``/Rotate rotation`` whose content is upright when displayed.

    A viewer turns the page clockwise by ``rotation``, so the stored image is
    the upright scan turned counter-clockwise by the same angle.
    """
    upright = _upright_scan()
    stored = upright.rotate(rotation, expand=True) if rotation % 360 else upright
    width, height = stored.width * 72 / dpi, stored.height * 72 / dpi
    page = _Page(width=width, height=height, rotate=rotation % 360)
    _image(page, "Im1", stored, 0, 0, width, height)
    return _write_pdf(path, [page])


# -- encrypted --------------------------------------------------------------------------------

def make_encrypted_pdf(path: Path, password: str = "s3cret", *, source: Path | None = None) -> Path:
    from pypdf import PdfReader, PdfWriter

    plain = source or path.with_suffix(".plain.pdf")
    if source is None:
        make_structured_pdf(plain)
    writer = PdfWriter(clone_from=PdfReader(str(plain)))
    writer.encrypt(user_password=password, owner_password=password + "-owner", algorithm="AES-128")
    with path.open("wb") as handle:
        writer.write(handle)
    if source is None:
        plain.unlink(missing_ok=True)
    return path


def make_all(directory: Path) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    return {
        "structured": make_structured_pdf(directory / "structured.pdf"),
        "mixed": make_mixed_pdf(directory / "mixed.pdf"),
        "scanned": make_scanned_structured_pdf(directory / "scanned.pdf"),
        "rotated90": make_rotated_scan_pdf(directory / "rotated90.pdf", 90),
        "encrypted": make_encrypted_pdf(directory / "encrypted.pdf"),
    }


if __name__ == "__main__":  # pragma: no cover - manual generation
    import sys

    for name, file in make_all(Path(sys.argv[1] if len(sys.argv) > 1 else "structure-fixtures")).items():
        print(name, file)
