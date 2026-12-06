"""0.2.2: password= on the structured/Markdown paths and typed password errors.

Fixtures come from ``structure_fixtures`` (no PyMuPDF). The structured page has
a native text layer, so no OCR engine is needed for these tests.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import platen_document as pd
from platen_document import DocumentProcessor, EngineConfiguration, PasswordRequired, WrongPassword
from platen_document.engine.errors import PDFPasswordError
from platen_document.engine.structured import StructuredDocumentResult

from structure_fixtures import make_encrypted_pdf, make_structured_pdf

PASSWORD = "s3cret"


@pytest.fixture(scope="module")
def encrypted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_encrypted_pdf(tmp_path_factory.mktemp("pw") / "encrypted.pdf", PASSWORD)


@pytest.fixture(scope="module")
def plain(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_structured_pdf(tmp_path_factory.mktemp("plain") / "plain.pdf")


@pytest.fixture(scope="module")
def processor() -> DocumentProcessor:
    return DocumentProcessor(EngineConfiguration())


def _calls(processor: DocumentProcessor, path: Path):
    return {
        "extract_document": lambda **kw: processor.extract_document(path, **kw),
        "to_markdown": lambda **kw: processor.to_markdown(path, **kw),
        "extract_markdown": lambda **kw: processor.extract_markdown(path, **kw),
        "extract_text": lambda **kw: processor.extract_text(path, **kw),
    }


@pytest.mark.parametrize("method", ["extract_document", "to_markdown", "extract_markdown", "extract_text"])
def test_missing_password_raises_password_required(processor: DocumentProcessor, encrypted: Path, method: str) -> None:
    with pytest.raises(PasswordRequired) as caught:
        _calls(processor, encrypted)[method]()
    error = caught.value
    assert isinstance(error, ValueError)  # pre-0.2.2 callers caught a bare ValueError
    assert "password authentication failed" in str(error)
    assert error.code == "password_required"
    assert isinstance(error.__cause__, PDFPasswordError)
    assert error.__cause__.reason == PDFPasswordError.REQUIRED


@pytest.mark.parametrize("method", ["extract_document", "to_markdown", "extract_markdown", "extract_text"])
def test_wrong_password_raises_wrong_password(processor: DocumentProcessor, encrypted: Path, method: str) -> None:
    with pytest.raises(WrongPassword) as caught:
        _calls(processor, encrypted)[method](password="not-it")
    error = caught.value
    assert isinstance(error, ValueError)
    assert "password authentication failed" in str(error)
    assert isinstance(error.__cause__, PDFPasswordError)
    assert error.__cause__.reason == PDFPasswordError.WRONG


def test_correct_password_opens_structured_and_markdown_paths(processor: DocumentProcessor, encrypted: Path) -> None:
    result = processor.extract_document(encrypted, password=PASSWORD)
    assert isinstance(result, StructuredDocumentResult)
    assert result.pages[0].processing_source == "NATIVE_EXTRACTION"
    # pdfplumber received the password too: the ruled table is found.
    assert any(element.type.value == "TABLE" for element in result.pages[0].elements)

    markdown = processor.to_markdown(encrypted, password=PASSWORD)
    assert "Annual Operations Review" in markdown
    assert "| North | 41 | 6 |" in markdown
    assert processor.extract_markdown(encrypted, password=PASSWORD) == markdown
    text_result = processor.extract_text(encrypted, password=PASSWORD)
    assert "Annual Operations Review" in processor.render_text(text_result)


def test_password_is_ignored_for_unencrypted_files(processor: DocumentProcessor, plain: Path) -> None:
    without = processor.to_markdown(plain)
    assert processor.to_markdown(plain, password="anything") == without
    assert processor.extract_document(plain, password="anything").pages[0].status == "SUCCESS"


def test_to_markdown_of_a_result_ignores_password(processor: DocumentProcessor, encrypted: Path) -> None:
    result = processor.extract_document(encrypted, password=PASSWORD)
    assert processor.to_markdown(result, password="unused") == processor.to_markdown(result)


def test_region_markup_password_errors_are_typed(processor: DocumentProcessor, encrypted: Path, tmp_path: Path) -> None:
    region = [pd.MarkupRegion(page_number=1, rect=pd.Rect(72, 60, 200, 30))]
    with pytest.raises(PasswordRequired):
        processor.apply_markup_regions(encrypted, tmp_path / "a.pdf", action="highlight", mode="manual", regions=region)
    with pytest.raises(WrongPassword):
        processor.apply_markup_regions(
            encrypted, tmp_path / "b.pdf", action="highlight", mode="manual", regions=region, password="nope",
        )


def test_facade_maps_engine_password_errors(encrypted: Path, tmp_path: Path) -> None:
    from platen_document._document import _translate

    assert isinstance(_translate(PDFPasswordError(PDFPasswordError.REQUIRED), None), PasswordRequired)
    assert isinstance(_translate(PDFPasswordError(PDFPasswordError.WRONG), None), WrongPassword)
    with pytest.raises(PasswordRequired):
        pd.open(encrypted).markdown()
    assert "North" in str(pd.open(encrypted, password=PASSWORD).markdown())
