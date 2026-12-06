"""Stage 2 of the 0.2 facade: pd.open, Document, pd.convert (generated fixtures only)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import platen_document as pd
from facade_fixtures import PAGE_TEXTS, encrypt_pdf, make_scanned_pdf, make_table_pdf, make_text_pdf
from ocr_fixtures import words

PASSWORD = "open-sesame"


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("facade")
    text = make_text_pdf(root / "text.pdf")
    corrupt = root / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Catalog >> garbage without xref")
    not_pdf = root / "notes.pdf"
    not_pdf.write_text("just text", encoding="utf-8")
    return {
        "text": text,
        "table": make_table_pdf(root / "table.pdf"),
        "scan": make_scanned_pdf(root / "scan.pdf"),
        "scan3": make_scanned_pdf(root / "scan3.pdf", 0, 0, 0),
        "rotated": make_scanned_pdf(root / "rotated.pdf", 90),
        "locked": encrypt_pdf(text, root / "locked.pdf", PASSWORD),
        "corrupt": corrupt,
        "not_pdf": not_pdf,
    }


def _pdf_text(path: Path) -> str:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        return "\n".join(page.get_textpage().get_text_range() for page in document)
    finally:
        document.close()


def _contains_words(found: str, expected: str, minimum: float = 0.8) -> bool:
    found_words = set(word.strip(".,").lower() for word in words(found))
    wanted = [word.strip(".,").lower() for word in words(expected)]
    return sum(word in found_words for word in wanted) >= minimum * len(wanted)


# -- package surface -------------------------------------------------------------------

def test_import_is_lazy_and_fast():
    code = (
        "import sys, time; t = time.perf_counter(); import platen_document as pd; "
        "elapsed = time.perf_counter() - t; "
        "heavy = [m for m in ('pymupdf', 'fitz', 'pypdfium2', 'tesserocr', 'pdfplumber', "
        "'platen_document.api', 'platen_document.engine') if m in sys.modules]; "
        "assert not heavy, heavy; print(elapsed)"
    )
    completed = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert float(completed.stdout) < 1.0


def test_exports_and_version():
    for name in ("open", "convert", "Document", "Options", "PageText", "DocumentText", "PlatenError",
                 "DocumentProcessor", "EngineConfiguration", "MarkupAction", "OCRProfile", "errors"):
        assert name in pd.__all__ and getattr(pd, name) is not None
    assert isinstance(pd.__version__, str) and pd.__version__
    assert (Path(pd.__file__).parent / "py.typed").is_file()
    assert pd.DocumentEngine is pd.DocumentProcessor
    with pytest.raises(AttributeError):
        _ = pd.no_such_name


# -- text layer --------------------------------------------------------------------------

def test_text_pdf_uses_text_layer_and_matches_advanced_layer(fixtures):
    with pd.open(fixtures["text"]) as doc:
        assert doc.page_count == 3
        result = doc.extract()
        assert result.text_layer_pages == (1, 2, 3) and result.ocr_pages == ()
        assert all(line in doc.text for page in PAGE_TEXTS for line in page)
        assert doc.pages[1].text.startswith("Second page heading")
    processor = pd.DocumentProcessor()
    assert result.text == processor.render_text(processor.extract_text(fixtures["text"]))


def test_open_is_lazy_and_cheap(fixtures, monkeypatch):
    from platen_document import _document

    def boom(*_args, **_kwargs):
        raise AssertionError("pd.open must not read the PDF")

    monkeypatch.setattr(_document, "_preflight", boom)
    doc = pd.open(fixtures["text"])
    assert doc._processor is None
    doc.close()


def test_pages_sequence(fixtures):
    with pd.open(fixtures["text"]) as doc:
        assert len(doc.pages) == 3
        assert [page.number for page in doc.pages] == [1, 2, 3]
        assert doc.pages[-1].number == 3
        assert [page.number for page in doc.pages[1:]] == [2, 3]
        assert doc.pages[0].source == "text_layer" and not doc.pages[0].used_ocr
        with pytest.raises(IndexError):
            _ = doc.pages[3]


def test_page_selection_on_open_and_per_call(fixtures):
    with pd.open(fixtures["text"], pages="2-3") as doc:
        assert [page.number for page in doc.pages] == [2, 3]
        assert "Invoice" not in doc.text and "Third page" in doc.text
        assert doc.extract(pages=[-3]).text.startswith("Invoice 1001")
        markdown = doc.markdown()
        assert markdown.pages == (2, 3) and "Invoice" not in markdown.markdown
        with pytest.raises(pd.PageOutOfRange):
            doc.extract(pages=4)


def test_page_cache_avoids_repeat_work(fixtures, monkeypatch):
    with pd.open(fixtures["text"]) as doc:
        first = doc.pages[0].text
        processor = doc._processor
        calls = []
        original = processor.extract_text

        def counting(*args, **kwargs):
            calls.append(kwargs.get("page_indices"))
            return original(*args, **kwargs)

        monkeypatch.setattr(processor, "extract_text", counting)
        assert doc.pages[0].text == first
        doc.extract()
        assert calls == [[1, 2]]
        doc.extract()
        assert calls == [[1, 2]]


def test_cache_invalidates_when_file_changes(fixtures, tmp_path):
    path = make_text_pdf(tmp_path / "changing.pdf", (("Old words",),))
    with pd.open(path) as doc:
        assert "Old words" in doc.text
        make_text_pdf(path, (("New words here",), ("Second",)))
        assert "New words here" in doc.text and doc.page_count == 2


def test_markdown_and_tables(fixtures):
    with pd.open(fixtures["text"]) as doc:
        markdown = doc.markdown()
        assert str(markdown).startswith("## Invoice 1001") and markdown.ocr_pages == ()
        assert markdown.pages == (1, 2, 3)
        processor = pd.DocumentProcessor()
        assert markdown.markdown == processor.to_markdown(fixtures["text"])
    with pd.open(fixtures["table"]) as doc:
        (table,) = doc.tables
        assert table.page == 1 and table.headers == ("Item", "Qty", "Price")
        assert table.rows == (("Apple", "3", "1.20"), ("Pear", "5", "2.40"))
        assert "| Apple | 3 | 1.20 |" in doc.markdown().markdown


# -- scans ---------------------------------------------------------------------------------

def test_scanned_pdf_uses_ocr_and_matches_advanced_layer(fixtures):
    from ocr_fixtures import GROUND_TRUTH

    with pd.open(fixtures["scan"]) as doc:
        result = doc.extract()
        assert result.ocr_pages == (1,) and result.pages[0].source == "ocr"
        assert _contains_words(result.text, GROUND_TRUTH)
    processor = pd.DocumentProcessor()
    assert result.text == processor.render_text(processor.extract_text(fixtures["scan"]))


def test_rotated_scan_is_read(fixtures):
    from ocr_fixtures import GROUND_TRUTH

    with pd.open(fixtures["rotated"]) as doc:
        assert doc.pages[0].used_ocr
        assert _contains_words(doc.text, GROUND_TRUTH)


def test_missing_language_data_is_typed(fixtures):
    with pd.open(fixtures["scan"], languages=["xyz"]) as doc:
        with pytest.raises(pd.LanguageDataMissing) as caught:
            _ = doc.text
    assert caught.value.code == "language_data_missing" and "xyz" in caught.value.missing


# -- passwords and broken input -----------------------------------------------------------

def test_password_handling_is_uniform(fixtures, tmp_path):
    with pytest.raises(pd.PasswordRequired) as required:
        _ = pd.open(fixtures["locked"]).page_count
    assert required.value.hint
    with pytest.raises(pd.WrongPassword):
        _ = pd.open(fixtures["locked"], password="nope").text
    with pd.open(fixtures["locked"], password=PASSWORD) as doc:
        assert doc.page_count == 3
        assert doc.text.startswith("Invoice 1001")
        assert doc.markdown(pages="1").markdown.startswith("## Invoice 1001")
        written = doc.highlight("total", tmp_path / "locked-highlight.pdf")
        assert [match.page for match in written.matches] == [1]
    for operation in ("markdown", "extract"):
        with pytest.raises(pd.PasswordRequired):
            getattr(pd.open(fixtures["locked"]), operation)()


def test_corrupt_missing_and_non_pdf_inputs(fixtures, tmp_path):
    with pytest.raises(pd.CorruptDocument):
        _ = pd.open(fixtures["corrupt"]).page_count
    with pytest.raises(pd.DocumentNotFound):
        pd.open(tmp_path / "missing.pdf")
    with pytest.raises(pd.UnsupportedFormat):
        _ = pd.open(fixtures["not_pdf"]).text
    with pytest.raises(pd.UnsupportedFormat):
        pd.open(tmp_path)
    with pytest.raises(pd.InvalidOptions):
        pd.open(fixtures["text"], pages="zero")


# -- cancel, timeout, threads, lifecycle ---------------------------------------------------

def test_cancel_mid_run_keeps_finished_pages(fixtures):
    doc = pd.open(fixtures["scan3"])
    with pytest.raises(pd.OperationCancelled) as caught:
        doc.extract(cancel=lambda: len(doc._page_cache) >= 1)
    assert caught.value.code == "cancelled"
    assert {key[0] for key in doc._page_cache} == {0}
    event = threading.Event()
    event.set()
    with pytest.raises(pd.OperationCancelled):
        doc.extract(cancel=event)
    assert doc.pages[0].used_ocr  # served from the cache, no cancel signal now
    doc.close()


def test_timeout_between_pages(fixtures):
    doc = pd.open(fixtures["scan3"], timeout=0.05)
    with pytest.raises(pd.OperationTimeout) as caught:
        _ = doc.text
    assert isinstance(caught.value, TimeoutError) and caught.value.code == "timeout"
    assert len(doc._page_cache) < 3
    doc.close()


def test_two_documents_in_two_threads(fixtures):
    expected = {name: pd.open(fixtures[name]).text for name in ("text", "scan")}
    results: dict[str, str] = {}
    errors: list[BaseException] = []

    def run(name: str) -> None:
        try:
            with pd.open(fixtures[name]) as doc:
                results[name] = doc.text
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(name,)) for name in ("text", "scan", "text", "scan")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not errors and results == expected


def test_context_manager_closes(fixtures):
    with pd.open(fixtures["text"]) as doc:
        assert doc.page_count == 3
    with pytest.raises(pd.DocumentClosed):
        _ = doc.text
    assert "closed" in repr(doc)


# -- writing outputs -------------------------------------------------------------------------

def test_searchable_pdf_from_scan(fixtures, tmp_path):
    with pd.open(fixtures["scan"]) as doc:
        written = doc.searchable(tmp_path / "out" / "searchable.pdf")
    assert written.ocr_pages == (1,) and written.pages == (1,)
    assert "committee" in _pdf_text(tmp_path / "out" / "searchable.pdf")


def test_highlight_terms(fixtures, tmp_path):
    from pypdf import PdfReader

    with pd.open(fixtures["text"]) as doc:
        result = doc.highlight(["invoice", "total", "absent words"], tmp_path / "hl.pdf")
    assert result.not_found == ("absent words",)
    assert {(match.term, match.page) for match in result.matches} == {("invoice", 1), ("total", 1)}
    annotations = PdfReader(str(tmp_path / "hl.pdf")).pages[0].get("/Annots") or []
    assert len(annotations) == 2
    with pytest.raises(pd.InvalidOptions):
        pd.open(fixtures["text"]).highlight([], tmp_path / "x.pdf")


def test_highlight_page_subset(fixtures, tmp_path):
    from pypdf import PdfReader

    with pd.open(fixtures["text"]) as doc:
        result = doc.highlight("payment", tmp_path / "subset.pdf", pages="2-3")
    assert result.pages == (2, 3) and [match.page for match in result.matches] == [3]
    assert len(PdfReader(str(tmp_path / "subset.pdf")).pages) == 2


@pytest.mark.parametrize("suffix", [".md", ".txt", ".json", ".pdf"])
def test_convert_formats(fixtures, tmp_path, suffix):
    target = tmp_path / f"converted{suffix}"
    result = pd.convert(fixtures["text"], target)
    assert result.format == suffix.lstrip(".") and result.pages == (1, 2, 3)
    if suffix == ".pdf":
        assert "Invoice 1001" in _pdf_text(target)
        return
    body = target.read_text(encoding="utf-8")
    if suffix == ".json":
        data = json.loads(body)
        assert data["kind"] == "document_text" and data["text_layer_pages"] == [1, 2, 3]
        jsonschema = pytest.importorskip("jsonschema")
        jsonschema.validate(data, json.loads(pd.schema_path().read_text(encoding="utf-8")))
    else:
        assert "Invoice 1001" in body


def test_convert_scan_with_options(fixtures, tmp_path):
    result = pd.convert(fixtures["scan3"], tmp_path / "scan.txt", pages=[2], timeout=120)
    assert result.pages == (2,) and result.ocr_pages == (2,)
    assert "committee" in (tmp_path / "scan.txt").read_text(encoding="utf-8")


def test_convert_rejects_unknown_formats(fixtures, tmp_path):
    with pytest.raises(pd.UnsupportedFormat):
        pd.convert(fixtures["text"], tmp_path / "out.xyz")
    with pytest.raises(pd.NotSupported):
        pd.convert(fixtures["text"], tmp_path / "out.docx")
    with pytest.raises(pd.NotSupported):
        pd.convert(fixtures["text"], tmp_path / "out.bin", format="docx")
    pd.convert(fixtures["text"], tmp_path / "out.bin", format="markdown")
    assert (tmp_path / "out.bin").read_text(encoding="utf-8").startswith("## Invoice")


def test_results_validate_against_schema(fixtures, tmp_path):
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(pd.schema_path().read_text(encoding="utf-8")))
    with pd.open(fixtures["table"]) as doc:
        results = [doc.extract(), doc.pages[0].result(), doc.markdown(), *doc.tables,
                   doc.highlight("Apple", tmp_path / "a.pdf"), doc.searchable(tmp_path / "s.pdf")]
        assert doc.to_dict() == doc.extract().to_dict()
    for result in results:
        assert validator.is_valid(result.to_dict()), result


def test_searchable_mixed_document_is_supported(fixtures, tmp_path):
    import pypdfium2 as pdfium

    mixed = tmp_path / "mixed.pdf"
    combined = pdfium.PdfDocument.new()
    for name in ("text", "scan"):
        source = pdfium.PdfDocument(str(fixtures[name]))
        combined.import_pages(source, [0])
        source.close()
    combined.save(str(mixed))
    combined.close()
    with pd.open(mixed) as doc:
        assert doc.extract().ocr_pages == (2,)
        # Formerly NotSupported; mixed documents are supported since feat/pd-mixed-searchable.
        assert doc.searchable(tmp_path / "mixed-out.pdf").ocr_pages == (2,)
        assert doc.searchable(tmp_path / "scan-only.pdf", pages=[2]).ocr_pages == (2,)
        assert doc.searchable(tmp_path / "text-only.pdf", pages=[1]).ocr_pages == ()
