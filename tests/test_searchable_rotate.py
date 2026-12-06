"""0.2.2: searchable PDFs for scanned pages that carry a /Rotate attribute.

The fixture page stores the scan turned counter-clockwise and sets /Rotate so
it is upright when displayed. The invisible text layer must line up with the
displayed words. Checked with pypdfium2 and pdfplumber only (no PyMuPDF).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from structure_fixtures import ROTATED_LINES, make_rotated_scan_pdf

import platen_document as pd
from platen_document import DocumentProcessor, EngineConfiguration

ROTATIONS = (90, 180, 270)


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.lower()))


def _pdfium_text(path: Path) -> str:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        page = document[0]
        text_page = page.get_textpage()
        try:
            return text_page.get_text_range()
        finally:
            text_page.close()
    finally:
        document.close()


def _plumber_words(path: Path) -> tuple[list[dict], int]:
    """Words in displayed-page coordinates (pdfplumber applies /Rotate)."""
    import pdfplumber

    with pdfplumber.open(str(path)) as pdf:
        page = pdf.pages[0]
        return page.extract_words(), int(page.rotation or 0)


def _check_alignment(output: Path, result, rotation: int) -> None:
    """Every OCR word of the result has an extracted word at the same displayed spot."""
    words, page_rotation = _plumber_words(output)
    assert page_rotation == rotation
    visible = [(word["text"], word["x0"], word["top"], word["x1"], word["bottom"], word["upright"]) for word in words]
    page = result.pages[0]
    assert page.geometry.rotation == rotation
    checked = 0
    for token in page.tokens:
        if len(token.text) < 3:
            continue
        cx, cy = token.bbox.x + token.bbox.width / 2, token.bbox.y + token.bbox.height / 2
        match = [word for word in visible if word[0] == token.text]
        assert match, f"word {token.text!r} missing from the text layer"
        # The extracted word covers the OCR word's centre on the displayed page ...
        assert any(x0 - 2 <= cx <= x1 + 2 and y0 - 2 <= cy <= y1 + 2 for _, x0, y0, x1, y1, _u in match), token.text
        # ... and reads upright there (left to right, wider than tall).
        assert any(upright and (x1 - x0) >= (y1 - y0) for _, x0, y0, x1, y1, upright in match), token.text
        checked += 1
    assert checked >= 8


@pytest.mark.parametrize("rotation", ROTATIONS)
def test_advanced_layer_renders_rotated_scans(tmp_path: Path, rotation: int) -> None:
    source = make_rotated_scan_pdf(tmp_path / f"rot{rotation}.pdf", rotation)
    output = tmp_path / f"rot{rotation}-searchable.pdf"
    processor = DocumentProcessor(EngineConfiguration())
    result = processor.make_searchable_pdf(source, output)
    assert output.exists()
    text = _norm(_pdfium_text(output))
    for line in ROTATED_LINES:
        assert _norm(line) in text
    _check_alignment(output, result, rotation)


@pytest.mark.parametrize("rotation", ROTATIONS)
def test_facade_renders_rotated_scans(tmp_path: Path, rotation: int) -> None:
    source = make_rotated_scan_pdf(tmp_path / f"rot{rotation}.pdf", rotation)
    output = tmp_path / f"rot{rotation}-facade.pdf"
    with pd.open(source) as document:
        written = document.searchable(output)
    assert written.ocr_pages == (1,)
    text = _norm(_pdfium_text(output))
    for line in ROTATED_LINES:
        assert _norm(line) in text


def _chars_in_token_boxes(output: Path, result) -> tuple[int, int]:
    """(inside, outside): tokens whose extracted characters lie within their own box."""
    import pdfplumber

    with pdfplumber.open(str(output)) as pdf:
        chars = pdf.pages[0].chars
    inside = outside = 0
    for token in result.pages[0].tokens:
        box = token.bbox
        found = "".join(
            char["text"]
            for char in chars
            if box.x - 2 <= (char["x0"] + char["x1"]) / 2 <= box.x + box.width + 2
            and box.y - 2 <= (char["top"] + char["bottom"]) / 2 <= box.y + box.height + 2
        ).replace(" ", "")
        if token.text in found:
            inside += 1
        else:
            outside += 1
    return inside, outside


def _set_rotation(path: Path, angle: int) -> Path:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    document[0].set_rotation(angle)
    target = path.with_name(path.stem + f"-rot{angle}.pdf")
    document.save(str(target))
    document.close()
    return target


@pytest.mark.parametrize("rotate_attribute", (0, 90))
def test_sideways_words_stay_inside_their_boxes(tmp_path: Path, rotate_attribute: int) -> None:
    # Sideways text on the displayed page: content scanned sideways (no /Rotate),
    # or an upright scan shown sideways by /Rotate 90. The text layer runs along
    # each word box, so no word is cut off at the page edge.
    from ocr_fixtures import make_scanned_pdf

    source = make_scanned_pdf(tmp_path / "scan.pdf", 90 if rotate_attribute == 0 else 0)
    if rotate_attribute:
        source = _set_rotation(source, rotate_attribute)
    output = tmp_path / "out.pdf"
    result = DocumentProcessor(EngineConfiguration()).make_searchable_pdf(source, output)
    assert result.pages[0].geometry.rotation == rotate_attribute
    tokens = [token for token in result.pages[0].tokens if len(token.text) > 1]
    assert sum(1 for token in tokens if token.bbox.height > token.bbox.width * 1.5) >= 0.8 * len(tokens)
    inside, outside = _chars_in_token_boxes(output, result)
    assert inside >= 20 and outside == 0
    assert "committee" in _pdfium_text(output)
