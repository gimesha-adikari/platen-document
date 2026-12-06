"""``pd.open`` / ``pd.convert``: the plug-and-play layer over ``DocumentProcessor``.

Design: docs/design/0.2-facade.md. Nothing heavy is imported at module import
time; the engine, PyMuPDF (indirectly, through the existing engine) and
pypdfium2 are imported on first use.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, overload

from ._options import Options
from ._results import (
    ConversionResult,
    DocumentText,
    HighlightMatch,
    HighlightResult,
    MarkdownResult,
    PageText,
    SearchableResult,
    Table,
)
from .errors import (
    CorruptDocument,
    DocumentClosed,
    DocumentNotFound,
    EngineUnavailable,
    InvalidOptions,
    LanguageDataMissing,
    NotSupported,
    OperationCancelled,
    OperationTimeout,
    PasswordRequired,
    PlatenError,
    ProcessingFailed,
    ResourceLimitExceeded,
    UnsupportedFormat,
    WrongPassword,
)

if TYPE_CHECKING:
    from .api import DocumentProcessor, EngineConfiguration

__all__ = ["open", "convert", "Document", "Pages", "Page"]

# The existing internals use PyMuPDF and PDFium, neither of which is safe to
# drive from several threads at once, so every engine call made by the facade
# is serialised process-wide. The lock holds no data.
_ENGINE_LOCK = threading.RLock()

_FORMATS = {".md": "md", ".markdown": "md", ".txt": "txt", ".text": "txt", ".json": "json", ".pdf": "pdf"}
_DEFERRED_FORMATS = {".docx": "docx", ".doc": "docx", ".odt": "odt", ".html": "html", ".htm": "html"}


# -- cooperative cancel / timeout -------------------------------------------------------

class _Control:
    """One operation's deadline and cancel signal, checked between pages."""

    def __init__(self, options: Options) -> None:
        self.deadline = None if options.timeout is None else time.monotonic() + options.timeout
        self.timeout = options.timeout
        self.cancel = options.cancel
        self.reason: str | None = None

    def cancelled(self) -> bool:
        signal = self.cancel
        if signal is None:
            return False
        is_set = getattr(signal, "is_set", None)
        return bool(is_set()) if callable(is_set) else bool(signal())

    def check(self) -> None:
        """Passed to the engine as ``cancellation_check``."""
        if self.reason is None:
            if self.cancelled():
                self.reason = "cancelled"
            elif self.deadline is not None and time.monotonic() > self.deadline:
                self.reason = "timeout"
        if self.reason is not None:
            from .engine.errors import OCRCancellationError

            raise OCRCancellationError(f"operation {self.reason}")

    def raise_typed(self) -> None:
        if self.reason == "timeout":
            raise OperationTimeout(f"operation exceeded its timeout of {self.timeout:g}s")
        raise OperationCancelled("operation was cancelled")


@contextmanager
def _boundary(control: _Control | None = None) -> Iterator[None]:
    """Map internal exceptions onto the typed facade errors (internals unchanged)."""
    try:
        yield
    except PlatenError:
        raise
    except Exception as exc:
        raise _translate(exc, control) from exc


def _translate(exc: Exception, control: _Control | None) -> PlatenError:
    from .engine import errors as engine_errors

    message = str(exc) or type(exc).__name__
    if isinstance(exc, engine_errors.OCRCancellationError):
        if control is not None and control.reason == "timeout":
            return OperationTimeout(f"operation exceeded its timeout of {control.timeout:g}s")
        return OperationCancelled("operation was cancelled")
    if isinstance(exc, engine_errors.OCRTimeoutError):
        return OperationTimeout(message)
    if isinstance(exc, engine_errors.TessdataMissingError):
        return LanguageDataMissing(message, missing=exc.missing, hint=exc.hint)
    if isinstance(exc, engine_errors.EngineUnavailableError):
        return _engine_error(message)
    if isinstance(exc, engine_errors.RasterAdmissionError):
        return ResourceLimitExceeded(message)
    if isinstance(exc, engine_errors.PDFPasswordError) and exc.reason == engine_errors.PDFPasswordError.REQUIRED:
        return PasswordRequired("the PDF is password-protected")
    if isinstance(exc, ValueError) and "password authentication failed" in message:
        return WrongPassword("the PDF password was rejected")
    if isinstance(exc, ValueError) and "exceeds the configured" in message:
        return ResourceLimitExceeded(message)
    try:
        from .engine.language_policy import LanguagePolicyError
    except ImportError:  # pragma: no cover - defensive
        LanguagePolicyError = ()  # type: ignore[assignment]
    if LanguagePolicyError and isinstance(exc, LanguagePolicyError):
        return InvalidOptions(f"languages: {message}")
    return ProcessingFailed(f"{type(exc).__name__}: {message}")


def _engine_error(message: str, missing: tuple[str, ...] = ()) -> PlatenError:
    if "language" in message.lower():
        return LanguageDataMissing(message, missing=missing)
    return EngineUnavailable(message)


def _environment_problem(languages: tuple[str, ...], config: "EngineConfiguration") -> PlatenError | None:
    """Return a typed error when no Tesseract engine can run ``languages``, else None.

    Only the engines that ``config.ocr_engine`` allows are probed: ``system``
    never constructs the bundled adapter, ``bundled`` never probes the binary.
    """
    from .engine.adapters import TesseractAdapter
    from .engine.routing import OCR_ENGINE_BUNDLED, OCR_ENGINE_SYSTEM, ocr_engine_hint

    mode = getattr(config, "ocr_engine", "auto")
    expression = "+".join(languages)
    reasons: list[str] = []
    if mode != OCR_ENGINE_SYSTEM:
        from .engine.adapters import TesserocrAdapter

        bundled = TesserocrAdapter(expression, tessdata_dir=config.tessdata_dir).availability()
        if bundled.available:
            return None
        reasons.append(f"bundled engine: {bundled.reason}")
    if mode != OCR_ENGINE_BUNDLED:
        system = TesseractAdapter(
            expression, tessdata_dir=config.tessdata_dir, tesseract_binary=config.tesseract_binary,
        ).availability()
        if system.available:
            return None
        reasons.append(f"system tesseract: {system.reason}")
    detail = "; ".join(reasons)
    hint = ocr_engine_hint(mode) or None
    if mode != OCR_ENGINE_SYSTEM:
        from .engine.adapters.tesserocr import resolve_tessdata

        missing = resolve_tessdata(languages, config.tessdata_dir).missing
        if missing:
            return LanguageDataMissing(f"no OCR language data for {', '.join(missing)} ({detail})", missing=tuple(missing))
    if hint is not None:
        return EngineUnavailable(f"no OCR engine is usable with ocr_engine={mode!r} ({detail})", hint=hint)
    return EngineUnavailable(f"no OCR engine is usable ({detail})")


# -- pypdfium2 preflight and temporary copies ------------------------------------------

def _looks_like_pdf(path: Path) -> bool:
    with path.open("rb") as handle:
        return b"%PDF-" in handle.read(1024)


def _pdfium_open(path: Path, password: str | None) -> Any:
    import pypdfium2 as pdfium

    try:
        return pdfium.PdfDocument(str(path), password=password)
    except pdfium.PdfiumError as exc:
        code = getattr(exc, "err_code", None)
        if code == pdfium.raw.FPDF_ERR_PASSWORD:
            if password:
                raise WrongPassword("the PDF password was rejected") from exc
            raise PasswordRequired(f"{path.name} is password-protected") from exc
        if code == pdfium.raw.FPDF_ERR_SECURITY:
            raise NotSupported(f"{path.name} uses an unsupported security handler") from exc
        raise CorruptDocument(f"{path.name} could not be read as a PDF") from exc


class _Info:
    __slots__ = ("page_count", "needs_password")

    def __init__(self, page_count: int, needs_password: bool) -> None:
        self.page_count = page_count
        self.needs_password = needs_password


def _preflight(path: Path, password: str | None) -> _Info:
    if not _looks_like_pdf(path):
        raise UnsupportedFormat(f"{path.name} is not a PDF")
    needs_password = False
    try:
        document = _pdfium_open(path, None)
    except PasswordRequired:
        if not password:
            raise
        needs_password = True
        document = _pdfium_open(path, password)
    try:
        return _Info(len(document), needs_password)
    finally:
        document.close()


@contextmanager
def _prepared_source(
    path: Path, password: str | None, info: _Info, indices: tuple[int, ...] | None,
) -> Iterator[tuple[Path, tuple[int, ...]]]:
    """Yield ``(pdf, original_indexes)``: the file itself, or a private decrypted/subset copy.

    The copy lives in a private temporary directory removed on exit.
    """
    all_pages = tuple(range(info.page_count))
    if not info.needs_password and (indices is None or indices == all_pages):
        yield path, all_pages
        return
    selected = all_pages if indices is None else indices
    import pypdfium2 as pdfium

    with tempfile.TemporaryDirectory(prefix="platen-document-") as directory:
        target = Path(directory) / path.name
        source = _pdfium_open(path, password if info.needs_password else None)
        try:
            copy = pdfium.PdfDocument.new()
            try:
                copy.import_pages(source, list(selected))
                copy.save(str(target))
            finally:
                copy.close()
        finally:
            source.close()
        yield target, selected


def _runs(flags: tuple[bool, ...]) -> list[tuple[bool, int, int]]:
    """Consecutive ``(flag, start, stop)`` runs of equal flags."""
    runs: list[tuple[bool, int, int]] = []
    for index, flag in enumerate(flags):
        if runs and runs[-1][0] == flag:
            runs[-1] = (flag, runs[-1][1], index + 1)
        else:
            runs.append((flag, index, index + 1))
    return runs


def _write_mixed_searchable(
    processor: "DocumentProcessor", source: Path, result: Any, native: tuple[bool, ...], target: Path, control: _Control,
) -> None:
    """Searchable PDF for a document mixing text-layer pages and scanned pages.

    The scanned pages are copied (pypdfium2) into a private subset PDF, the
    existing searchable-PDF renderer adds the text layer using the OCR result
    already computed for them (re-indexed to the subset, no second OCR pass),
    and the output is reassembled in the original order: text-layer pages are
    copied through unchanged, scanned pages come from the rendered subset.
    Outlines and document metadata are not carried over. The destination is
    replaced only after the whole document was written.
    """
    from dataclasses import replace

    import pypdfium2 as pdfium

    from .engine.contracts import SourceMetadata

    scanned = [index for index, flag in enumerate(native) if not flag]
    position = {index: offset for offset, index in enumerate(scanned)}
    with tempfile.TemporaryDirectory(prefix="platen-document-") as directory:
        subset_pdf = Path(directory) / "scanned.pdf"
        rendered_pdf = Path(directory) / "scanned-searchable.pdf"
        assembled_pdf = Path(directory) / "assembled.pdf"
        original = pdfium.PdfDocument(str(source))
        try:
            subset = pdfium.PdfDocument.new()
            try:
                subset.import_pages(original, scanned)
                subset.save(str(subset_pdf))
            finally:
                subset.close()
        finally:
            original.close()
        pages = tuple(
            replace(result.pages[index], page_index=offset, page_id=f"page-{offset}")
            for offset, index in enumerate(scanned)
        )
        subset_result = replace(
            result,
            source=SourceMetadata(source_id=f"{result.source.source_id}#scanned", page_count=len(pages), filename=subset_pdf.name),
            pages=pages,
            capabilities=frozenset(capability for page in pages for capability in page.capabilities),
        )
        control.check()
        processor.make_searchable_pdf(subset_pdf, rendered_pdf, result=subset_result)
        control.check()
        original = pdfium.PdfDocument(str(source))
        rendered = pdfium.PdfDocument(str(rendered_pdf))
        output = pdfium.PdfDocument.new()
        try:
            for is_native, start, stop in _runs(native):
                if is_native:
                    output.import_pages(original, list(range(start, stop)), index=start)
                else:
                    output.import_pages(rendered, [position[index] for index in range(start, stop)], index=start)
            output.save(str(assembled_pdf))
        finally:
            output.close()
            rendered.close()
            original.close()
        control.check()
        fd, staged_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".pdf", dir=target.parent)
        os.close(fd)
        staged = Path(staged_name)
        try:
            shutil.copyfile(assembled_pdf, staged)
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)


# -- the public objects ------------------------------------------------------------------

class Page:
    """A lazy view of one page; nothing runs until ``.text`` or ``.result()``."""

    __slots__ = ("_document", "index")

    def __init__(self, document: "Document", index: int) -> None:
        self._document = document
        self.index = index

    @property
    def number(self) -> int:
        return self.index + 1

    def result(self, **options: Any) -> PageText:
        return self._document.extract(**options, pages=[self.number]).pages[0]

    @property
    def text(self) -> str:
        return self.result().text

    @property
    def source(self) -> str:
        return self.result().source

    @property
    def used_ocr(self) -> bool:
        return self.result().used_ocr

    def to_dict(self, **options: Any) -> dict[str, Any]:
        return self.result(**options).to_dict()

    def __repr__(self) -> str:
        return f"<Page {self.number} of {self._document.path.name}>"


class Pages(Sequence[Page]):
    """The open-time page selection as a sequence of lazy :class:`Page` views."""

    def __init__(self, document: "Document") -> None:
        self._document = document

    def _indices(self) -> tuple[int, ...]:
        return self._document._selected_indices()

    def __len__(self) -> int:
        return len(self._indices())

    @overload
    def __getitem__(self, item: int) -> Page: ...

    @overload
    def __getitem__(self, item: slice) -> tuple[Page, ...]: ...

    def __getitem__(self, item: int | slice) -> Page | tuple[Page, ...]:
        indices = self._indices()
        if isinstance(item, slice):
            return tuple(Page(self._document, index) for index in indices[item])
        try:
            return Page(self._document, indices[item])
        except IndexError:
            raise IndexError(f"page position {item} is outside the {len(indices)} selected page(s)") from None

    def __repr__(self) -> str:
        return f"<Pages {len(self)} of {self._document.path.name}>"


class Document:
    """A lazily processed PDF. Create it with :func:`platen_document.open`."""

    def __init__(self, path: Path, options: Options, config: "EngineConfiguration | None" = None) -> None:
        self._path = path
        self._options = options
        self._config = config
        self._lock = threading.RLock()
        self._closed = False
        self._processor: "DocumentProcessor | None" = None
        self._stamp: tuple[int, int] | None = None
        self._info: dict[str | None, _Info] = {}
        self._page_cache: dict[tuple[int, tuple[str, ...], str | None], PageText] = {}
        self._structured_cache: dict[tuple[Any, ...], tuple[Any, tuple[int, ...]]] = {}

    # -- plumbing -----------------------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    @property
    def options(self) -> Options:
        return self._options

    def _check_fresh(self) -> None:
        if self._closed:
            raise DocumentClosed(f"{self._path.name} is closed")
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            raise DocumentNotFound(f"{self._path} no longer exists") from None
        stamp = (stat.st_size, stat.st_mtime_ns)
        if stamp != self._stamp:
            self._stamp = stamp
            self._info.clear()
            self._page_cache.clear()
            self._structured_cache.clear()

    def _info_for(self, password: str | None) -> _Info:
        info = self._info.get(password)
        if info is None:
            with _ENGINE_LOCK:
                info = _preflight(self._path, password)
            self._info[password] = info
        return info

    def _engine_config(self) -> "EngineConfiguration":
        return self._processor_instance().config

    def _processor_instance(self) -> "DocumentProcessor":
        if self._processor is None:
            from .api import DocumentProcessor

            self._processor = DocumentProcessor(self._config)
        return self._processor

    @contextmanager
    def _operation(self, options: Options) -> Iterator[tuple[_Control, _Info]]:
        control = _Control(options)
        with self._lock:
            with _boundary(control):
                self._check_fresh()
                info = self._info_for(options.password)
                if control.cancelled() or (control.deadline is not None and time.monotonic() > control.deadline):
                    control.reason = "cancelled" if control.cancelled() else "timeout"
                    control.raise_typed()
                yield control, info

    def _selected_indices(self) -> tuple[int, ...]:
        with self._lock, _boundary():
            self._check_fresh()
            return self._options.all_indices(self._info_for(self._options.password).page_count)

    def _raise_for_failed_pages(self, failed: list[Any], languages: tuple[str, ...]) -> None:
        if not failed:
            return
        codes = {getattr(page, "failure_code", None) for page in failed}
        if codes & {"EngineUnavailableError", "TessdataMissingError"} or codes == {None}:
            problem = _environment_problem(languages, self._engine_config())
            if problem is not None:
                raise problem
            for page in failed:
                if getattr(page, "failure_code", None) in {"EngineUnavailableError", "TessdataMissingError"}:
                    raise _engine_error(page.failure_message or "OCR engine unavailable")

    # -- public API ---------------------------------------------------------------------

    @property
    def page_count(self) -> int:
        with self._lock, _boundary():
            self._check_fresh()
            return self._info_for(self._options.password).page_count

    @property
    def pages(self) -> Pages:
        return Pages(self)

    @property
    def text(self) -> str:
        return self.extract().text

    def extract(self, **options: Any) -> DocumentText:
        """Text of the selected pages; OCR runs only on pages without a usable text layer."""
        selected = self._options.merged(**options)
        languages = selected.engine_languages
        with self._operation(selected) as (control, info):
            indices = selected.all_indices(info.page_count)
            key = (languages, selected.password)
            missing = [index for index in indices if (index, *key) not in self._page_cache]
            if missing:
                whole = len(missing) == info.page_count
                failed: list[Any] = []

                def keep(_done: int, _total: int, page: Any) -> None:
                    if page.status.value == "FAILED":
                        failed.append(page)
                    else:
                        self._page_cache[(page.page_index, *key)] = PageText._from_engine(page)

                with _ENGINE_LOCK:
                    result = self._processor_instance().extract_text(
                        self._path,
                        password=selected.password if info.needs_password else None,
                        language="+".join(languages),
                        cancellation_check=control.check,
                        page_progress_callback=keep,
                        page_indices=None if whole else missing,
                    )
                    self._raise_for_failed_pages(failed, languages)
                fresh = {page.page_index: PageText._from_engine(page) for page in result.pages}
            else:
                fresh = {}
            pages = tuple(self._page_cache.get((index, *key)) or fresh[index] for index in indices)
            return DocumentText._from_pages(pages, info.page_count, self._path.name)

    def _structured(self, selected: Options, control: _Control, info: _Info) -> tuple[Any, tuple[int, ...]]:
        languages = selected.engine_languages
        indices = selected.page_indices(info.page_count)
        key = (indices, languages, selected.password)
        cached = self._structured_cache.get(key)
        if cached is not None:
            return cached
        with _ENGINE_LOCK:
            with _prepared_source(self._path, selected.password, info, indices) as (source, mapping):
                result = self._processor_instance().extract_document(
                    source, language="+".join(languages), cancellation_check=control.check,
                )
            failed = [page for page in result.pages if page.status == "FAILED"]
            self._raise_for_failed_pages(failed, languages)
        self._structured_cache[key] = (result, mapping)
        return result, mapping

    def markdown(self, **options: Any) -> MarkdownResult:
        """Structured Markdown of the selected pages (``str(result)`` is the text)."""
        selected = self._options.merged(**options)
        with self._operation(selected) as (control, info):
            result, mapping = self._structured(selected, control, info)
            from .engine.structured import render_structured_markdown

            return MarkdownResult(
                markdown=render_structured_markdown(result),
                pages=tuple(index + 1 for index in mapping),
                page_count=info.page_count,
                ocr_pages=tuple(
                    mapping[page.page_index] + 1
                    for page in result.pages
                    if page.processing_source in {"OCR_RECOGNITION", "HYBRID"}
                ),
                warnings=tuple(result.warnings),
            )

    def extract_tables(self, **options: Any) -> tuple[Table, ...]:
        """Tables the structured layer found (native tables via pdfplumber)."""
        selected = self._options.merged(**options)
        with self._operation(selected) as (control, info):
            result, mapping = self._structured(selected, control, info)
            return tuple(
                Table._from_element(element, mapping[page.page_index] + 1)
                for page in result.pages
                for element in page.elements
                if element.type.value == "TABLE"
            )

    @property
    def tables(self) -> tuple[Table, ...]:
        return self.extract_tables()

    def searchable(self, output: str | os.PathLike[str], **options: Any) -> SearchableResult:
        """Write a searchable PDF (invisible OCR text layer) of the selected pages."""
        selected = self._options.merged(**options)
        target = Path(output)
        from .engine.validation import OCRProfile

        with self._operation(selected) as (control, info):
            languages = selected.engine_languages
            indices = selected.page_indices(info.page_count)
            target.parent.mkdir(parents=True, exist_ok=True)
            with _ENGINE_LOCK:
                with _prepared_source(self._path, selected.password, info, indices) as (source, mapping):
                    processor = self._processor_instance()
                    result = processor.extract_text(
                        source, language="+".join(languages), profile=OCRProfile.SEARCHABLE_PDF_V2,
                        cancellation_check=control.check,
                    )
                    self._raise_for_failed_pages([p for p in result.pages if p.status.value == "FAILED"], languages)
                    control.check()
                    native = tuple(page.processing_source.value == "NATIVE_EXTRACTION" for page in result.pages)
                    from .engine.errors import RenderingNotEligibleError

                    try:
                        if all(native):
                            # Every page already has a validated text layer: it is
                            # searchable as is (the renderer only accepts scans).
                            shutil.copyfile(source, target)
                        elif not any(native):
                            processor.make_searchable_pdf(source, target, result=result)
                        else:
                            _write_mixed_searchable(processor, source, result, native, target, control)
                    except RenderingNotEligibleError as exc:
                        rotated = [
                            mapping[page.page_index] + 1
                            for page, is_native in zip(result.pages, native, strict=True)
                            if not is_native and page.geometry.rotation % 360
                        ]
                        if exc.reason_code == "READING_ORDER_MISMATCH" and rotated:
                            raise NotSupported(
                                f"scanned page(s) {', '.join(map(str, rotated))} carry a /Rotate page attribute, "
                                "which the searchable-PDF renderer does not support yet",
                                hint="Select the other pages with pages=..., or use the text with doc.text.",
                            ) from exc
                        if exc.reason_code != "SOURCE_IMAGE_MISSING":
                            raise
                        raise NotSupported(
                            "a page that needs OCR has no embedded page image (for example vector text with an "
                            "unusable text layer); the searchable-PDF renderer only adds text to scanned images",
                            hint="Select the other pages with pages=..., or use the text with doc.text.",
                        ) from exc
            return SearchableResult(
                output=str(target),
                pages=tuple(index + 1 for index in mapping),
                ocr_pages=tuple(mapping[page.page_index] + 1 for page in result.pages if PageText._from_engine(page).used_ocr),
            )

    def highlight(
        self, terms: str | Sequence[str], output: str | os.PathLike[str], **options: Any,
    ) -> HighlightResult:
        """Highlight every occurrence of each term; write the selected pages to ``output``."""
        wanted = (terms,) if isinstance(terms, str) else tuple(terms)
        if not wanted or any(not isinstance(term, str) or not term.strip() for term in wanted):
            raise InvalidOptions("terms must be a non-empty string or a list of non-empty strings")
        selected = self._options.merged(**options)
        target = Path(output)
        with self._operation(selected) as (control, info):
            languages = selected.engine_languages
            indices = selected.page_indices(info.page_count)
            target.parent.mkdir(parents=True, exist_ok=True)
            matches: list[HighlightMatch] = []
            not_found: list[str] = []
            with _ENGINE_LOCK, tempfile.TemporaryDirectory(prefix="platen-document-") as scratch:
                with _prepared_source(self._path, selected.password, info, indices) as (source, mapping):
                    processor = self._processor_instance()
                    result = processor.extract_text(
                        source, language="+".join(languages), cancellation_check=control.check,
                    )
                    self._raise_for_failed_pages([p for p in result.pages if p.status.value == "FAILED"], languages)
                    from .engine.errors import TextNotFoundError

                    current = source
                    for step, term in enumerate(wanted):
                        control.check()
                        staged = Path(scratch) / f"step-{step}.pdf"
                        try:
                            outcome = processor.apply_markup(current, staged, action="highlight", query=term, result=result)
                        except TextNotFoundError:
                            not_found.append(term)
                            continue
                        current = staged
                        if not outcome.selections:
                            not_found.append(term)
                        matches.extend(
                            HighlightMatch(term, mapping[selection.page_index] + 1, selection.matched_text)
                            for selection in outcome.selections
                        )
                shutil.copyfile(current, target)
            return HighlightResult(
                output=str(target),
                terms=wanted,
                matches=tuple(matches),
                not_found=tuple(not_found),
                pages=tuple(index + 1 for index in mapping),
                ocr_pages=tuple(mapping[page.page_index] + 1 for page in result.pages if PageText._from_engine(page).used_ocr),
            )

    def to_dict(self, **options: Any) -> dict[str, Any]:
        return self.extract(**options).to_dict()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._page_cache.clear()
            self._structured_cache.clear()
            self._info.clear()
            self._processor = None

    def __enter__(self) -> "Document":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        state = "closed" if self._closed else "open"
        return f"<Document {self._path.name} ({state})>"


def open(  # noqa: A001 - the public name is pd.open
    path: str | os.PathLike[str],
    *,
    password: str | None = None,
    pages: Any = None,
    languages: Any = None,
    timeout: float | None = None,
    cancel: Any = None,
    config: "EngineConfiguration | None" = None,
) -> Document:
    """Open a PDF lazily: only the path is checked until a result is requested."""
    options = Options(password=password, pages=pages, languages=languages, timeout=timeout, cancel=cancel)
    resolved = Path(path).expanduser()
    if not resolved.exists():
        raise DocumentNotFound(f"{resolved} does not exist")
    if not resolved.is_file():
        raise UnsupportedFormat(f"{resolved} is not a file")
    return Document(resolved, options, config)


def _output_format(destination: Path, requested: str | None) -> str:
    if requested is not None:
        value = str(requested).lower().lstrip(".")
        if value in {"md", "markdown"}:
            return "md"
        if value in {"txt", "text", "json", "pdf"}:
            return {"text": "txt"}.get(value, value)
        if value in set(_DEFERRED_FORMATS.values()):
            raise NotSupported(f"format {value!r} is not supported yet")
        raise UnsupportedFormat(f"format {requested!r} is not one of md, txt, json, pdf")
    suffix = destination.suffix.lower()
    if suffix in _FORMATS:
        return _FORMATS[suffix]
    if suffix in _DEFERRED_FORMATS:
        raise NotSupported(f"{suffix} output is not supported yet")
    raise UnsupportedFormat(f"cannot tell the output format from {destination.name!r}; use .md, .txt, .json or .pdf")


def convert(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    format: str | None = None,  # noqa: A002 - mirrors the CLI flag
    password: str | None = None,
    pages: Any = None,
    languages: Any = None,
    timeout: float | None = None,
    cancel: Any = None,
    config: "EngineConfiguration | None" = None,
) -> ConversionResult:
    """Convert a PDF in one call; the format comes from ``dst``'s extension unless given."""
    destination = Path(dst).expanduser()
    kind = _output_format(destination, format)
    with open(src, password=password, pages=pages, languages=languages, timeout=timeout, cancel=cancel, config=config) as document:
        if kind == "pdf":
            written = document.searchable(destination)
            return ConversionResult(str(destination), kind, written.pages, written.ocr_pages)
        if kind == "md":
            markdown = document.markdown()
            body, page_numbers, ocr_pages = markdown.markdown, markdown.pages, markdown.ocr_pages
        else:
            extracted = document.extract()
            body = extracted.text if kind == "txt" else json.dumps(extracted.to_dict(), ensure_ascii=False, indent=2) + "\n"
            page_numbers, ocr_pages = tuple(page.number for page in extracted.pages), extracted.ocr_pages
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(body, encoding="utf-8")
        return ConversionResult(str(destination), kind, page_numbers, ocr_pages)

