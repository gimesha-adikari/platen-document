import os
import shutil
import threading
import time
from dataclasses import replace
from pathlib import Path

import pymupdf
import pytest

from platen_document import DocumentProcessor
from platen_document.api.engine import EngineConfiguration
from platen_document.engine import orchestration
from platen_document.engine.adapters import TesseractAdapter
from platen_document.engine.contracts import UnnormalizedPageOutput
from platen_document.engine.errors import ConfigurationError, EngineUnavailableError, OCRCancellationError, RasterAdmissionError

INPUTS = Path(__file__).resolve().parents[1] / "output" / "extraction-parity-01" / "inputs"
pytestmark = pytest.mark.skipif(
    shutil.which("tesseract") is None or not (INPUTS / "approved-english.pdf").is_file(),
    reason="tesseract or parity fixtures unavailable",
)


def _pdf(tmp_path: Path, names: tuple[str, ...], pages: int | None = None) -> Path:
    target = tmp_path / "doc.pdf"
    with pymupdf.open() as out:
        for name in names:
            with pymupdf.open(str(INPUTS / name)) as src:
                out.insert_pdf(src)
        out.save(str(target))
    return target


def _processor(workers: int) -> DocumentProcessor:
    processor = DocumentProcessor(EngineConfiguration(max_parallel_pages=workers))
    # These tests exercise the system-Tesseract page path (they patch
    # TesseractAdapter); the bundled tesserocr engine is covered in
    # tests/test_tesserocr_engine.py.
    for worker in (processor._ocr_worker, processor._structured_processor.ocr_worker):
        worker.adapters.pop("tesserocr_v2", None)
    return processor


def _comparable(result):
    return replace(result, result_id="x")


def _children() -> list[int]:
    me = os.getpid()
    found = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                fields = Path(f"/proc/{entry}/stat").read_text().rsplit(")", 1)[1].split()
            except OSError:
                continue
            if int(fields[1]) == me:
                found.append(int(entry))
    return found


def _ocr_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("platen-ocr")]


def _fake_output(page_id: str) -> UnnormalizedPageOutput:
    return UnnormalizedPageOutput(
        page_id=page_id, text="w", coordinate_space="pixel_top_left", raw_output={},
        items=({"id": f"{page_id}-token-0", "text": "w", "bbox": [1, 1, 10, 10], "confidence": 90.0, "confidence_scale": "0_100", "block_id": "1", "line_id": "1:1:1"},
               {"kind": "line", "id": f"{page_id}-line-1", "text": "w", "bbox": [1, 1, 10, 10], "token_ids": [f"{page_id}-token-0"]}),
        provenance=None,
    )


@pytest.mark.parametrize("names,kwargs", [
    (("approved-english.pdf", "approved-bilingual.pdf", "approved-sinhala.pdf"), {}),
    (("approved-mixed-native-bilingual.pdf",), {}),
    (("approved-english.pdf", "approved-bilingual.pdf", "approved-sinhala.pdf"), {"page_indices": [0, 2]}),
])
def test_parallel_text_result_equals_serial(tmp_path, names, kwargs):
    pdf = _pdf(tmp_path, names)
    serial = _processor(1).extract_text(pdf, language="eng", **kwargs)
    parallel = _processor(2).extract_text(pdf, language="eng", **kwargs)
    assert _comparable(parallel) == _comparable(serial)


def test_parallel_structured_result_equals_serial(tmp_path):
    pdf = _pdf(tmp_path, ("approved-english.pdf", "approved-mixed-native-bilingual.pdf"))
    serial = _processor(1).extract_document(pdf, language="eng")
    parallel = _processor(2).extract_document(pdf, language="eng")
    assert parallel.pages == serial.pages and parallel.warnings == serial.warnings


def test_progress_callbacks_are_in_page_order(tmp_path):
    pdf = _pdf(tmp_path, ("approved-english.pdf", "approved-mixed-native-bilingual.pdf", "approved-english.pdf"))
    seen = []
    _processor(2).extract_text(pdf, page_progress_callback=lambda done, total, page: seen.append((done, total, page.page_index)))
    assert seen == [(1, 4, 0), (2, 4, 1), (3, 4, 2), (4, 4, 3)]
    assert not _ocr_threads()


def test_cancellation_stops_pending_and_leaks_nothing(tmp_path, monkeypatch):
    pdf = _pdf(tmp_path, ("approved-english.pdf",) * 4)
    calls = []

    def slow(self, page_id, raster, cancel):
        calls.append(page_id)
        for _ in range(100):
            cancel()
            time.sleep(0.02)
        return _fake_output(page_id)

    monkeypatch.setattr(TesseractAdapter, "recognize_page_interruptible", slow)
    state = {"n": 0}

    def cancel_after_a_moment():
        state["n"] += 1
        if state["n"] > 12:
            raise OCRCancellationError("stop")

    started = time.monotonic()
    with pytest.raises(OCRCancellationError):
        _processor(2).extract_text(pdf, cancellation_check=cancel_after_a_moment)
    assert time.monotonic() - started < 5
    assert len(calls) <= 2  # pending pages were never started
    assert not _ocr_threads() and not _children()


def test_page_error_matches_serial_and_first_fatal_error_wins(tmp_path, monkeypatch):
    pdf = _pdf(tmp_path, ("approved-english.pdf",) * 3)

    def flaky(self, page_id, raster, *args, **kwargs):
        if page_id == "page-1":
            raise EngineUnavailableError("boom")
        return _fake_output(page_id)

    monkeypatch.setattr(TesseractAdapter, "recognize_page_interruptible", flaky)
    monkeypatch.setattr(TesseractAdapter, "recognize_page", flaky)
    serial = _processor(1).extract_text(pdf)
    parallel = _processor(2).extract_text(pdf)
    assert [p.status for p in parallel.pages] == [p.status for p in serial.pages]
    assert parallel.pages[1].failure_code == serial.pages[1].failure_code == "EngineUnavailableError"

    # page 1 fails fatally in a worker while page 2's raster is rejected: page order wins
    def fatal(self, page_id, raster, *args, **kwargs):
        if page_id == "page-1":
            time.sleep(0.3)
            raise ConfigurationError("first")
        return _fake_output(page_id)

    monkeypatch.setattr(TesseractAdapter, "recognize_page_interruptible", fatal)
    real_prepare = orchestration.RasterPreparer.prepare
    count = {"n": 0}

    def prepare(self, page):
        count["n"] += 1
        if count["n"] == 3:
            raise RasterAdmissionError("second")
        return real_prepare(self, page)

    monkeypatch.setattr(orchestration.RasterPreparer, "prepare", prepare)
    with pytest.raises(ConfigurationError, match="first"):
        _processor(2).extract_text(pdf)
    assert not _ocr_threads() and not _children()


def test_worker_count_is_capped_by_global_tesseract_limit(tmp_path, monkeypatch):
    pdf = _pdf(tmp_path, ("approved-english.pdf",) * 4)
    live = {"now": 0, "max": 0}
    lock = threading.Lock()

    def tracked(self, page_id, raster, cancel):
        with lock:
            live["now"] += 1
            live["max"] = max(live["max"], live["now"])
        time.sleep(1.0)
        with lock:
            live["now"] -= 1
        return _fake_output(page_id)

    monkeypatch.setattr(TesseractAdapter, "recognize_page_interruptible", tracked)
    _processor(8).extract_text(pdf)
    assert live["max"] == 2  # GLOBAL_TESSERACT_CAPACITY default

    live["max"] = 0
    monkeypatch.setattr(orchestration, "GLOBAL_TESSERACT_CAPACITY", 1)
    monkeypatch.setattr(TesseractAdapter, "recognize_page", lambda self, page_id, raster: _fake_output(page_id))
    _processor(8).extract_text(pdf)  # cap 1 -> serial path; the parallel entry point is never used
    assert live["max"] == 0


def test_configuration_validation(monkeypatch):
    assert EngineConfiguration().max_parallel_pages == 1
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            EngineConfiguration(max_parallel_pages=bad)
    monkeypatch.setenv("PLATEN_DOCUMENT_MAX_PARALLEL_PAGES", "2")
    assert EngineConfiguration.from_env().max_parallel_pages == 2
    monkeypatch.setenv("PLATEN_DOCUMENT_MAX_PARALLEL_PAGES", "x")
    with pytest.raises(ValueError):
        EngineConfiguration.from_env()
