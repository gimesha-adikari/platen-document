"""Stage 1 of the 0.2 facade: errors, the option model, results and the JSON schema."""

from __future__ import annotations

import dataclasses
import json
import threading

import pytest

from platen_document import errors
from platen_document._options import ISO_639_1_TO_TESSERACT, Options
from platen_document._results import (
    SCHEMA_VERSION,
    ConversionResult,
    DocumentText,
    HighlightMatch,
    HighlightResult,
    MarkdownResult,
    PageText,
    SearchableResult,
    Table,
    schema_path,
)


# -- errors ---------------------------------------------------------------------------

ALL_ERRORS = [getattr(errors, name) for name in errors.__all__ if name != "PlatenError"]


@pytest.mark.parametrize("cls", ALL_ERRORS, ids=lambda cls: cls.__name__)
def test_every_error_has_stable_code_and_hint(cls):
    exc = cls("something happened")
    assert isinstance(exc, errors.PlatenError)
    assert exc.code and exc.code == exc.code.lower() and " " not in exc.code
    assert exc.hint, f"{cls.__name__} needs a default hint"
    assert str(exc) == "something happened"
    assert exc.to_dict() == {"code": exc.code, "message": "something happened", "hint": exc.hint}


def test_error_codes_are_unique():
    codes = [cls.code for cls in ALL_ERRORS]
    assert len(codes) == len(set(codes))


def test_hint_can_be_overridden_and_builtin_bases_are_kept():
    assert errors.WrongPassword("x", hint="try again").hint == "try again"
    assert isinstance(errors.InvalidOptions("x"), ValueError)
    assert isinstance(errors.DocumentNotFound("x"), FileNotFoundError)
    assert isinstance(errors.PageOutOfRange("x"), IndexError)
    assert isinstance(errors.OperationTimeout("x"), TimeoutError)
    assert errors.LanguageDataMissing("x", missing=("deu",)).missing == ("deu",)


# -- options: pages -------------------------------------------------------------------

@pytest.mark.parametrize(
    ("value", "count", "expected"),
    [
        (None, 5, None),
        (3, 5, (2,)),
        ([1, 3, 3], 5, (0, 2)),
        ([-1], 5, (4,)),
        ([-1, 1], 5, (0, 4)),
        ("1-3,5", 5, (0, 1, 2, 4)),
        (" 2 - 3 , 1 ", 5, (0, 1, 2)),
        ("4", 4, (3,)),
        (range(2, 4), 5, (1, 2)),
        ((5, 1), 5, (0, 4)),
    ],
)
def test_page_selection(value, count, expected):
    assert Options(pages=value).page_indices(count) == expected


@pytest.mark.parametrize("value", [0, [0], "0", "3-1", "a", "1,,2", "-1", [], True, [1.0], 2.5, "", range(0, 2), range(1, 5, 2)])
def test_invalid_page_selection(value):
    with pytest.raises(errors.InvalidOptions) as caught:
        Options(pages=value)
    assert "1-based" in str(caught.value) or "pages" in str(caught.value)


@pytest.mark.parametrize(("value", "count"), [(6, 5), ("4-6", 5), ([-6], 5), ("9", 3)])
def test_page_out_of_range_is_checked_at_use(value, count):
    options = Options(pages=value)
    with pytest.raises(errors.PageOutOfRange):
        options.page_indices(count)


def test_all_indices_defaults_to_every_page():
    assert Options().all_indices(3) == (0, 1, 2)
    assert Options(pages="2").all_indices(3) == (1,)


# -- options: languages, timeout, cancel, merging -------------------------------------

@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("eng", ("eng",)),
        ("en", ("eng",)),
        ("en,de", ("eng", "deu")),
        ("eng+deu", ("eng", "deu")),
        (["EN", "si", "ta"], ("eng", "sin", "tam")),
        (["chi_sim", "zh"], ("chi_sim",)),
        (("eng", "eng"), ("eng",)),
    ],
)
def test_languages(value, expected):
    assert Options(languages=value).languages == expected


@pytest.mark.parametrize("value", ["auto", "english", "e", ["en", "12"], [], "", 5])
def test_invalid_languages(value):
    with pytest.raises(errors.InvalidOptions):
        Options(languages=value)


def test_engine_languages_defaults_to_english():
    assert Options().engine_languages == ("eng",)
    assert ISO_639_1_TO_TESSERACT["de"] == "deu"


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan"), "10", True])
def test_invalid_timeout(value):
    with pytest.raises(errors.InvalidOptions):
        Options(timeout=value)


def test_timeout_and_cancel_accept_numbers_events_and_callables():
    assert Options(timeout=2).timeout == 2.0
    Options(cancel=threading.Event())
    Options(cancel=lambda: False)
    with pytest.raises(errors.InvalidOptions):
        Options(cancel="stop")


def test_password_type_and_repr():
    with pytest.raises(errors.InvalidOptions):
        Options(password=1234)
    assert "s3cret" not in repr(Options(password="s3cret"))


def test_options_are_frozen_and_merge_per_call():
    base = Options(password="pw", pages="1-2", languages="en", timeout=5)
    with pytest.raises(dataclasses.FrozenInstanceError):
        base.timeout = 1  # type: ignore[misc]
    merged = base.merged(pages=3, timeout=None, languages=None)
    assert merged.pages == ((3, 3),) and merged.timeout == 5.0 and merged.password == "pw"
    assert base.merged() is base
    with pytest.raises(errors.InvalidOptions, match="unknown option"):
        base.merged(page=1)
    with pytest.raises(errors.InvalidOptions, match="unknown option"):
        Options.build(langs="en")


# -- results and the shipped schema ---------------------------------------------------

def _sample_results():
    page = PageText(index=0, text="Hello", source="text_layer", status="ok", width=612.0, height=792.0)
    scanned = PageText(index=2, text="Scan", source="ocr", status="ok", width=612.0, height=792.0, rotation=90)
    failed = PageText(index=3, text="", source="none", status="failed", width=1.0, height=1.0, error_code="RuntimeError")
    document = DocumentText._from_pages((page, scanned, failed), page_count=4, filename="a.pdf")
    return [
        page,
        document,
        MarkdownResult("# Hello", pages=(1, 3), page_count=4, ocr_pages=(3,), warnings=("W:1",)),
        Table(page=1, headers=("a", "b"), rows=(("1", "2"),), bbox=(1.0, 2.0, 3.0, 4.0), source="pdfplumber_native"),
        Table(page=2, headers=(), rows=()),
        SearchableResult("out.pdf", pages=(1, 2), ocr_pages=(2,)),
        HighlightMatch("total", 1, "Total"),
        HighlightResult("out.pdf", ("total", "x"), (HighlightMatch("total", 1, "Total"),), ("x",), (1,), ()),
        ConversionResult("out.md", "md", (1,), ()),
    ]


def test_document_text_joins_pages_and_reports_sources():
    document = _sample_results()[1]
    assert document.text == "Hello\n\nScan\n\n"
    assert document.ocr_pages == (3,)
    assert document.text_layer_pages == (1,)
    assert str(document) == document.text


def test_results_are_frozen():
    for result in _sample_results():
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(result, dataclasses.fields(result)[0].name, None)


def test_schema_file_is_shipped_and_versioned():
    schema = json.loads(schema_path().read_text(encoding="utf-8"))
    assert schema["$id"] == "urn:platen-document:facade:1"
    assert SCHEMA_VERSION.split(".")[0] == "1"
    kinds = {ref["$ref"].rsplit("/", 1)[1] for ref in schema["oneOf"]}
    assert kinds == {result.to_dict()["kind"] for result in _sample_results()}


def test_every_result_validates_against_the_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(schema_path().read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    for result in _sample_results():
        data = result.to_dict()
        assert data["schema_version"] == SCHEMA_VERSION
        json.dumps(data)  # JSON-safe
        errors_found = sorted(error.message for error in validator.iter_errors(data))
        assert not errors_found, (data["kind"], errors_found)


def test_schema_rejects_a_wrong_shape():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(schema_path().read_text(encoding="utf-8"))
    bad = _sample_results()[0].to_dict() | {"source": "magic"}
    assert not jsonschema.Draft202012Validator(schema).is_valid(bad)
