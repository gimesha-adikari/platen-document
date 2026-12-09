"""Page-scoped OCR V2 orchestration."""

from __future__ import annotations

import threading
import time
import uuid
import os
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping, Sequence

import pymupdf as fitz

from ._compat import GLOBAL_TESSERACT_CAPACITY
from .adapters import EngineAdapter, PPOCRv6MediumAdapter, TesseractAdapter, TesserocrAdapter
from .contracts import (
    DocumentResult,
    LanguageMetadata,
    PageContentClassification,
    PageProcessingSource,
    PageResult,
    PageStatus,
    Provenance,
    SourceMetadata,
    UnnormalizedPageOutput,
)
from .errors import check_pdf_password, ConfigurationError, EngineUnavailableError, RasterAdmissionError, LanguageDetectionUncertainError, OCRCancellationError, OCRTimeoutError
from .geometry import RasterPreparer, page_geometry_from_pdf, effective_raster_limit, raster_policy
from .language_policy import FusedLanguageDetector, LanguageDecisionStatus, OCRLanguageMode, OCRLanguagePolicy
from .native import NativeDecision, NativeExtractor, NativeValidator
from .normalization import normalize_page_output
from .routing import (
    OCR_ENGINE_AUTO,
    OCR_ENGINE_BUNDLED,
    OCR_ENGINE_SYSTEM,
    OCRRouter,
    RoutePolicy,
    normalize_ocr_engine,
    ocr_engine_hint,
)
from .telemetry import emit
from .validation import OCRProfile, validate_document


CancellationCheck = Callable[[], None]
PageProgressCallback = Callable[[int, int, PageResult], None]


def _check(cancel: CancellationCheck | None) -> None:
    if cancel is not None:
        cancel()


class OCRV2Worker:
    """Coordinates native extraction, routing, adapters, normalization and validation."""

    def __init__(
        self,
        *,
        adapters: Mapping[str, EngineAdapter] | None = None,
        raster_preparer: RasterPreparer | None = None,
        native_extractor: NativeExtractor | None = None,
        native_validator: NativeValidator | None = None,
        route_policy: RoutePolicy | None = None,
        max_raster_pixels: int | None = None,
        table_aware_ocr: bool = False,
        max_parallel_pages: int = 1,
        ocr_engine: str = OCR_ENGINE_AUTO,
    ) -> None:
        if isinstance(max_parallel_pages, bool) or not isinstance(max_parallel_pages, int) or max_parallel_pages < 1:
            raise ConfigurationError("max_parallel_pages must be a positive integer")
        # Opt-in: Tesseract recognition of independent pages may overlap, never
        # beyond the global Tesseract concurrency limit. 1 keeps the serial path.
        self.max_parallel_pages = max_parallel_pages
        # ``ocr_engine`` only shapes the default adapter set (and error hints);
        # explicitly supplied adapters are used as given.
        self.ocr_engine = normalize_ocr_engine(ocr_engine)
        self.adapters = dict(adapters or default_ocr_adapters(self.ocr_engine, table_aware_ocr=table_aware_ocr))
        self.raster_preparer = raster_preparer or RasterPreparer(200)
        self.native_extractor = native_extractor or NativeExtractor()
        self.native_validator = native_validator or NativeValidator()
        self.router = OCRRouter(self.adapters, route_policy, ocr_engine=self.ocr_engine)
        self.max_raster_pixels = effective_raster_limit(max_raster_pixels)
        self.table_aware_ocr = table_aware_ocr

    def _undetermined_page(
        self,
        page: object,
        item: "_UndeterminedPage",
        policy: OCRLanguagePolicy,
        languages: tuple[str, ...],
        cancellation_check: CancellationCheck | None,
    ) -> tuple[PageResult, Provenance | None]:
        """OCR an AUTO page that had no usable language evidence.

        The page is recognized with ``languages`` (taken from the other
        pages). Its metadata still says the language was not detected: the
        detector's status, scripts, confidence and reason are kept, and no
        detected languages are claimed. A page with no recognized text is
        settled exactly like the same page with an explicit language.
        """
        detection = item.detection
        emit("LANGUAGE_FALLBACK", page_index=item.page_index, languages=list(languages), reason=detection.reason)
        with raster_policy(self.max_raster_pixels, cancellation_check):
            raster = self.raster_preparer.prepare(page)
        _check(cancellation_check)
        if self.max_raster_pixels is not None and raster.image.width * raster.image.height > self.max_raster_pixels:
            raise RasterAdmissionError(
                f"page raster pixel count {raster.image.width * raster.image.height} "
                f"exceeds configured structured OCR limit {self.max_raster_pixels}"
            )
        base = self.adapters.get("tesseract_v2")
        if not isinstance(base, TesseractAdapter):
            raise EngineUnavailableError("the undetermined-language fallback needs the system Tesseract adapter")
        expression = "+".join(languages)
        adapter = base if base.languages == expression else TesseractAdapter(
            expression,
            timeout=base.timeout,
            tessdata_dir=str(base.tessdata_dir) if base.tessdata_dir else None,
            tesseract_binary=base.tesseract_binary,
            table_aware_ocr=base.table_aware_ocr,
        )
        if not adapter.readiness():
            adapter.initialize()
        if not adapter.readiness():
            raise RuntimeError("adapter tesseract_v2 did not reach readiness")
        output = adapter.recognize_page(item.page_id, raster)
        normalized = normalize_page_output(
            output,
            page_index=item.page_index,
            geometry=raster.geometry,
            classification=item.decision.classification,
            processing_source=PageProcessingSource.OCR_RECOGNITION,
            language=LanguageMetadata(
                policy.languages,
                (),
                detection.status.value,
                detection.scripts,
                "DETECTED" if detection.scripts else "NOT_DETECTED",
                policy.mode.value,
                detection.confidence,
                detection.reason,
            ),
        )
        return normalized, output.provenance or None

    def _native_output(self, candidate: object) -> UnnormalizedPageOutput:
        native = candidate  # keep the small conversion explicit at this boundary
        return UnnormalizedPageOutput(
            page_id=native.page_id,
            text=native.text,
            items=tuple(native.items),
            coordinate_space="pdf_points_visible_cropbox_top_left",
            provenance=Provenance("pymupdf_native_extractor", source="pymupdf-native"),
            raw_output={"text": native.text, "items": list(native.items)},
        )

    @staticmethod
    def _probe_batch(
        executor: ThreadPoolExecutor,
        batch: list,
        probe_one: Callable,
        cancellation_check: CancellationCheck | None,
        cancel_event: threading.Event,
        limit: int,
    ) -> list:
        """Run independent AUTO probes concurrently; results come back in ``batch`` order.

        The global Tesseract semaphore still bounds real processes. A failure
        in probe k cancels only later probes (serial order would never have
        run them) and the earliest failing probe in order is the one raised.
        """
        events = [threading.Event() for _ in batch]

        def run(index: int):
            def cancel() -> None:
                if events[index].is_set() or cancel_event.is_set():
                    raise OCRCancellationError("OCR cancelled")
            cancel()
            return probe_one(batch[index], cancel)

        futures = [executor.submit(run, index) for index in range(len(batch))]
        results: list = []
        try:
            for index, future in enumerate(futures):
                while not future.done():
                    wait([future], timeout=0.05)
                    _check(cancellation_check)
                results.append(future.result())
            return results
        except BaseException:
            for event in events:
                event.set()
            for future in futures:
                future.cancel()
            wait(futures)
            raise

    def _failed_page(self, page: object, page_index: int, page_id: str, decision: object, exc: Exception) -> PageResult:
        return PageResult(page_index=page_index, page_id=page_id, geometry=page_geometry_from_pdf(page), content_classification=decision.classification if decision is not None else PageContentClassification.UNKNOWN, processing_source=PageProcessingSource.NONE, status=PageStatus.FAILED, text="", failure_code=type(exc).__name__, failure_message=str(exc))

    def _ocr_page(
        self,
        adapter: "TesseractAdapter | TesserocrAdapter",
        page_id: str,
        raster: object,
        page_index: int,
        decision: object,
        policy: OCRLanguagePolicy,
        profile: OCRProfile,
        started: float,
        page_timeout_seconds: float | None,
        cancel: CancellationCheck,
    ) -> tuple:
        """Worker-thread body: Tesseract recognition + normalization of one page.

        Touches no PyMuPDF object. Returns ``(page_result, provenance, error)``
        with the same ordering of provenance/timeout/validation as the serial path.
        """
        cancel()
        output = adapter.recognize_page_interruptible(page_id, raster, cancel)
        normalized = normalize_page_output(
            output,
            page_index=page_index,
            geometry=raster.geometry,
            classification=decision.classification,
            processing_source=PageProcessingSource.OCR_RECOGNITION,
            language=LanguageMetadata(
                policy.languages,
                policy.languages,
                LanguageDecisionStatus.REQUESTED.value,
                (),
                "NOT_DETECTED",
                policy.mode.value,
                None,
                None,
            ),
        )
        prov = output.provenance if output.provenance else None
        try:
            if page_timeout_seconds is not None and time.monotonic() - started > page_timeout_seconds:
                raise OCRTimeoutError(f"page {page_index} exceeded {page_timeout_seconds}s")
            return replace(normalized, validation=validate_document_placeholder(normalized, profile)), prov, None
        except Exception as exc:
            return None, prov, exc

    def process_document(
        self,
        pdf_path: str | Path,
        *,
        password: str | None = None,
        language: str = "eng",
        language_mode: str | None = None,
        languages: Sequence[str] | None = None,
        language_usage: Mapping[str, float] | None = None,
        profile: OCRProfile = OCRProfile.OCR_TEXT_V2,
        cancellation_check: CancellationCheck | None = None,
        page_timeout_seconds: float | None = None,
        page_progress_callback: PageProgressCallback | None = None,
        page_indices: Sequence[int] | None = None,
    ) -> DocumentResult:
        """Process the complete document or an explicit page subset.

        A subset result retains the source document's original page indexes
        and page count.  It is intentionally not passed through the
        document-wide coverage validator; page-scoped consumers use it as a
        page context while the PDF writer still preserves the complete input
        document.
        """
        policy = OCRLanguagePolicy.from_request(language, mode=language_mode, languages=languages)
        tess_adapter = self.adapters.get("tesseract_v2")
        if isinstance(tess_adapter, TesseractAdapter) and policy.mode is OCRLanguageMode.EXPLICIT and tess_adapter.languages != policy.engine_expression:
            self.adapters["tesseract_v2"] = TesseractAdapter(
                policy.engine_expression,
                timeout=tess_adapter.timeout,
                tessdata_dir=str(tess_adapter.tessdata_dir) if tess_adapter.tessdata_dir else None,
                tesseract_binary=tess_adapter.tesseract_binary,
                table_aware_ocr=tess_adapter.table_aware_ocr,
            )
        bundled_adapter = self.adapters.get("tesserocr_v2")
        if isinstance(bundled_adapter, TesserocrAdapter) and policy.mode is OCRLanguageMode.EXPLICIT and bundled_adapter.languages != policy.engine_expression:
            self.adapters["tesserocr_v2"] = bundled_adapter.with_languages(policy.engine_expression)
            bundled_adapter.shutdown()
        source_path = Path(pdf_path)
        pages: list[PageResult] = []
        provenance: list[Provenance] = []
        requested_page_indices = None if page_indices is None else tuple(dict.fromkeys(page_indices))
        if requested_page_indices is not None and any(index < 0 for index in requested_page_indices):
            raise ValueError("page_indices must contain non-negative zero-based page indexes")
        with fitz.open(str(source_path)) as document:
            check_pdf_password(document, password)
            source = SourceMetadata(source_id=str(source_path.resolve()), page_count=len(document), filename=source_path.name)
            if requested_page_indices is None:
                selected_page_indices = tuple(range(len(document)))
            else:
                selected_page_indices = tuple(index for index in requested_page_indices if index < len(document))
            workers = min(self.max_parallel_pages, GLOBAL_TESSERACT_CAPACITY)
            executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="platen-ocr") if workers > 1 else None
            cancel_event = threading.Event()
            slots: deque[_PageSlot] = deque()
            # AUTO only: languages detected per page, and pages without usable
            # language evidence, which are settled after the others.
            detected_languages: list[str] = []
            undetermined: list[_UndeterminedPage] = []

            def worker_cancel() -> None:
                if cancel_event.is_set():
                    raise OCRCancellationError("OCR cancelled")

            def finish(slot: "_PageSlot") -> None:
                """Settle one page in page order. Main thread only."""
                try:
                    checked, prov, exc = slot.future.result() if slot.future is not None else slot.outcome
                    if prov:
                        provenance.append(prov)
                    if exc is not None:
                        raise exc
                    pages.append(checked)
                    page_result = checked
                    emit("PAGE_COMMIT_DONE", page_index=slot.page_index, elapsed_seconds=time.monotonic() - slot.started)
                except (RasterAdmissionError, ConfigurationError, OCRCancellationError):
                    raise
                except Exception as exc:
                    if exc.__class__.__name__ == "JobCancelledException":
                        raise
                    emit("PAGE_FAILED", page_index=slot.page_index, error=type(exc).__name__, message=str(exc))
                    page_result = self._failed_page(slot.page, slot.page_index, slot.page_id, slot.decision, exc)
                    pages.append(page_result)
                if page_progress_callback is not None:
                    page_progress_callback(len(pages), len(selected_page_indices), page_result)

            def drain(*, block: bool) -> None:
                while slots and (block or slots[0].future is None or slots[0].future.done()):
                    head = slots[0]
                    while head.future is not None and not head.future.done():
                        wait([head.future], timeout=0.05)
                        _check(cancellation_check)
                    finish(slots.popleft())

            def throttle() -> None:
                """Keep at most ``workers`` OCR rasters in flight before rendering another."""
                while True:
                    running = [item.future for item in slots if item.future is not None and not item.future.done()]
                    if len(running) < workers:
                        return
                    wait(running, timeout=0.05, return_when=FIRST_COMPLETED)
                    _check(cancellation_check)
                    drain(block=False)

            try:
                for page_index in selected_page_indices:
                    page = document[page_index]
                    _check(cancellation_check)
                    started = time.monotonic()
                    page_id = f"page-{page_index}"
                    emit("PAGE_START", page_index=page_index, page_id=page_id)
                    candidate = None
                    decision = None
                    future: Future | None = None
                    prov: Provenance | None = None
                    outcome: tuple | None = None
                    try:
                        candidate = self.native_extractor.extract(page, page_index)
                        decision = self.native_validator.validate(candidate)
                        if self.router.policy.allow_native and (
                            decision.decision == NativeDecision.TRUST_NATIVE
                            or decision.classification.value in {"BLANK", "NEAR_BLANK"}
                            and not candidate.text.strip()
                        ):
                            output = self._native_output(candidate)
                            geometry = page_geometry_from_pdf(page)
                            normalized = normalize_page_output(output, page_index=page_index, geometry=geometry, classification=decision.classification, processing_source=PageProcessingSource.NATIVE_EXTRACTION, language=LanguageMetadata(policy.languages, (), "REQUESTED", (), "NOT_DETECTED", policy.mode.value))
                        else:
                            route = self.router.plan(decision, profile)
                            parallel_page = (
                                executor is not None
                                and policy.mode is not OCRLanguageMode.AUTO
                                and route.engine_id in {"tesserocr_v2", "tesseract_v2"}
                                and isinstance(self.adapters.get(route.engine_id), (TesseractAdapter, TesserocrAdapter))
                            )
                            if executor is not None:
                                if parallel_page:
                                    throttle()
                                else:
                                    drain(block=True)
                            with raster_policy(self.max_raster_pixels, cancellation_check):
                                raster = self.raster_preparer.prepare(page)
                            _check(cancellation_check)
                            if self.max_raster_pixels is not None and raster.image.width * raster.image.height > self.max_raster_pixels:
                                raise RasterAdmissionError(
                                    f"page raster pixel count {raster.image.width * raster.image.height} "
                                    f"exceeds configured structured OCR limit {self.max_raster_pixels}"
                                )
                            emit("RASTER_READY", page_index=page_index, width=raster.image.width, height=raster.image.height)
                            page_policy = policy
                            detection = None
                            if policy.mode is OCRLanguageMode.AUTO:
                                if self.ocr_engine == OCR_ENGINE_BUNDLED:
                                    # AUTO language detection probes with the system
                                    # Tesseract binary; 'bundled' must not run it.
                                    raise EngineUnavailableError(
                                        "automatic language detection needs the system Tesseract binary, "
                                        "which ocr_engine='bundled' does not use; pass explicit languages. "
                                        + ocr_engine_hint(OCR_ENGINE_BUNDLED)
                                    )
                                from .language_catalog import get_installed_tesseract_languages

                                installed = tuple(code for code in get_installed_tesseract_languages() if code in {"eng", "sin", "tam"})
                                candidates = policy.languages or installed or ("eng",)
                                sample = _language_detection_sample(raster.image)
                                detector = FusedLanguageDetector(
                                    initial_probes=int(os.environ.get("OCR_AUTO_INITIAL_PROBES", "3")),
                                    normal_max_probes=int(os.environ.get("OCR_MAX_AUTO_PROBES", "5")),
                                    expanded_max_probes=int(os.environ.get("OCR_AUTO_EXPANDED_MAX_PROBES", "7")),
                                    min_confidence=float(os.environ.get("OCR_AUTO_MIN_CONFIDENCE", "45")),
                                    usage=language_usage,
                                )

                                def probe_one(candidate: tuple[str, ...], cancel: CancellationCheck | None = None):
                                    probe_adapter = TesseractAdapter(
                                        "+".join(candidate),
                                        timeout=tess_adapter.timeout if isinstance(tess_adapter, TesseractAdapter) else 300.0,
                                        tessdata_dir=str(tess_adapter.tessdata_dir) if isinstance(tess_adapter, TesseractAdapter) and tess_adapter.tessdata_dir else None,
                                        tesseract_binary=tess_adapter.tesseract_binary if isinstance(tess_adapter, TesseractAdapter) else None,
                                    )
                                    if cancel is None:
                                        return probe_adapter.probe(sample, candidate)
                                    return probe_adapter.probe(sample, candidate, cancel)

                                def probe(candidate: tuple[str, ...]):
                                    return probe_one(candidate)

                                probe_many = None
                                if executor is not None:
                                    def probe_many(batch: list[tuple[str, ...]]) -> list:
                                        return self._probe_batch(executor, batch, probe_one, cancellation_check, cancel_event, min(workers, len(batch)))

                                detection = detector.detect(candidates, probe, probe_many)
                                if detection.policy is None:
                                    if detection.status is not LanguageDecisionStatus.UNDETERMINED:
                                        # Conflicting script evidence stays a page failure.
                                        raise LanguageDetectionUncertainError(detection.reason)
                                    # No usable language evidence (a blank page, or text
                                    # without a detectable script). Settle it after every
                                    # other page, with the languages they detected.
                                    emit("LANGUAGE_DETECTION_DEFERRED", page_index=page_index, reason=detection.reason)
                                    undetermined.append(_UndeterminedPage(page_index, page_id, decision, detection, time.monotonic() - started))
                                    continue
                                detected_languages.extend(detection.policy.languages)
                                page_policy = detection.policy
                            if isinstance(self.adapters.get("tesseract_v2"), TesseractAdapter) and page_policy.mode is OCRLanguageMode.EXPLICIT:
                                base_adapter = self.adapters["tesseract_v2"]
                                if isinstance(base_adapter, TesseractAdapter) and base_adapter.languages != page_policy.engine_expression:
                                    self.adapters["tesseract_v2"] = TesseractAdapter(
                                        page_policy.engine_expression,
                                        timeout=base_adapter.timeout,
                                        tessdata_dir=str(base_adapter.tessdata_dir) if base_adapter.tessdata_dir else None,
                                        tesseract_binary=base_adapter.tesseract_binary,
                                        table_aware_ocr=base_adapter.table_aware_ocr,
                                    )
                            if policy.mode is OCRLanguageMode.AUTO and route.engine_id != "tesseract_v2":
                                # AUTO detection is a bounded Tesseract probe today;
                                # do not silently pass an unresolved policy to a
                                # different engine that cannot report its choice.
                                route = replace(route, engine_id="tesseract_v2")
                            adapter = self.adapters[route.engine_id or ""]
                            if not adapter.readiness():
                                adapter.initialize()
                            if not adapter.readiness():
                                raise RuntimeError(f"adapter {route.engine_id} did not reach readiness")
                            if parallel_page and isinstance(adapter, (TesseractAdapter, TesserocrAdapter)):
                                future = executor.submit(
                                    self._ocr_page, adapter, page_id, raster, page_index, decision, policy,
                                    profile, started, page_timeout_seconds, worker_cancel,
                                )
                            elif detection and detection.primary_languages and isinstance(adapter, TesseractAdapter):
                                output = adapter.recognize_page_with_minority(
                                    page_id, raster, detection.primary_languages,
                                    cancellation_check=cancellation_check,
                                    deadline=started + page_timeout_seconds if page_timeout_seconds is not None else None,
                                )
                            else:
                                output = adapter.recognize_page(page_id, raster)
                            if future is None:
                                geometry = raster.geometry
                                normalized = normalize_page_output(
                                    output,
                                    page_index=page_index,
                                    geometry=geometry,
                                    classification=decision.classification,
                                    processing_source=PageProcessingSource.OCR_RECOGNITION,
                                    language=LanguageMetadata(
                                        policy.languages,
                                        page_policy.languages,
                                        detection.status.value if detection else LanguageDecisionStatus.REQUESTED.value,
                                        detection.scripts if detection else (),
                                        "DETECTED" if detection else "NOT_DETECTED",
                                        policy.mode.value,
                                        detection.confidence if detection else None,
                                        detection.reason if detection else None,
                                    ),
                                )
                                if output.provenance:
                                    prov = output.provenance
                        if future is None:
                            try:
                                if page_timeout_seconds is not None and time.monotonic() - started > page_timeout_seconds:
                                    raise OCRTimeoutError(f"page {page_index} exceeded {page_timeout_seconds}s")
                                outcome = (replace(normalized, validation=validate_document_placeholder(normalized, profile)), prov, None)
                            except Exception as exc:
                                outcome = (None, prov, exc)
                    except (RasterAdmissionError, ConfigurationError):
                        # Document-fatal: an earlier page's fatal error (page order) wins.
                        drain(block=True)
                        raise
                    except OCRCancellationError:
                        raise
                    except Exception as exc:
                        # Preserve the worker's existing cooperative cancellation
                        # exception instead of turning a client disconnect into
                        # an ordinary failed page.
                        if exc.__class__.__name__ == "JobCancelledException":
                            raise
                        outcome = (None, None, exc)
                    slots.append(_PageSlot(page, page_index, page_id, decision, started, future, outcome))
                    drain(block=False)
                drain(block=True)
                if undetermined:
                    fallback = undetermined_fallback_languages(detected_languages)
                    for item in undetermined:
                        _check(cancellation_check)
                        page = document[item.page_index]
                        resumed = time.monotonic() - item.elapsed_seconds
                        prov = None
                        try:
                            normalized, prov = self._undetermined_page(
                                page, item, policy, fallback, cancellation_check,
                            )
                            if page_timeout_seconds is not None and time.monotonic() - resumed > page_timeout_seconds:
                                raise OCRTimeoutError(f"page {item.page_index} exceeded {page_timeout_seconds}s")
                            outcome = (replace(normalized, validation=validate_document_placeholder(normalized, profile)), prov, None)
                        except (RasterAdmissionError, ConfigurationError, OCRCancellationError):
                            raise
                        except Exception as exc:
                            if exc.__class__.__name__ == "JobCancelledException":
                                raise
                            outcome = (None, prov, exc)
                        slots.append(_PageSlot(page, item.page_index, item.page_id, item.decision, resumed, None, outcome))
                        drain(block=True)
                    # Deferred pages settle last; the result keeps page order.
                    position = {index: order for order, index in enumerate(selected_page_indices)}
                    pages.sort(key=lambda page_result: position[page_result.page_index])
            finally:
                cancel_event.set()
                if executor is not None:
                    executor.shutdown(wait=True, cancel_futures=True)
        capabilities = frozenset(capability for page in pages for capability in page.capabilities)
        result = DocumentResult(schema_version="ocr_v2.1", result_id=str(uuid.uuid4()), source=source, pages=tuple(pages), capabilities=capabilities, provenance=tuple({item.producer_id: item for item in provenance}.values()))
        return validate_document(result, profile) if requested_page_indices is None else result


def default_ocr_adapters(ocr_engine: str = OCR_ENGINE_AUTO, *, table_aware_ocr: bool = False) -> dict[str, EngineAdapter]:
    """The worker's default adapter set for one ``ocr_engine`` mode.

    ``system`` never constructs :class:`TesserocrAdapter` (the 0.1.11 set);
    ``bundled`` omits the system :class:`TesseractAdapter`; ``auto`` is the
    0.2.0 set with both.
    """
    mode = normalize_ocr_engine(ocr_engine)
    adapters: dict[str, EngineAdapter] = {}
    if mode != OCR_ENGINE_SYSTEM:
        adapters["tesserocr_v2"] = TesserocrAdapter("eng", table_aware_ocr=table_aware_ocr)
    if mode != OCR_ENGINE_BUNDLED:
        adapters["tesseract_v2"] = TesseractAdapter("eng", table_aware_ocr=table_aware_ocr)
    adapters["ppocrv6_medium_v2"] = PPOCRv6MediumAdapter()
    return adapters


#: Most languages an undetermined AUTO page is OCR'd with: the largest set the
#: AUTO detector itself can choose (``eng+sin+tam``).
UNDETERMINED_FALLBACK_MAX_LANGUAGES = 3
#: Used when no other page of the document had a detected language.
UNDETERMINED_FALLBACK_DEFAULT = ("eng",)


def undetermined_fallback_languages(detected: Sequence[str]) -> tuple[str, ...]:
    """Languages for an AUTO page whose language could not be detected.

    ``detected`` holds one entry per language per page that AUTO detected in
    the same document. The most frequent languages come first (ties in code
    order), at most :data:`UNDETERMINED_FALLBACK_MAX_LANGUAGES`; with no
    detections, :data:`UNDETERMINED_FALLBACK_DEFAULT`.
    """
    counts: dict[str, int] = {}
    for code in detected:
        counts[code] = counts.get(code, 0) + 1
    ranked = sorted(counts, key=lambda code: (-counts[code], code))
    return tuple(ranked[:UNDETERMINED_FALLBACK_MAX_LANGUAGES]) or UNDETERMINED_FALLBACK_DEFAULT


@dataclass(frozen=True)
class _UndeterminedPage:
    page_index: int
    page_id: str
    decision: object
    detection: object
    elapsed_seconds: float


@dataclass
class _PageSlot:
    page: object
    page_index: int
    page_id: str
    decision: object
    started: float
    future: "Future | None"
    outcome: "tuple | None"


def validate_document_placeholder(page: PageResult, profile: OCRProfile):
    """Page validation without forcing a page failure into a document exception."""
    from .validation import _page_issues

    issues = tuple(_page_issues(page, profile))
    from .contracts import Validation

    return Validation(not issues, issues)


def _language_detection_sample(image: object):
    """Build a bounded representative sample from upper, middle, and lower regions."""
    from PIL import Image

    if not isinstance(image, Image.Image):
        return image
    width, height = image.size
    band = max(1, height // 4)
    bands = [image.crop((0, start, width, min(height, start + band))) for start in (0, max(0, (height - band) // 2), max(0, height - band))]
    sample = Image.new("RGB", (width, sum(band_image.height for band_image in bands)), "white")
    offset = 0
    for band_image in bands:
        sample.paste(band_image.convert("RGB"), (0, offset))
        offset += band_image.height
    return sample
