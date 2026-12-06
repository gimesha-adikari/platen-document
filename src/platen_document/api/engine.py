"""Thin public API over the extracted document-processing engine."""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Mapping, Sequence

from ..diagnostics.doctor import build_doctor_report
from ..engine.adapters import PPOCRv6MediumAdapter, TesseractAdapter, TesserocrAdapter
from ..engine.geometry import (
    RasterDpiMetadataPolicy,
    RasterPreparer,
    effective_raster_limit,
    raster_env_int,
    validate_raster_dpi,
)
from ..engine.markup import (
    MarkupAction,
    MarkupExecutionResult,
    MarkupMode,
    MarkupRegion,
    RegionMarkupExecutionResult,
    apply_ocr_markup,
    apply_region_markup,
)
from ..engine.orchestration import OCRV2Worker
from ..engine.renderers import SearchablePdfRenderer, TextRenderer
from ..engine.routing import (
    OCR_ENGINE_AUTO,
    OCR_ENGINE_BUNDLED,
    OCR_ENGINE_ENV_VAR,
    OCR_ENGINE_SYSTEM,
    RoutePolicy,
    normalize_ocr_engine,
)
from ..engine.structured import (
    StructuredDocumentProcessor,
    StructuredDocumentResult,
    render_structured_markdown,
    structured_max_raster_pixels,
)
from ..engine.validation import OCRProfile
from ..engine.contracts import DocumentResult
from ..engine.errors import PDFPasswordError
from ..errors import PasswordRequired, WrongPassword


@contextmanager
def _typed_password_errors() -> Iterator[None]:
    """Turn the engine's ``PDFPasswordError`` into the public typed errors.

    The internal error stays available as ``__cause__``. Both public classes are
    also ``ValueError`` and keep the "PDF password authentication failed"
    wording, so callers written against the old bare ``ValueError`` still work.
    """
    try:
        yield
    except PDFPasswordError as exc:
        if exc.reason == PDFPasswordError.REQUIRED:
            raise PasswordRequired(
                "PDF password authentication failed: the PDF is encrypted and no password was given",
                hint="Pass password='...' to this method.",
            ) from exc
        raise WrongPassword("PDF password authentication failed: the password was rejected") from exc


@dataclass(frozen=True)
class EngineConfiguration:
    """Optional local engine settings.

    OCR defaults retain the extracted engine behavior; raster security limits
    are mandatory even when application limits are omitted. The SDK does not
    install system packages or fetch OCR models.
    """

    tesseract_binary: str | None = None
    tessdata_dir: str | None = None
    tesseract_timeout: float = 300.0
    raster_dpi: int = 200
    raster_dpi_metadata_policy: RasterDpiMetadataPolicy = RasterDpiMetadataPolicy.EMBED_DPI
    max_raster_pixels: int | None = None
    structured_max_raster_pixels: int | None = None
    enable_scanned_table_recognition: bool = False
    # Opt-in: OCR up to this many independent pages concurrently (Tesseract
    # subprocess work only; PyMuPDF access stays on one thread, results stay in
    # page order). The effective count never exceeds the global Tesseract
    # concurrency limit (GLOBAL_TESSERACT_CAPACITY in engine/_compat.py,
    # default 2). 1 (default) is the serial path.
    max_parallel_pages: int = 1
    # Which Tesseract engine serves routes that name Tesseract:
    #   "auto"    (default) the 0.2.0 behaviour: bundled tesserocr first, system
    #             Tesseract second; PP-OCR still comes first for AUTO/QUALITY/
    #             GEOMETRY routing when it is installed.
    #   "bundled" tesserocr only; EngineUnavailable (with a hint) if it cannot load.
    #   "system"  the system Tesseract binary only, through the hardened
    #             subprocess runner; tesserocr is never constructed or imported.
    # Precedence: an explicitly constructed EngineConfiguration always wins; the
    # PLATEN_DOCUMENT_OCR_ENGINE environment variable is read only by
    # from_env(), i.e. when no configuration is passed (DocumentProcessor(),
    # pd.open(path)) and by the CLI -- exactly like the other PLATEN_DOCUMENT_*
    # settings.
    ocr_engine: str = OCR_ENGINE_AUTO

    def __post_init__(self) -> None:
        object.__setattr__(self, "ocr_engine", normalize_ocr_engine(self.ocr_engine))
        if isinstance(self.max_parallel_pages, bool) or not isinstance(self.max_parallel_pages, int) or self.max_parallel_pages < 1:
            raise ValueError("max_parallel_pages must be a positive integer")
        validate_raster_dpi(self.raster_dpi)
        effective_raster_limit(self.max_raster_pixels, self.structured_max_raster_pixels)
        object.__setattr__(
            self,
            "raster_dpi_metadata_policy",
            RasterDpiMetadataPolicy.coerce(self.raster_dpi_metadata_policy),
        )

    @classmethod
    def from_env(cls) -> "EngineConfiguration":
        """Read only neutral engine settings from the process environment."""
        timeout = _positive_float(os.getenv("PLATEN_DOCUMENT_TESSERACT_TIMEOUT"), 300.0)
        dpi = raster_env_int("PLATEN_DOCUMENT_RASTER_DPI", 200)
        max_pixels = raster_env_int("PLATEN_DOCUMENT_MAX_RASTER_PIXELS")
        structured_pixels = raster_env_int("PLATEN_DOCUMENT_STRUCTURED_MAX_RASTER_PIXELS")
        parallel_raw = os.getenv("PLATEN_DOCUMENT_MAX_PARALLEL_PAGES")
        try:
            parallel = int(parallel_raw) if parallel_raw is not None else 1
        except ValueError as exc:
            raise ValueError("PLATEN_DOCUMENT_MAX_PARALLEL_PAGES must be a positive integer") from exc
        engine_raw = os.getenv(OCR_ENGINE_ENV_VAR)
        ocr_engine = (
            normalize_ocr_engine(engine_raw, source=OCR_ENGINE_ENV_VAR)
            if engine_raw is not None and engine_raw.strip()
            else OCR_ENGINE_AUTO
        )
        return cls(
            tesseract_binary=os.getenv("TESSERACT_BINARY") or None,
            tessdata_dir=os.getenv("TESSDATA_PREFIX") or None,
            tesseract_timeout=timeout,
            raster_dpi=dpi,
            max_raster_pixels=max_pixels,
            structured_max_raster_pixels=structured_pixels,
            max_parallel_pages=parallel,
            ocr_engine=ocr_engine,
        )


def _positive_float(raw: str | None, default: float) -> float:
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def _route_policy(value: str | object | None) -> RoutePolicy:
    """Translate the PDFNest-facing routing name to the copied engine policy."""
    raw = getattr(value, "value", value)
    normalized = str(raw or "AUTO").strip().upper()
    if normalized in {"FAST", "LANGUAGE_FALLBACK"}:
        return RoutePolicy(preferred_engine="tesseract_v2", fallback_engine="tesseract_v2")
    if normalized == "FORCE_OCR":
        return RoutePolicy(
            preferred_engine="tesseract_v2",
            fallback_engine="tesseract_v2",
            allow_native=False,
        )
    if normalized in {"AUTO", "QUALITY", "GEOMETRY"}:
        return RoutePolicy(preferred_engine="ppocrv6_medium_v2", fallback_engine="tesseract_v2")
    raise ValueError(f"unsupported OCR routing policy: {normalized}")


class DocumentProcessor:
    """Process local PDF files without PDFNest application infrastructure."""

    def __init__(self, config: EngineConfiguration | None = None) -> None:
        self.config = config or EngineConfiguration.from_env()
        self._ocr_worker = self._make_worker(self.config.max_raster_pixels)
        structured_limit = self.config.structured_max_raster_pixels
        if structured_limit is None:
            structured_limit = structured_max_raster_pixels()
        self._structured_processor = StructuredDocumentProcessor(
            ocr_worker=self._make_worker(
                effective_raster_limit(self.config.max_raster_pixels, structured_limit),
                table_aware_ocr=self.config.enable_scanned_table_recognition,
            ),
            enable_scanned_table_recognition=self.config.enable_scanned_table_recognition,
        )
        self._text_renderer = TextRenderer()
        self._searchable_pdf_renderer = SearchablePdfRenderer(max_raster_pixels=self.config.max_raster_pixels)

    def _make_worker(
        self,
        max_raster_pixels: int | None,
        routing_policy: str = "AUTO",
        *,
        table_aware_ocr: bool = False,
    ) -> OCRV2Worker:
        mode = self.config.ocr_engine
        adapters: dict[str, object] = {}
        if mode != OCR_ENGINE_SYSTEM:
            adapters["tesserocr_v2"] = TesserocrAdapter(
                "eng",
                timeout=self.config.tesseract_timeout,
                tessdata_dir=self.config.tessdata_dir,
                table_aware_ocr=table_aware_ocr,
            )
        if mode != OCR_ENGINE_BUNDLED:
            adapters["tesseract_v2"] = TesseractAdapter(
                "eng",
                timeout=self.config.tesseract_timeout,
                tessdata_dir=self.config.tessdata_dir,
                tesseract_binary=self.config.tesseract_binary,
                table_aware_ocr=table_aware_ocr,
            )
        adapters["ppocrv6_medium_v2"] = PPOCRv6MediumAdapter()
        return OCRV2Worker(
            adapters=adapters,
            raster_preparer=RasterPreparer(
                self.config.raster_dpi,
                dpi_metadata_policy=self.config.raster_dpi_metadata_policy,
            ),
            route_policy=_route_policy(routing_policy),
            max_raster_pixels=max_raster_pixels,
            table_aware_ocr=table_aware_ocr,
            max_parallel_pages=self.config.max_parallel_pages,
            ocr_engine=mode,
        )

    def extract_text(
        self,
        pdf_path: str | Path,
        *,
        password: str | None = None,
        language: str = "eng",
        language_mode: str | None = None,
        languages: Sequence[str] | None = None,
        language_usage: Mapping[str, float] | None = None,
        profile: OCRProfile = OCRProfile.OCR_TEXT_V2,
        routing_policy: str = "AUTO",
        cancellation_check: Callable[[], None] | None = None,
        page_timeout_seconds: float | None = None,
        page_progress_callback: Callable[[int, int, object], None] | None = None,
        page_indices: Sequence[int] | None = None,
    ) -> DocumentResult:
        """Return the copied canonical OCR result for a local PDF.

        ``routing_policy`` and the lifecycle callbacks are thin pass-throughs
        for application consumers that need the same route and cooperative
        cancellation contract as the original worker.  They do not add
        PDFNest job or storage concerns to the SDK. When ``page_indices`` is
        supplied, only those zero-based pages are processed and the result
        retains the source document's full page count plus original indexes.

        ``password`` opens an encrypted PDF and is ignored for unencrypted
        files. A missing password raises :class:`PasswordRequired`, a rejected
        one :class:`WrongPassword` (both are also ``ValueError``).
        """
        selected_policy = _route_policy(routing_policy)
        worker = self._ocr_worker if selected_policy == RoutePolicy() else self._make_worker(self.config.max_raster_pixels, routing_policy)
        with _typed_password_errors():
            return worker.process_document(
                pdf_path,
                password=password,
                language=language,
                language_mode=language_mode,
                languages=languages,
                language_usage=language_usage,
                profile=profile,
                cancellation_check=cancellation_check,
                page_timeout_seconds=page_timeout_seconds,
                page_progress_callback=page_progress_callback,
                page_indices=page_indices,
            )

    def extract_document(
        self,
        pdf_path: str | Path,
        *,
        language: str = "eng",
        language_mode: str | None = None,
        languages: Sequence[str] | None = None,
        language_usage: Mapping[str, float] | None = None,
        routing_policy: str = "AUTO",
        cancellation_check: Callable[[], None] | None = None,
        page_progress_callback: Callable[[int, int, object], None] | None = None,
        password: str | None = None,
    ) -> StructuredDocumentResult:
        """Return the copied canonical structured-document result.

        The callbacks are thin lifecycle pass-throughs for application
        consumers.  They keep cancellation and per-page progress outside the
        SDK while preserving the structured processor's existing behavior.
        ``password`` behaves as in :meth:`extract_text`.
        """
        kwargs: dict[str, object] = {}
        if password is not None:
            kwargs["password"] = password
        with _typed_password_errors():
            return self._structured_processor.process_document(
                pdf_path,
                language=language,
                language_mode=language_mode,
                languages=languages,
                language_usage=language_usage,
                routing_policy=routing_policy,
                cancellation_check=cancellation_check,
                page_progress_callback=page_progress_callback,
                **kwargs,
            )

    def to_markdown(
        self,
        source_or_result: str | Path | StructuredDocumentResult,
        *,
        emit_page_breaks: bool = True,
        password: str | None = None,
    ) -> str:
        """Render a structured result, or extract one from a local PDF first.

        ``password`` is used only when a path is given (see :meth:`extract_text`).
        """
        result = (
            source_or_result
            if isinstance(source_or_result, StructuredDocumentResult)
            else self.extract_document(source_or_result, password=password)
        )
        return render_structured_markdown(result, emit_page_breaks=emit_page_breaks)

    def extract_markdown(
        self,
        pdf_path: str | Path,
        *,
        emit_page_breaks: bool = True,
        language: str = "eng",
        language_mode: str | None = None,
        languages: Sequence[str] | None = None,
        password: str | None = None,
    ) -> str:
        """Convenience alias for structured extraction followed by Markdown.

        ``password`` behaves as in :meth:`extract_text`.
        """
        kwargs: dict[str, object] = {}
        if password is not None:
            kwargs["password"] = password
        with _typed_password_errors():
            result = self._structured_processor.process_document(
                pdf_path,
                language=language,
                language_mode=language_mode,
                languages=languages,
                **kwargs,
            )
        return render_structured_markdown(result, emit_page_breaks=emit_page_breaks)

    def make_searchable_pdf(
        self,
        source_pdf: str | Path,
        output_pdf: str | Path,
        *,
        language: str = "eng",
        language_mode: str | None = None,
        languages: Sequence[str] | None = None,
        language_usage: Mapping[str, float] | None = None,
        result: DocumentResult | None = None,
        job_id: str | None = None,
    ) -> DocumentResult:
        """Create and independently validate a searchable PDF from a PDF.

        ``job_id`` is an optional diagnostic correlation value for application
        consumers. It is not persisted in the document or used for ownership.
        """
        checked = result or self.extract_text(
            source_pdf,
            language=language,
            language_mode=language_mode,
            languages=languages,
            language_usage=language_usage,
            profile=OCRProfile.SEARCHABLE_PDF_V2,
        )
        self._searchable_pdf_renderer.render(source_pdf, checked, output_pdf, job_id=job_id)
        return checked

    def apply_markup(
        self,
        input_path: str | Path,
        output_path: str | Path,
        *,
        action: MarkupAction | str,
        query: str,
        language: str = "eng",
        language_mode: str | None = None,
        languages: Sequence[str] | None = None,
        language_usage: Mapping[str, float] | None = None,
        mode: MarkupMode | str = MarkupMode.SMART,
        color: tuple[float, float, float] = (1.0, 1.0, 0.0),
        cancellation_check: Callable[[], None] | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
        result: DocumentResult | None = None,
    ) -> MarkupExecutionResult:
        """Apply one OCR-aware markup operation to a local PDF.

        ``result`` optionally supplies an existing canonical
        :class:`DocumentResult` for the same PDF (validated like
        :meth:`apply_markup_regions`; it must cover every page). OCR is then
        skipped, the language arguments are unused and ``progress_callback``
        is not called. Omitted, behavior is unchanged.

        This is a deliberately thin public wrapper around the extracted
        markup engine.  It accepts the string values used by application
        consumers while retaining the canonical SDK enums and result schema.
        PDFNest owns storage, jobs, authorization, and lifecycle concerns.
        """
        selected_action = action if isinstance(action, MarkupAction) else MarkupAction(str(action))
        selected_mode = mode if isinstance(mode, MarkupMode) else MarkupMode(str(mode))
        return apply_ocr_markup(
            input_path,
            output_path,
            action=selected_action,
            query=query,
            language=language,
            language_mode=language_mode,
            languages=languages,
            language_usage=language_usage,
            mode=selected_mode,
            color=color,
            cancellation_check=cancellation_check,
            progress_callback=progress_callback,
            max_raster_pixels=getattr(getattr(self, "config", None), "max_raster_pixels", None),
            result=result,
            ocr_engine=getattr(getattr(self, "config", None), "ocr_engine", OCR_ENGINE_AUTO),
        )

    def apply_markup_regions(
        self,
        input_path: str | Path,
        output_path: str | Path,
        *,
        action: MarkupAction | str,
        regions: Sequence[MarkupRegion],
        mode: MarkupMode | str = MarkupMode.SMART,
        result: DocumentResult | None = None,
        password: str | None = None,
        language: str = "eng",
        language_mode: str | None = None,
        languages: Sequence[str] | None = None,
        language_usage: Mapping[str, float] | None = None,
        routing_policy: str = "AUTO",
        cancellation_check: Callable[[], None] | None = None,
        page_timeout_seconds: float | None = None,
        page_progress_callback: Callable[[int, int, object], None] | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> RegionMarkupExecutionResult:
        """Apply markup to typed visible page rectangles with source-aware geometry.

        ``MarkupMode.MANUAL`` maps the supplied visible rectangles once into
        canonical PDF coordinates at the annotation boundary and never
        extracts text. OCR-aware modes either reuse a compatible public
        :class:`DocumentResult` or make exactly one ``extract_text`` call.
        ``MarkupRegion.page_number`` is one-based; its rectangle is in visible
        CropBox-relative PDF points with a top-left origin.  Native text
        selection derotates that input rectangle for PyMuPDF intersection;
        OCR selection preserves its existing visible geometry.
        """
        selected_action = action if isinstance(action, MarkupAction) else MarkupAction(str(action))
        selected_mode = mode if isinstance(mode, MarkupMode) else MarkupMode(str(mode))
        selected_regions = tuple(regions)
        affected_page_indices = tuple(
            sorted({region.page_number - 1 for region in selected_regions if region.page_number > 0})
        )
        reused = selected_mode is not MarkupMode.MANUAL and result is not None
        extracted = False
        canonical_result = result
        if selected_mode is not MarkupMode.MANUAL and canonical_result is None:
            canonical_result = self.extract_text(
                input_path,
                password=password,
                language=language,
                language_mode=language_mode,
                languages=languages,
                language_usage=language_usage,
                profile=OCRProfile.OCR_TEXT_V2,
                routing_policy=routing_policy,
                cancellation_check=cancellation_check,
                page_timeout_seconds=page_timeout_seconds,
                page_progress_callback=page_progress_callback,
                page_indices=affected_page_indices,
            )
            extracted = True
        with _typed_password_errors():
            return apply_region_markup(
                input_path,
                output_path,
                action=selected_action,
                regions=selected_regions,
                mode=selected_mode,
                result=canonical_result,
                document_result_reused=reused,
                extraction_performed=extracted,
                password=password,
                cancellation_check=cancellation_check,
                progress_callback=progress_callback,
            )

    def render_text(self, result: DocumentResult) -> str:
        """Render validated canonical OCR text without application concerns."""
        return self._text_renderer.render(result)

    def capabilities(self) -> dict[str, object]:
        """Return safe local capability information for this processor."""
        return build_doctor_report(self.config)


DocumentEngine = DocumentProcessor
