"""AUTO pages whose language cannot be detected are not page failures.

A page with no usable language evidence (``LanguageDecisionStatus.UNDETERMINED``)
used to raise ``LanguageDetectionUncertainError``, which failed the page and the
structured result's validation. Such a page is now recognized with the
languages AUTO detected on the document's other pages (else English): a blank
page settles as BLANK, a page with text keeps its text and carries a
``LANGUAGE_DETECTION_UNCERTAIN:<page>`` warning. Conflicting script evidence
(``UNCERTAIN``) still fails the page.

The detector and Tesseract are replaced by fakes at the orchestrator seam, so
these tests are deterministic and need no Tesseract installation.
"""

from __future__ import annotations

import io
from pathlib import Path

import pymupdf as fitz
import pytest
from PIL import Image

from platen_document.engine import orchestration
from platen_document.engine.contracts import PageStatus, Provenance, UnnormalizedPageOutput
from platen_document.engine.language_policy import (
    LanguageDecisionStatus,
    LanguageDetection,
    OCRLanguageMode,
    OCRLanguagePolicy,
)
from platen_document.engine.structured import StructuredDocumentProcessor

UNCERTAIN_WARNING = "LANGUAGE_DETECTION_UNCERTAIN"


def _scan_pdf(path: Path, pages: int) -> Path:
    """Image-only pages, so the native validator routes every page to OCR."""
    document = fitz.open()
    for index in range(pages):
        image = Image.new("RGB", (400, 520), (236, 236, 236))
        image.putpixel((10 + index, 10), (0, 0, 0))  # distinct, non-blank image data
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        page = document.new_page(width=300, height=390)
        page.insert_image(page.rect, stream=buffer.getvalue())
    document.save(path)
    document.close()
    return path


def detected(*languages: str) -> LanguageDetection:
    return LanguageDetection(
        OCRLanguagePolicy(OCRLanguageMode.EXPLICIT, languages),
        LanguageDecisionStatus.MULTILINGUAL_DETECTED if len(languages) > 1 else LanguageDecisionStatus.DETECTED,
        88.0,
        ("LATIN",),
        3,
        "best bounded candidate",
    )


def undetermined(reason: str = "no script evidence", scripts: tuple[str, ...] = ()) -> LanguageDetection:
    return LanguageDetection(None, LanguageDecisionStatus.UNDETERMINED, 12.0, scripts, 3, reason)


def uncertain(reason: str = "script mismatch") -> LanguageDetection:
    return LanguageDetection(None, LanguageDecisionStatus.UNCERTAIN, 30.0, ("LATIN", "TAMIL"), 3, reason)


class FakeOCR:
    """Records what the orchestrator asks Tesseract to recognize."""

    def __init__(self, texts: dict[int, str], plan: list[LanguageDetection]) -> None:
        self.texts = texts
        self.plan = list(plan)
        self.recognized: list[tuple[int, str]] = []


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, FakeOCR] = {}

    class FakeTesseract:
        def __init__(self, languages: str = "eng", *, timeout: float = 300.0, tessdata_dir=None, tesseract_binary=None, table_aware_ocr: bool = False) -> None:
            self.languages = languages
            self.timeout = timeout
            self.tessdata_dir = tessdata_dir
            self.tesseract_binary = tesseract_binary
            self.table_aware_ocr = table_aware_ocr

        def readiness(self) -> bool:
            return True

        def initialize(self) -> None:
            return None

        def probe(self, *_args, **_kwargs):
            raise AssertionError("the fake detector never probes")

        def recognize_page(self, page_id: str, raster) -> UnnormalizedPageOutput:
            page_index = int(page_id.rsplit("-", 1)[1])
            ocr = state["ocr"]
            ocr.recognized.append((page_index, self.languages))
            words = ocr.texts.get(page_index, "").split()
            items = tuple(
                {"kind": "word", "id": f"{page_id}-w{n}", "text": word, "bbox": [20 + 60 * n, 40, 70 + 60 * n, 60], "confidence": 0.9, "line_id": f"{page_id}-l0"}
                for n, word in enumerate(words)
            )
            return UnnormalizedPageOutput(
                page_id=page_id,
                text=" ".join(words),
                items=items,
                coordinate_space="pixel_top_left",
                provenance=Provenance(producer_id=f"fake-tesseract:{self.languages}"),
            )

    class FakeDetector:
        def __init__(self, **_kwargs) -> None:
            pass

        def detect(self, candidates, probe, probe_many=None) -> LanguageDetection:
            return state["ocr"].plan.pop(0)

    monkeypatch.setattr(orchestration, "TesseractAdapter", FakeTesseract)
    monkeypatch.setattr(orchestration, "FusedLanguageDetector", FakeDetector)
    monkeypatch.setattr(
        "platen_document.engine.language_catalog.get_installed_tesseract_languages",
        lambda: ("eng", "sin", "tam"),
    )

    def build(texts: dict[int, str], plan: list[LanguageDetection]):
        state["ocr"] = FakeOCR(texts, plan)
        worker = orchestration.OCRV2Worker(adapters={"tesseract_v2": FakeTesseract("eng")}, ocr_engine="system")
        return worker, state["ocr"]

    return build


def _structured(worker, pdf: Path, **kwargs):
    return StructuredDocumentProcessor(ocr_worker=worker).process_document(
        pdf, language="auto", language_mode="AUTO", **kwargs,
    )


def test_auto_blank_page_settles_blank_and_valid_without_warning(fake, tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "blank.pdf", 3)
    worker, ocr = fake({0: "hello world again", 1: "", 2: "more words here"}, [detected("eng"), undetermined(), detected("eng")])

    result = _structured(worker, pdf)

    assert [page.status for page in result.pages] == ["SUCCESS", "BLANK", "SUCCESS"]
    assert result.validation["valid"] is True
    assert not any(warning.startswith(UNCERTAIN_WARNING) for warning in result.warnings)
    # Only the warning every scanned page without a table gets; no language noise.
    assert result.pages[1].warnings == ("TABLE_STRUCTURE_UNAVAILABLE:1",)
    # Honest metadata: the language was not detected and none is claimed.
    language = result.pages[1].language
    assert language["status"] == "UNDETERMINED"
    assert language["detected"] == []
    assert language["mode"] == "AUTO"
    assert language["reason"] == "no script evidence"


def test_auto_text_page_without_script_keeps_content_and_warns(fake, tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "text.pdf", 3)
    worker, ocr = fake(
        {0: "first page text", 1: "1234 5678 9012", 2: "third page text"},
        [detected("eng", "sin"), undetermined(), detected("sin")],
    )

    result = _structured(worker, pdf)

    assert [page.status for page in result.pages] == ["SUCCESS", "SUCCESS", "SUCCESS"]
    assert result.validation["valid"] is True
    assert "1234" in " ".join(element.text or "" for element in result.pages[1].elements)
    assert f"{UNCERTAIN_WARNING}:1" in result.warnings
    assert f"{UNCERTAIN_WARNING}:1" in result.pages[1].warnings
    assert not any(warning == f"{UNCERTAIN_WARNING}:0" or warning == f"{UNCERTAIN_WARNING}:2" for warning in result.warnings)
    # The undetermined page is recognized after the others, with the whole
    # document's detections: sin (2 pages) before eng (1 page).
    assert ocr.recognized == [(0, "eng+sin"), (2, "sin"), (1, "sin+eng")]
    assert result.pages[1].language["status"] == "UNDETERMINED"
    assert result.pages[1].language["detected"] == []


def test_auto_fallback_is_english_when_no_page_was_detected(fake, tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "none.pdf", 2)
    worker, ocr = fake({0: "", 1: "42"}, [undetermined(), undetermined("insufficient OCR evidence")])

    result = _structured(worker, pdf)

    assert ocr.recognized == [(0, "eng"), (1, "eng")]
    assert [page.status for page in result.pages] == ["BLANK", "SUCCESS"]
    assert result.validation["valid"] is True
    assert result.warnings.count(f"{UNCERTAIN_WARNING}:1") == 1


@pytest.mark.parametrize("reason", ["no script evidence", "insufficient OCR evidence", "insufficient linguistic evidence"])
def test_every_undetermined_reason_is_covered(fake, tmp_path: Path, reason: str) -> None:
    pdf = _scan_pdf(tmp_path / "reason.pdf", 1)
    worker, _ocr = fake({0: "x y"}, [undetermined(reason, ("LATIN",))])

    result = _structured(worker, pdf)

    assert result.pages[0].status == "SUCCESS"
    assert result.validation["valid"] is True
    assert result.pages[0].language["scripts"] == ["LATIN"]
    assert result.pages[0].language["reason"] == reason


@pytest.mark.parametrize("reason", ["script mismatch", "unexplained script evidence"])
def test_conflicting_script_evidence_still_fails_the_page(fake, tmp_path: Path, reason: str) -> None:
    pdf = _scan_pdf(tmp_path / "uncertain.pdf", 2)
    worker, ocr = fake({0: "fine text", 1: "mixed"}, [detected("eng"), uncertain(reason)])

    ocr_result = worker.process_document(pdf, language="auto", language_mode="AUTO")

    failed = ocr_result.pages[1]
    assert failed.status is PageStatus.FAILED
    assert failed.failure_code == "LanguageDetectionUncertainError"
    assert failed.failure_message == reason
    assert ocr.recognized == [(0, "eng")]


def test_ordinary_auto_pages_are_unchanged(fake, tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "ordinary.pdf", 2)
    worker, ocr = fake({0: "alpha beta", 1: "gamma delta"}, [detected("eng"), detected("eng", "tam")])

    result = worker.process_document(pdf, language="auto", language_mode="AUTO")

    assert ocr.recognized == [(0, "eng"), (1, "eng+tam")]
    assert [page.text for page in result.pages] == ["alpha beta", "gamma delta"]
    assert [page.language.detected_languages for page in result.pages] == [("eng",), ("eng", "tam")]
    assert [page.language.language_status for page in result.pages] == ["DETECTED", "MULTILINGUAL_DETECTED"]


def test_deferred_page_keeps_page_order_and_progress_is_complete(fake, tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "order.pdf", 4)
    worker, _ocr = fake({0: "a b", 1: "", 2: "c d", 3: "e f"}, [detected("eng"), undetermined(), detected("eng"), detected("eng")])
    progress: list[tuple[int, int, int]] = []

    result = worker.process_document(
        pdf, language="auto", language_mode="AUTO",
        page_progress_callback=lambda done, total, page: progress.append((done, total, page.page_index)),
    )

    assert [page.page_index for page in result.pages] == [0, 1, 2, 3]
    assert [done for done, _total, _index in progress] == [1, 2, 3, 4]
    assert {total for _done, total, _index in progress} == {4}
    assert [index for _done, _total, index in progress] == [0, 2, 3, 1]


def test_explicit_language_never_defers(fake, tmp_path: Path) -> None:
    pdf = _scan_pdf(tmp_path / "explicit.pdf", 2)
    worker, ocr = fake({0: "one", 1: ""}, [])

    result = worker.process_document(pdf, language="eng", language_mode="EXPLICIT", languages=["eng"])

    assert ocr.recognized == [(0, "eng"), (1, "eng")]
    assert [page.language.language_status for page in result.pages] == ["REQUESTED", "REQUESTED"]


@pytest.mark.parametrize(
    ("detected_languages", "expected"),
    [
        ([], ("eng",)),
        (["sin"], ("sin",)),
        (["eng", "sin", "sin", "tam"], ("sin", "eng", "tam")),
        (["tam", "eng"], ("eng", "tam")),  # ties in code order
        (["a", "b", "c", "d", "d"], ("d", "a", "b")),  # bounded
    ],
)
def test_fallback_language_ranking(detected_languages: list[str], expected: tuple[str, ...]) -> None:
    assert orchestration.undetermined_fallback_languages(detected_languages) == expected
