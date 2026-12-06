"""Generated PDFs for the facade tests (no PyMuPDF, no private documents).

Text PDFs are written byte by byte with the standard Helvetica font; scans
come from ``ocr_fixtures`` (Pillow); encryption uses pypdf (test-only).
"""

from __future__ import annotations

from pathlib import Path

from ocr_fixtures import make_scanned_pdf

__all__ = ["make_text_pdf", "make_table_pdf", "make_scanned_pdf", "encrypt_pdf", "PAGE_TEXTS"]

PAGE_TEXTS = (
    ("Invoice 1001", "The total amount is 250 dollars."),
    ("Second page heading", "Shipping address and delivery notes."),
    ("Third page", "Payment terms are thirty days."),
)


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _write_pdf(path: Path, contents: list[bytes]) -> Path:
    objects: list[bytes] = []
    page_count = len(contents)
    kids = " ".join(f"{3 + index * 2} 0 R" for index in range(page_count))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode())
    font_id = 3 + page_count * 2
    for index, stream in enumerate(contents):
        content_id = 4 + index * 2
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_id} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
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


def make_text_pdf(path: Path, pages: tuple[tuple[str, ...], ...] = PAGE_TEXTS) -> Path:
    """One page per tuple; the first line is drawn larger (a heading)."""
    contents = []
    for lines in pages:
        parts = []
        for number, line in enumerate(lines):
            size = 20 if number == 0 else 12
            parts.append(f"BT /F1 {size} Tf 72 {720 - number * 30} Td ({_escape(line)}) Tj ET")
        contents.append("\n".join(parts).encode("latin-1"))
    return _write_pdf(path, contents)


def make_table_pdf(path: Path) -> Path:
    """A ruled 3x3 table (lines plus cell text) that pdfplumber can detect."""
    cells = (("Item", "Qty", "Price"), ("Apple", "3", "1.20"), ("Pear", "5", "2.40"))
    x0, y0, width, height = 72, 600, 150, 30
    parts = ["BT /F1 16 Tf 72 700 Td (Price list) Tj ET", "0.8 w"]
    for row in range(len(cells) + 1):
        y = y0 - row * height
        parts.append(f"{x0} {y} m {x0 + width * 3} {y} l S")
    for column in range(4):
        x = x0 + column * width
        parts.append(f"{x} {y0} m {x} {y0 - height * len(cells)} l S")
    for row, values in enumerate(cells):
        for column, value in enumerate(values):
            parts.append(f"BT /F1 11 Tf {x0 + column * width + 6} {y0 - row * height - 20} Td ({value}) Tj ET")
    return _write_pdf(path, ["\n".join(parts).encode("latin-1")])


def encrypt_pdf(source: Path, target: Path, password: str) -> Path:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(str(source)))
    writer.encrypt(user_password=password, owner_password=password + "-owner", algorithm="RC4-128")
    with target.open("wb") as handle:
        writer.write(handle)
    return target
