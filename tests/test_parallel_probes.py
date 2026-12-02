import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from platen_document import DocumentProcessor
from platen_document.api.engine import EngineConfiguration
from platen_document.engine import orchestration
from platen_document.engine._compat import acquire_tesseract_capacity
from platen_document.engine.adapters import TesseractAdapter
from platen_document.engine.errors import EngineUnavailableError, OCRCancellationError
from platen_document.engine.language_policy import FusedLanguageDetector, LanguageProbe

batch_runner = orchestration.OCRV2Worker._probe_batch
INPUTS = Path(__file__).resolve().parents[1] / "output" / "extraction-parity-01" / "inputs"
LATIN = "hello world again today"
SINHALA = "අවසාන ප්‍රතිඵල ලැබුණි"


def _fake_probe_factory(delays: dict, texts: dict):
    def probe_one(candidate, cancel=None):
        time.sleep(delays.get(candidate, 0))
        if cancel:
            cancel()
        text = texts.get(candidate, LATIN)
        return LanguageProbe(candidate, text, 80.0, confident_script_words={"LATIN": 4})
    return probe_one


def _detect(candidates, probe_one, parallel: bool):
    detector = FusedLanguageDetector()
    if not parallel:
        return detector.detect(candidates, lambda c: probe_one(c))
    with ThreadPoolExecutor(3) as pool:
        many = lambda batch: batch_runner(pool, batch, probe_one, None, threading.Event(), 3)
        return detector.detect(candidates, lambda c: probe_one(c), many)


def test_decision_is_identical_when_probes_finish_in_reverse_order_with_equal_scores():
    # eng, sin and tam probes score identically; the slowest-started finishes first
    delays = {("eng",): 0.3, ("sin",): 0.15, ("tam",): 0.0}
    probe_one = _fake_probe_factory(delays, {})
    serial = _detect(("eng", "sin", "tam"), probe_one, False)
    parallel = _detect(("eng", "sin", "tam"), probe_one, True)
    assert parallel == serial


def test_decision_is_identical_for_a_real_looking_bilingual_page():
    texts = {("eng",): LATIN, ("sin",): SINHALA}
    probe_one = _fake_probe_factory({("eng",): 0.2}, texts)
    assert _detect(("eng", "sin"), probe_one, True) == _detect(("eng", "sin"), probe_one, False)


def test_earliest_failing_probe_in_order_is_raised_and_later_probes_are_cancelled():
    cancelled = []

    def probe_one(candidate, cancel):
        if candidate == ("eng",):
            time.sleep(0.2)
            raise EngineUnavailableError("first")
        if candidate == ("sin",):
            raise EngineUnavailableError("second")  # fails sooner, but is later in order
        try:
            for _ in range(100):
                cancel()
                time.sleep(0.02)
        except OCRCancellationError:
            cancelled.append(candidate)
            raise

    with ThreadPoolExecutor(3) as pool:
        with pytest.raises(EngineUnavailableError, match="first"):
            batch_runner(pool, [("eng",), ("sin",), ("tam",)], probe_one, None, threading.Event(), 3)
    assert cancelled == [("tam",)]


def test_cancellation_mid_probe_interrupts_all_probes_promptly():
    live = []

    def probe_one(candidate, cancel):
        live.append(candidate)
        for _ in range(500):
            cancel()
            time.sleep(0.02)

    polls = {"n": 0}

    def user_cancel():
        polls["n"] += 1
        if polls["n"] > 3:
            raise OCRCancellationError("stop")

    started = time.monotonic()
    with ThreadPoolExecutor(2) as pool:
        with pytest.raises(OCRCancellationError, match="stop"):
            batch_runner(pool, [("eng",), ("sin",)], probe_one, user_cancel, threading.Event(), 2)
    assert time.monotonic() - started < 3


@pytest.mark.skipif(not (INPUTS / "approved-english.pdf").is_file() or shutil.which("tesseract") is None, reason="fixtures unavailable")
def test_probe_workers_and_page_workers_never_exceed_the_global_cap(monkeypatch, tmp_path):
    import pymupdf
    pdf = tmp_path / "d.pdf"
    with pymupdf.open() as out:
        for _ in range(3):
            with pymupdf.open(str(INPUTS / "approved-english.pdf")) as src:
                out.insert_pdf(src)
        out.save(str(pdf))
    live = {"now": 0, "max": 0}
    lock = threading.Lock()

    def tracked(self, image, languages, cancellation_check=None):
        with acquire_tesseract_capacity(cancellation_check):  # the real global semaphore
            with lock:
                live["now"] += 1
                live["max"] = max(live["max"], live["now"])
            time.sleep(0.3)
            with lock:
                live["now"] -= 1
        return LanguageProbe(languages, LATIN, 80.0)

    monkeypatch.setattr(TesseractAdapter, "probe", tracked)
    from platen_document.engine.contracts import UnnormalizedPageOutput
    monkeypatch.setattr(TesseractAdapter, "recognize_page", lambda self, page_id, raster: UnnormalizedPageOutput(
        page_id=page_id, text="", coordinate_space="pixel_top_left", raw_output={}, items=(), provenance=None))
    processor = DocumentProcessor(EngineConfiguration(max_parallel_pages=8))
    processor.extract_text(pdf, language="auto", language_mode="AUTO", languages=("eng", "sin", "tam"))
    assert live["max"] == 2


@pytest.mark.skipif(not (INPUTS / "approved-bilingual.pdf").is_file() or shutil.which("tesseract") is None, reason="fixtures unavailable")
def test_auto_bilingual_real_ocr_serial_equals_parallel():
    pdf = INPUTS / "approved-bilingual.pdf"
    kwargs = dict(language="auto", language_mode="AUTO", languages=("eng", "sin"))
    serial = DocumentProcessor(EngineConfiguration(max_parallel_pages=1)).extract_text(pdf, **kwargs)
    parallel = DocumentProcessor(EngineConfiguration(max_parallel_pages=2)).extract_text(pdf, **kwargs)
    assert parallel.pages[0].language.detected_languages == serial.pages[0].language.detected_languages == ("eng", "sin")
    assert replace(parallel, result_id="x") == replace(serial, result_id="x")
    assert not [t for t in threading.enumerate() if t.name.startswith("platen-ocr")]
