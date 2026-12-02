import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from platen_document import DocumentProcessor
from platen_document.engine import orchestration
from platen_document.engine.contracts import PageGeometry

ROOT = Path(__file__).resolve().parents[1]
NATIVE = Path(__file__).parent / "fixtures" / "normal_text.pdf"
SCANNED = ROOT / "output" / "extraction-parity-01" / "inputs" / "approved-english.pdf"

needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")


def _query(result):
    return next(token.text for page in result.pages for token in page.tokens if len(token.text) >= 4 and token.text.isalpha())


def _canonical(path):
    """Annotation and text content; raw bytes differ run to run (random trailer /ID)."""
    import pymupdf

    with pymupdf.open(str(path)) as document:
        return [
            (
                page.get_text("text"),
                [
                    (a.type, tuple(round(v, 3) for v in a.rect), a.colors.get("stroke"), [tuple(round(c, 3) for c in v) for v in (a.vertices or [])])
                    for a in page.annots()
                ],
            )
            for page in document
        ]


def _cases():
    cases = [pytest.param(NATIVE, id="native")]
    if SCANNED.is_file():
        cases.append(pytest.param(SCANNED, marks=needs_tesseract, id="scanned"))
    return cases


@pytest.mark.parametrize("pdf", _cases())
def test_reused_result_gives_identical_output_and_no_ocr(pdf, tmp_path, monkeypatch):
    processor = DocumentProcessor()
    plain = processor.extract_text(pdf, routing_policy="FAST")
    query = _query(plain)
    baseline_out = tmp_path / "a.pdf"
    expected = processor.apply_markup(pdf, baseline_out, action="highlight", query=query)

    def forbidden(*args, **kwargs):
        raise AssertionError("OCR must not run when a result is supplied")

    monkeypatch.setattr(orchestration.OCRV2Worker, "process_document", forbidden)
    reused_out = tmp_path / "b.pdf"
    actual = processor.apply_markup(pdf, reused_out, action="highlight", query=query, result=plain)

    assert actual == expected
    assert _canonical(reused_out) == _canonical(baseline_out)
    assert any(annots for _text, annots in _canonical(reused_out))


def test_mismatched_result_is_rejected_like_regions(tmp_path):
    processor = DocumentProcessor()
    result = processor.extract_text(NATIVE, routing_policy="FAST")
    page = result.pages[0]
    bad_page = replace(page, geometry=replace(page.geometry, width=page.geometry.width + 50))
    bad = replace(result, pages=(bad_page,) + result.pages[1:])
    with pytest.raises(ValueError, match="geometry is not compatible"):
        processor.apply_markup(NATIVE, tmp_path / "o.pdf", action="highlight", query="x", result=bad)
    wrong_count = replace(result, source=replace(result.source, page_count=result.source.page_count + 1))
    with pytest.raises(ValueError, match="page count does not match"):
        processor.apply_markup(NATIVE, tmp_path / "o.pdf", action="highlight", query="x", result=wrong_count)


def test_partial_result_is_rejected(tmp_path):
    processor = DocumentProcessor()
    pdf = Path(__file__).resolve().parents[1] / "output" / "extraction-parity-01" / "inputs" / "approved-mixed-native-bilingual.pdf"
    if not pdf.is_file():
        pytest.skip("mixed fixture unavailable")
    partial = processor.extract_text(pdf, page_indices=[0])
    with pytest.raises(ValueError, match="every page"):
        processor.apply_markup(pdf, tmp_path / "o.pdf", action="highlight", query="x", result=partial)
