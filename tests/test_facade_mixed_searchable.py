"""Searchable PDFs and highlights for documents mixing text-layer and scanned pages."""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path

import pytest

import platen_document as pd
from facade_fixtures import encrypt_pdf, make_scanned_pdf, make_text_pdf


def _combine(target: Path, parts: list[tuple[Path, int]], rotations: dict[int, int] | None = None) -> Path:
    """Build a PDF from (source, page_index) parts; optional /Rotate per output page."""
    import pypdfium2 as pdfium

    combined = pdfium.PdfDocument.new()
    for source_path, page_index in parts:
        source = pdfium.PdfDocument(str(source_path))
        combined.import_pages(source, [page_index])
        source.close()
    for index, angle in (rotations or {}).items():
        combined[index].set_rotation(angle)
    combined.save(str(target))
    combined.close()
    return target


@pytest.fixture(scope="module")
def sources(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("mixed")
    text = make_text_pdf(root / "text.pdf")
    scan = make_scanned_pdf(root / "scan.pdf")
    rotated_scan = make_scanned_pdf(root / "rotated-scan.pdf", 90)
    mixed = _combine(root / "mixed.pdf", [(text, 0), (scan, 0), (text, 1)])
    return {
        "text": text,
        "scan": scan,
        "mixed": mixed,
        # page 2: image content rotated 90 degrees (OSD corrects it)
        "mixed_rotated": _combine(root / "mixed-rotated.pdf", [(text, 0), (rotated_scan, 0), (scan, 0), (text, 2)]),
        # page 2: a scan with a /Rotate 90 page attribute (renderer limitation)
        "mixed_rotate_attr": _combine(root / "mixed-rotate-attr.pdf", [(text, 0), (scan, 0)], rotations={1: 90}),
        "scans": make_scanned_pdf(root / "scans.pdf", 0, 0),
        "locked": encrypt_pdf(mixed, root / "mixed-locked.pdf", "pw"),
    }


def _page_texts_pdfium(path: Path) -> list[str]:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        return [page.get_textpage().get_text_range() for page in document]
    finally:
        document.close()


def _page_texts_pdfplumber(path: Path) -> list[str]:
    import pdfplumber

    with pdfplumber.open(str(path)) as document:
        return [page.extract_text() or "" for page in document.pages]


def _geometry(path: Path) -> list[tuple[float, float, int]]:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        return [(round(page.get_width(), 1), round(page.get_height(), 1), page.get_rotation()) for page in document]
    finally:
        document.close()


def _assert_every_page_has_text(path: Path, minimum_chars: int = 10) -> None:
    for extractor in (_page_texts_pdfium, _page_texts_pdfplumber):
        texts = extractor(path)
        assert all(len(text.strip()) >= minimum_chars for text in texts), (extractor.__name__, [len(t) for t in texts])
    with pd.open(path) as doc:
        assert all(page.text.strip() for page in doc.extract().pages)


def test_mixed_document_searchable_order_and_text(sources, tmp_path):
    target = tmp_path / "mixed-searchable.pdf"
    with pd.open(sources["mixed"]) as doc:
        result = doc.searchable(target)
        facade_scan_text = doc.pages[1].text
    assert result.pages == (1, 2, 3) and result.ocr_pages == (2,)
    texts = _page_texts_pdfium(target)
    assert len(texts) == 3
    assert "Invoice 1001" in texts[0] and "committee" in texts[1] and "Second page heading" in texts[2]
    assert _geometry(target) == _geometry(sources["mixed"])
    _assert_every_page_has_text(target)
    wanted = set(facade_scan_text.split())
    assert len(wanted & set(texts[1].split())) >= 0.9 * len(wanted)


def test_mixed_document_with_rotated_scans(sources, tmp_path):
    target = tmp_path / "rotated.pdf"
    with pd.open(sources["mixed_rotated"]) as doc:
        result = doc.searchable(target)
    assert result.ocr_pages == (2, 3)
    assert _geometry(target) == _geometry(sources["mixed_rotated"])
    texts = _page_texts_pdfium(target)
    assert "Invoice 1001" in texts[0] and "committee" in texts[1] and "committee" in texts[2] and "Third page" in texts[3]


def test_rotate_attribute_on_scanned_page_is_rendered(sources, tmp_path, monkeypatch):
    # Until 0.2.1 a scanned page with /Rotate raised NotSupported. 0.2.2 writes the
    # invisible text layer in the page's displayed orientation instead.
    scratch = _private_tempdir(monkeypatch, tmp_path)
    target = tmp_path / "rot.pdf"
    with pd.open(sources["mixed_rotate_attr"]) as doc:
        assert doc.searchable(target).ocr_pages == (2,)
        assert doc.searchable(tmp_path / "text-only.pdf", pages=[1]).ocr_pages == ()
    assert _geometry(target) == _geometry(sources["mixed_rotate_attr"])
    texts = _page_texts_pdfium(target)
    assert "Invoice 1001" in texts[0] and "committee" in texts[1]
    assert list(scratch.iterdir()) == []


def test_all_scanned_path_is_unchanged(sources, tmp_path, monkeypatch):
    from platen_document import _document

    def fail(*_args, **_kwargs):
        raise AssertionError("pure-scan documents must not take the mixed path")

    monkeypatch.setattr(_document, "_write_mixed_searchable", fail)
    target = tmp_path / "scans.pdf"
    with pd.open(sources["scans"]) as doc:
        assert doc.searchable(target).ocr_pages == (1, 2)
    _assert_every_page_has_text(target)
    with pd.open(sources["text"]) as doc:
        doc.searchable(tmp_path / "text.pdf")
    assert (tmp_path / "text.pdf").read_bytes() == sources["text"].read_bytes()


def test_password_protected_mixed(sources, tmp_path):
    target = tmp_path / "locked-out.pdf"
    with pytest.raises(pd.PasswordRequired):
        pd.open(sources["locked"]).searchable(target)
    assert not target.exists()
    with pd.open(sources["locked"], password="pw") as doc:
        assert doc.searchable(target).ocr_pages == (2,)
    assert len(_page_texts_pdfium(target)) == 3  # output is not encrypted (documented)
    _assert_every_page_has_text(target)


def test_pages_subset_on_mixed(sources, tmp_path):
    target = tmp_path / "subset.pdf"
    with pd.open(sources["mixed_rotated"]) as doc:
        result = doc.searchable(target, pages="2-4")
    assert result.pages == (2, 3, 4) and result.ocr_pages == (2, 3)
    texts = _page_texts_pdfium(target)
    assert len(texts) == 3 and "committee" in texts[0] and "Third page" in texts[2]
    assert _geometry(target) == _geometry(sources["mixed_rotated"])[1:]


def _private_tempdir(monkeypatch, tmp_path) -> Path:
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    return scratch


def test_cancel_after_render_leaves_no_temp_files_or_output(sources, tmp_path, monkeypatch):
    scratch = _private_tempdir(monkeypatch, tmp_path)
    stop = threading.Event()
    original = pd.DocumentProcessor.make_searchable_pdf

    def render_then_cancel(self, *args, **kwargs):
        value = original(self, *args, **kwargs)
        stop.set()
        return value

    monkeypatch.setattr(pd.DocumentProcessor, "make_searchable_pdf", render_then_cancel)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    with pd.open(sources["mixed"]) as doc:
        with pytest.raises(pd.OperationCancelled):
            doc.searchable(out_dir / "never.pdf", cancel=stop)
    assert list(scratch.iterdir()) == []
    assert list(out_dir.iterdir()) == []


def test_cancel_during_ocr_and_timeout_leave_nothing(sources, tmp_path, monkeypatch):
    scratch = _private_tempdir(monkeypatch, tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    with pd.open(sources["locked"], password="pw") as doc:  # forces a decrypted working copy
        with pytest.raises(pd.OperationCancelled):
            doc.searchable(out_dir / "a.pdf", cancel=lambda: True)
        calls = []

        def cancel_on_second_check() -> bool:
            calls.append(1)
            return len(calls) > 2

        with pytest.raises(pd.OperationCancelled):
            doc.searchable(out_dir / "b.pdf", cancel=cancel_on_second_check)
    assert list(scratch.iterdir()) == []
    assert list(out_dir.iterdir()) == []


def test_existing_output_survives_a_failed_run(sources, tmp_path, monkeypatch):
    target = tmp_path / "keep.pdf"
    target.write_bytes(b"previous")
    stop = threading.Event()
    original = pd.DocumentProcessor.make_searchable_pdf

    def render_then_cancel(self, *args, **kwargs):
        value = original(self, *args, **kwargs)
        stop.set()
        return value

    monkeypatch.setattr(pd.DocumentProcessor, "make_searchable_pdf", render_then_cancel)
    with pd.open(sources["mixed"]) as doc, pytest.raises(pd.OperationCancelled):
        doc.searchable(target, cancel=stop)
    assert target.read_bytes() == b"previous"


def test_highlight_on_mixed_document(sources, tmp_path):
    from pypdf import PdfReader

    target = tmp_path / "hl.pdf"
    with pd.open(sources["mixed"]) as doc:
        result = doc.highlight(["invoice", "committee", "shipping"], target)
    assert result.not_found == ()
    # the scanned fixture page also says "Invoice 20418"
    assert sorted((match.term, match.page) for match in result.matches) == [
        ("committee", 2), ("invoice", 1), ("invoice", 2), ("shipping", 3),
    ]
    assert result.ocr_pages == (2,)
    reader = PdfReader(str(target))
    assert [len(page.get("/Annots") or []) for page in reader.pages] == [1, 2, 1]
    assert _geometry(target) == _geometry(sources["mixed"])
