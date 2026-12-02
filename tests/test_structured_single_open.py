from pathlib import Path

import pymupdf
import pytest

from platen_document.engine import structured
from platen_document.engine.structured import StructuredDocumentProcessor

FIXTURE = Path(__file__).parent / "fixtures" / "normal_text.pdf"


def _track_opens(monkeypatch):
    opened = []
    real = pymupdf.open

    def tracking(*args, **kwargs):
        document = real(*args, **kwargs)
        opened.append(document)
        return document

    monkeypatch.setattr(pymupdf, "open", tracking)
    return opened


def test_structured_native_pdf_opens_pymupdf_twice_not_three_times(monkeypatch):
    opened = _track_opens(monkeypatch)
    result = StructuredDocumentProcessor().process_document(FIXTURE)
    assert result.pages
    # one handle for the call's own steps + one inside the OCR worker
    assert len(opened) == 2
    assert all(document.is_closed for document in opened)


def test_structured_handle_is_closed_when_page_limit_rejects(monkeypatch):
    opened = _track_opens(monkeypatch)
    monkeypatch.setattr(structured, "structured_max_pages", lambda: 0)
    with pytest.raises(ValueError, match="configured page limit"):
        StructuredDocumentProcessor().process_document(FIXTURE)
    assert len(opened) == 1 and opened[0].is_closed
