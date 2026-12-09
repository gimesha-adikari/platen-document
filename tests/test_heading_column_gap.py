"""OCR headings: a line with a column-wide word gap is never a heading."""

from __future__ import annotations

import io
from pathlib import Path

import pymupdf as fitz
from PIL import Image, ImageDraw, ImageFont

from platen_document import DocumentProcessor
from platen_document.engine.contracts import (
    OCRLine,
    OCRToken,
    PageContentClassification,
    PageGeometry,
    PageProcessingSource,
    PageResult,
    PageStatus,
    Rect,
)
from platen_document.engine.structured import StructuredElementType, _ocr_structured_elements

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _page(lines: list[tuple[str, float, float, list[tuple[str, float]]]]) -> PageResult:
    """Lines of (text, y, height, [(word, x)]); each word is 0.6 x height wide per character."""
    tokens: list[OCRToken] = []
    ocr_lines: list[OCRLine] = []
    for index, (text, y, height, words) in enumerate(lines):
        ids = []
        for word_index, (word, x) in enumerate(words):
            token_id = f"t-{index}-{word_index}"
            ids.append(token_id)
            tokens.append(OCRToken(token_id, word, Rect(x, y, len(word) * height * 0.6, height)))
        x0 = min(x for _, x in words)
        x1 = max(x + len(word) * height * 0.6 for word, x in words)
        ocr_lines.append(OCRLine(f"line-{index}", text, Rect(x0, y, x1 - x0, height), tuple(ids)))
    return PageResult(
        page_index=0, page_id="page-0", geometry=PageGeometry(600.0, 800.0),
        content_classification=PageContentClassification.IMAGE_SCAN,
        processing_source=PageProcessingSource.OCR_RECOGNITION, status=PageStatus.SUCCESS,
        text="\n".join(line[0] for line in lines), tokens=tuple(tokens), lines=tuple(ocr_lines),
    )


def _words(text: str, x: float, height: float, gap: float) -> list[tuple[str, float]]:
    """Words laid out from ``x`` with ``gap`` x height between them."""
    placed = []
    for word in text.split():
        placed.append((word, x))
        x += len(word) * height * 0.6 + gap * height
    return placed


def _centered(text: str, height: float, gap: float) -> list[tuple[str, float]]:
    words = text.split()
    width = sum(len(word) * height * 0.6 for word in words) + gap * height * (len(words) - 1)
    return _words(text, (600.0 - width) / 2, height, gap)


BODY = [
    ("The committee reviewed the annual figures carefully", 200.0),
    ("and agreed on the next steps for the period", 212.0),
    ("before the board meeting at the end of March", 224.0),
]


def _headings(page: PageResult) -> list[str]:
    return [element.text for element in _ocr_structured_elements(page) if element.type is StructuredElementType.HEADING]


def test_grade_rows_with_column_gaps_are_not_headings_and_the_title_stays() -> None:
    lines = [("EXAMINATION RESULTS", 60.0, 10.0, _centered("EXAMINATION RESULTS", 10.0, 0.5))]
    for row, (subject, grade) in enumerate((("MATHEMATICS", "A"), ("SCIENCE", "B"), ("HISTORY", "S"), ("GEOGRAPHY", "C"))):
        # A ruled two-column table: subject at the left, grade in the next column.
        lines.append((f"{subject} {grade}", 100.0 + row * 22.0, 10.0, [(subject, 80.0), (grade, 380.0)]))
    lines.extend((text, y, 10.0, _words(text, 80.0, 10.0, 0.4)) for text, y in BODY)
    headings = _headings(_page(lines))
    assert headings == ["EXAMINATION RESULTS"]


def test_size_based_heading_with_a_column_gap_is_rejected() -> None:
    lines = [
        ("Annual Summary", 60.0, 16.0, _words("Annual Summary", 80.0, 16.0, 0.4)),
        ("Candidate Results", 100.0, 16.0, [("Candidate", 80.0), ("Results", 400.0)]),
    ]
    lines.extend((text, y, 10.0, _words(text, 80.0, 10.0, 0.4)) for text, y in BODY)
    assert _headings(_page(lines)) == ["Annual Summary"]


def test_justified_heading_keeps_moderate_spacing_and_loses_column_wide_spacing() -> None:
    # Documented behaviour: word spacing up to 3x the line height (wide,
    # justified or letter-spaced headings) keeps the heading; a gap wider
    # than that reads as two columns, and the line becomes ordinary text.
    def page(gap: float) -> PageResult:
        lines = [("ANNUAL REPORT SUMMARY", 60.0, 10.0, _centered("ANNUAL REPORT SUMMARY", 10.0, gap))]
        lines.extend((text, y, 10.0, _words(text, 80.0, 10.0, 0.4)) for text, y in BODY)
        return _page(lines)

    assert _headings(page(2.5)) == ["ANNUAL REPORT SUMMARY"]
    assert _headings(page(3.5)) == []
    assert any("ANNUAL REPORT SUMMARY" in element.text for element in _ocr_structured_elements(page(3.5)))


def _grade_sheet(path: Path) -> Path:
    image = Image.new("RGB", (1654, 2339), "white")
    draw = ImageDraw.Draw(image)
    font, bold = ImageFont.truetype(FONT, 40), ImageFont.truetype(BOLD, 48)
    title = "EXAMINATION RESULTS"
    draw.text(((1654 - draw.textlength(title, font=bold)) / 2, 200), title, fill="black", font=bold)
    x0, x1, x2, y = 200, 1100, 1450, 400
    rows = (("MATHEMATICS", "A"), ("SCIENCE", "B"), ("HISTORY", "S"), ("GEOGRAPHY", "C"), ("COMMERCE", "A"))
    for row, (subject, grade) in enumerate(rows):
        top = y + row * 110
        draw.text((x0 + 30, top + 32), subject, fill="black", font=font)
        draw.text((x1 + 30, top + 32), grade, fill="black", font=font)
    for row in range(len(rows) + 1):
        draw.line([(x0, y + row * 110), (x2, y + row * 110)], fill="black", width=3)
    for x in (x0, x1, x2):
        draw.line([(x, y), (x, y + len(rows) * 110)], fill="black", width=3)
    body = "The candidate sat the examination at the centre named above."
    for line in range(3):
        draw.text((200, 1150 + line * 70), body, fill="black", font=font)
    encoded = io.BytesIO()
    image.save(encoded, format="PNG")
    with fitz.open() as document:
        page = document.new_page(width=595, height=842)
        page.insert_image(page.rect, stream=encoded.getvalue())
        document.save(str(path))
    return path


def test_scanned_ruled_grade_table_rows_are_not_headings(tmp_path: Path) -> None:
    result = DocumentProcessor().extract_document(_grade_sheet(tmp_path / "grades.pdf"), language="eng")
    headings = [element.text for element in result.pages[0].elements if element.type is StructuredElementType.HEADING]
    assert headings == ["EXAMINATION RESULTS"]
