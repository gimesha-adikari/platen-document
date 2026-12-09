"""Low-confidence OCR junk lines are dropped from structured output (count-only warning)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pymupdf as fitz

from platen_document.engine.contracts import (
    Confidence,
    OCRLine,
    OCRToken,
    PageContentClassification,
    PageGeometry,
    PageProcessingSource,
    PageResult,
    PageStatus,
    Rect,
)
from platen_document.engine.structured import (
    StructuredDocumentProcessor,
    _junk_ocr_line_ids,
    render_structured_markdown,
)

BODY = [
    "The committee reviewed the annual figures carefully",
    "and agreed on the next steps for the period",
    "before the board meeting at the end of March",
]


def _page(lines: list[tuple[str, float | None]]) -> PageResult:
    """One OCR line per (text, mean confidence 0-100 or None), 30 points apart."""
    tokens: list[OCRToken] = []
    ocr_lines: list[OCRLine] = []
    for index, (text, confidence) in enumerate(lines):
        y = 60.0 + index * 30.0
        x = 60.0
        ids = []
        for word_index, word in enumerate(text.split()):
            token_id = f"t-{index}-{word_index}"
            ids.append(token_id)
            value = None if confidence is None else Confidence(confidence, "0_100", "test")
            tokens.append(OCRToken(token_id, word, Rect(x, y, len(word) * 6.0, 10.0), confidence=value, line_id=f"l-{index}"))
            x += len(word) * 6.0 + 4.0
        ocr_lines.append(OCRLine(f"l-{index}", text, Rect(60.0, y, x - 64.0, 10.0), tuple(ids)))
    return PageResult(
        page_index=0, page_id="page-0", geometry=PageGeometry(600.0, 800.0),
        content_classification=PageContentClassification.IMAGE_SCAN,
        processing_source=PageProcessingSource.OCR_RECOGNITION, status=PageStatus.SUCCESS,
        text="\n".join(text for text, _ in lines), tokens=tuple(tokens), lines=tuple(ocr_lines),
        reading_order=tuple(token.id for token in tokens),
    )


def _junk_texts(lines: list[tuple[str, float | None]]) -> list[str]:
    page = _page(lines)
    junk = _junk_ocr_line_ids(page)
    return [line.text for line in page.lines if line.id in junk]


def test_low_confidence_symbol_noise_is_junk() -> None:
    assert _junk_texts([("~ ;: ,'", 20.0), ("=-", 41.0), ("|/", 44.9)]) == ["~ ;: ,'", "=-", "|/"]


def test_real_short_lines_recognised_with_confidence_stay() -> None:
    lines = [("Yes", 90.0), ("12", 88.0), ("1.", 80.0), ("•", 45.0)]
    assert _junk_texts(lines) == []


def test_low_confidence_lines_of_letters_stay() -> None:
    # Handwriting comes back with low confidence but mostly letters; it is
    # kept. Sinhala vowel signs are combining marks and count as letters.
    lines = [("Nimal Perera", 30.0), ("Colombo 07", 25.0), ("කොළඹ නගරය", 30.0), ("சென்னை", 30.0)]
    assert _junk_texts(lines) == []


def test_short_low_confidence_lines_are_junk_even_with_letters() -> None:
    # Documented: at most 3 visible characters under 45 is noise, including a
    # list number the engine could not read with confidence.
    assert _junk_texts([("1.", 30.0), ("ab", 20.0), ("Yes", 44.0)]) == ["1.", "ab", "Yes"]


def test_lines_without_confidences_are_never_junk() -> None:
    assert _junk_texts([("~ ;:", None), ("1.", None)]) == []


def test_structured_result_drops_junk_and_warns_with_a_count_only(tmp_path: Path) -> None:
    page = _page([(BODY[0], 92.0), ("~ ;:", 18.0), (BODY[1], 90.0), ("=|", 30.0), (BODY[2], 91.0), ("12", 88.0)])
    path = tmp_path / "source.pdf"
    with fitz.open() as document:
        document.new_page(width=600, height=800)
        document.save(str(path))
    worker = SimpleNamespace(process_document=lambda *args, **kwargs: SimpleNamespace(pages=(page,)))
    result = StructuredDocumentProcessor(ocr_worker=worker).process_document(path)
    markdown = render_structured_markdown(result)
    assert result.validation["valid"] is True
    assert "LOW_CONFIDENCE_OCR_LINES_DROPPED:2:0" in result.pages[0].warnings
    assert "LOW_CONFIDENCE_OCR_LINES_DROPPED:2:0" in result.warnings
    assert "~" not in markdown and "=|" not in markdown
    assert all(text in markdown for text in BODY)
    assert "12" in markdown
    assert not any("~" in warning or "=|" in warning for warning in result.warnings)


def test_structured_result_without_junk_has_no_warning(tmp_path: Path) -> None:
    page = _page([(BODY[0], 92.0), (BODY[1], 90.0), (BODY[2], 91.0)])
    path = tmp_path / "source.pdf"
    with fitz.open() as document:
        document.new_page(width=600, height=800)
        document.save(str(path))
    worker = SimpleNamespace(process_document=lambda *args, **kwargs: SimpleNamespace(pages=(page,)))
    result = StructuredDocumentProcessor(ocr_worker=worker).process_document(path)
    assert not any(warning.startswith("LOW_CONFIDENCE_OCR_LINES_DROPPED") for warning in result.warnings)
