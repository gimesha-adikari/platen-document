"""Ruled grids on scanned pages become table elements (synthetic pages only)."""

from __future__ import annotations

import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from platen_document import DocumentProcessor, EngineConfiguration
from platen_document.engine.contracts import PageGeometry, PageResult, PageContentClassification, PageProcessingSource, PageStatus
from platen_document.engine.ruled_tables import RuledTableDetection
from platen_document.engine.structured import StructuredElementType, _ocr_structured_elements, render_structured_markdown
from structure_fixtures import _image, _Page, _write_pdf, make_scanned_structured_pdf

_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FORM_ROWS = (
    ("Field", "Entry"),
    ("Full name", "Kamal Perera"),
    ("Address", "12 Temple Road Kandy"),
    ("Occupation", "Teacher"),
)
GRADE_ROWS = (
    ("Subject", "Grade"),
    ("Mathematics", "A"),
    ("Science", "B"),
    ("English", "C"),
    ("History", "S"),
)


def _scan_pdf(path: Path, image: Image.Image) -> Path:
    page = _Page()
    _image(page, "Im1", image, 0, 0, page.width, page.height)
    return _write_pdf(path, [page])


def _draw_table(draw: ImageDraw.ImageDraw, left: int, top: int, widths: tuple[int, ...], rows: tuple[tuple[str, ...], ...], row_height: int = 90) -> int:
    font = ImageFont.truetype(_FONT, 34)
    xs = [left]
    for width in widths:
        xs.append(xs[-1] + width)
    ys = [top + index * row_height for index in range(len(rows) + 1)]
    for x in xs:
        draw.line((x, ys[0], x, ys[-1]), fill="black", width=3)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill="black", width=3)
    for row_index, row in enumerate(rows):
        for column, value in enumerate(row):
            draw.text((xs[column] + 20, ys[row_index] + 24), value, fill="black", font=font)
    return ys[-1]


def _form_page() -> Image.Image:
    image = Image.new("RGB", (1700, 2200), "white")
    draw = ImageDraw.Draw(image)
    draw.text((150, 120), "Application for Membership", fill="black", font=ImageFont.truetype(_BOLD, 56))
    draw.text((150, 260), "Please complete every field in block letters.", fill="black", font=ImageFont.truetype(_FONT, 34))
    bottom = _draw_table(draw, 150, 380, (500, 800), FORM_ROWS)
    draw.text((150, bottom + 80), "Results of the examination are listed below.", fill="black", font=ImageFont.truetype(_FONT, 34))
    _draw_table(draw, 150, bottom + 200, (600, 300), GRADE_ROWS)
    return image


def _tables(result):
    return [element for page in result.pages for element in page.elements if element.type is StructuredElementType.TABLE]


def _worker_processor() -> DocumentProcessor:
    return DocumentProcessor(EngineConfiguration(raster_dpi=200, enable_scanned_table_recognition=True, ocr_engine="system"))


def test_ruled_form_and_grade_tables_become_tables(tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "form.pdf", _form_page())
    result = _worker_processor().extract_document(pdf, routing_policy="FAST")
    assert result.validation["valid"] is True
    tables = _tables(result)
    assert [(table.data["row_count"], table.data["column_count"]) for table in tables] == [(3, 2), (4, 2)]
    assert all(table.data["reconstruction"] == "ruled-grid-ocr-table-v1" for table in tables)
    form, grades = tables
    assert [cell["text"] for cell in form.data["headers"]] == list(FORM_ROWS[0])
    assert [[cell["text"] for cell in row] for row in form.data["rows"]] == [list(row) for row in FORM_ROWS[1:]]
    assert [cell["text"] for cell in grades.data["headers"]] == list(GRADE_ROWS[0])
    assert [row[0]["text"] for row in grades.data["rows"]] == [row[0] for row in GRADE_ROWS[1:]]
    # Label cells are table text, never headings or paragraphs.
    others = [element for element in result.pages[0].elements if element.type is not StructuredElementType.TABLE]
    assert not any(label in element.text for element in others for label, _ in FORM_ROWS[1:])
    headings = [element.text for element in others if element.type is StructuredElementType.HEADING]
    assert headings == ["Application for Membership"]
    warnings = [warning for warning in result.pages[0].warnings if warning.startswith("RULED_")]
    assert warnings == ["RULED_TABLES_RECOGNIZED:2:0"]
    markdown = render_structured_markdown(result)
    assert "| Field | Entry |" in markdown and "| Subject | Grade |" in markdown


def test_ruled_tables_need_scanned_table_recognition(tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "form.pdf", _form_page())
    result = DocumentProcessor(EngineConfiguration(raster_dpi=200, ocr_engine="system")).extract_document(pdf, routing_policy="FAST")
    assert _tables(result) == []


def test_boxed_paragraph_on_a_scan_stays_text(tmp_path: Path) -> None:
    image = Image.new("RGB", (1700, 2200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((150, 300, 1550, 700), outline="black", width=3)
    draw.line((150, 390, 1550, 390), fill="black", width=3)
    font = ImageFont.truetype(_FONT, 34)
    draw.text((180, 320), "Declaration", fill="black", font=font)
    for index, text in enumerate(("I declare that the information given is true.", "I accept the conditions of membership.")):
        draw.text((180, 430 + index * 60), text, fill="black", font=font)
    pdf = _scan_pdf(tmp_path / "boxed.pdf", image)
    result = _worker_processor().extract_document(pdf, routing_policy="FAST")
    assert _tables(result) == []
    text = " ".join(element.text for element in result.pages[0].elements)
    assert "information given is true" in text


def test_grid_around_a_long_paragraph_stays_text(tmp_path: Path) -> None:
    image = Image.new("RGB", (1700, 2200), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(_FONT, 30)
    xs, ys = (150, 500, 1550), (300, 390, 1100)
    for x in xs:
        draw.line((x, ys[0], x, ys[-1]), fill="black", width=3)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill="black", width=3)
    draw.text((170, 320), "Item", fill="black", font=font)
    draw.text((520, 320), "Statement", fill="black", font=font)
    draw.text((170, 410), "Notes", fill="black", font=font)
    sentence = "the applicant has read every condition and agrees to follow them"
    for index in range(9):
        draw.text((520, 410 + index * 60), sentence, fill="black", font=font)
    pdf = _scan_pdf(tmp_path / "prose-grid.pdf", image)
    result = _worker_processor().extract_document(pdf, routing_policy="FAST")
    assert _tables(result) == []
    assert "RULED_TABLE_CANDIDATES_LEFT_AS_TEXT:1:0" in result.pages[0].warnings
    text = " ".join(element.text for element in result.pages[0].elements)
    assert text.count("agrees to follow them") >= 8


def test_existing_aligned_numeric_table_keeps_precedence(tmp_path: Path) -> None:
    pdf = make_scanned_structured_pdf(tmp_path / "scanned.pdf")
    result = _worker_processor().extract_document(pdf)
    tables = _tables(result)
    assert len(tables) == 1
    assert tables[0].data["reconstruction"] == "aligned-numeric-ocr-table-v1"
    assert not any(warning.startswith("RULED_") for warning in result.warnings)


def _page_result(ruled: RuledTableDetection | None) -> PageResult:
    geometry = PageGeometry(612, 792, 0, pixel_width=1700, pixel_height=2200)
    return PageResult(0, "page-0", geometry, PageContentClassification.IMAGE_SCAN, PageProcessingSource.OCR_RECOGNITION, PageStatus.SUCCESS, "", ruled_tables=ruled)


def test_table_less_path_is_unchanged_and_json_omits_the_field() -> None:
    from platen_document.engine.contracts import DocumentResult, SourceMetadata

    empty = _page_result(None)
    assert _ocr_structured_elements(empty, enable_scanned_table_recognition=True, enable_ruled_tables=True) == _ocr_structured_elements(empty)
    document = DocumentResult("2", "id", SourceMetadata("s", 1), (empty,))
    assert "ruled_tables" not in document.to_dict()["pages"][0]
    detected = _page_result(RuledTableDetection(1700, 2200))
    assert document.to_dict() == DocumentResult("2", "id", SourceMetadata("s", 1), (empty,)).to_dict()
    assert "ruled_tables" in DocumentResult("2", "id", SourceMetadata("s", 1), (detected,)).to_dict()["pages"][0]


def test_warning_codes_carry_counts_only(tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "form.pdf", _form_page())
    result = _worker_processor().extract_document(pdf, routing_policy="FAST")
    for warning in result.warnings:
        if warning.startswith("RULED_"):
            assert re.fullmatch(r"RULED_[A-Z_]+:\d+:\d+", warning)
