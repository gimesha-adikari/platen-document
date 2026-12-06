"""platen-document: local PDF text, OCR, Markdown and markup.

Quick start::

    import platen_document as pd

    with pd.open("scan.pdf") as doc:
        print(doc.text)
    pd.convert("scan.pdf", "scan.md")

``DocumentProcessor`` and ``EngineConfiguration`` remain the advanced layer.
Names are imported lazily (PEP 562), so ``import platen_document`` loads no
OCR engine, worker or PDF library.
"""

# ruff: noqa: F401  (the TYPE_CHECKING block re-exports names listed in __all__)
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

# name -> (module, attribute)
_LAZY: dict[str, tuple[str, str]] = {
    # facade (0.2)
    "open": ("._document", "open"),
    "convert": ("._document", "convert"),
    "Document": ("._document", "Document"),
    "Pages": ("._document", "Pages"),
    "Page": ("._document", "Page"),
    "Options": ("._options", "Options"),
    "PageText": ("._results", "PageText"),
    "DocumentText": ("._results", "DocumentText"),
    "MarkdownResult": ("._results", "MarkdownResult"),
    "Table": ("._results", "Table"),
    "SearchableResult": ("._results", "SearchableResult"),
    "HighlightMatch": ("._results", "HighlightMatch"),
    "HighlightResult": ("._results", "HighlightResult"),
    "ConversionResult": ("._results", "ConversionResult"),
    "SCHEMA_VERSION": ("._results", "SCHEMA_VERSION"),
    "schema_path": ("._results", "schema_path"),
    **{
        name: (".errors", name)
        for name in (
            "PlatenError", "InvalidOptions", "DocumentNotFound", "UnsupportedFormat",
            "PasswordRequired", "WrongPassword", "CorruptDocument", "PageOutOfRange",
            "LanguageDataMissing", "EngineUnavailable", "OperationTimeout", "OperationCancelled",
            "NotSupported", "ResourceLimitExceeded", "DocumentClosed", "ProcessingFailed",
        )
    },
    # advanced layer (unchanged names)
    "DocumentEngine": (".api", "DocumentEngine"),
    "DocumentProcessor": (".api", "DocumentProcessor"),
    "EngineConfiguration": (".api", "EngineConfiguration"),
    "RasterDpiMetadataPolicy": (".api", "RasterDpiMetadataPolicy"),
    **{
        name: (".engine.errors", name)
        for name in (
            "ConfigurationError", "RasterAdmissionError", "AnnotationWriteError",
            "AmbiguousSelectionError", "EngineUnavailableError", "MarkupError",
            "OCRCancellationError", "OCRTimeoutError", "TextNotFoundError",
            "WordGeometryUnavailableError",
        )
    },
    "DocumentResult": (".engine.contracts", "DocumentResult"),
    "PageGeometry": (".engine.contracts", "PageGeometry"),
    "Rect": (".engine.contracts", "Rect"),
    **{
        name: (".engine.markup", name)
        for name in (
            "MarkupAction", "MarkupColor", "MarkupExecutionResult", "MarkupMode", "MarkupRegion",
            "MarkupRegionStatus", "MarkupSelection", "MarkupSourceType",
            "RegionMarkupExecutionResult", "ResolvedMarkupRegion",
        )
    },
    "OCRProfile": (".engine.validation", "OCRProfile"),
}

__all__ = sorted([*_LAZY, "__version__", "errors"])


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("platen-document")
    except PackageNotFoundError:
        return "0+unknown"


def __getattr__(name: str) -> Any:
    target = _LAZY.get(name)
    if target is not None:
        value = getattr(importlib.import_module(target[0], __name__), target[1])
    elif name == "__version__":
        value = _version()
    else:
        try:
            value = importlib.import_module(f".{name}", __name__)
        except ModuleNotFoundError as exc:
            if exc.name != f"{__name__}.{name}":
                raise
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


if TYPE_CHECKING:  # static analysers see the eager imports (re-exports)
    from . import errors
    from ._document import Document, Page, Pages, convert, open
    from ._options import Options
    from ._results import (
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
    from .api import DocumentEngine, DocumentProcessor, EngineConfiguration, RasterDpiMetadataPolicy
    from .engine.contracts import DocumentResult, PageGeometry, Rect
    from .engine.errors import (
        AmbiguousSelectionError,
        AnnotationWriteError,
        ConfigurationError,
        EngineUnavailableError,
        MarkupError,
        OCRCancellationError,
        OCRTimeoutError,
        RasterAdmissionError,
        TextNotFoundError,
        WordGeometryUnavailableError,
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
        PageOutOfRange,
        PasswordRequired,
        PlatenError,
        ProcessingFailed,
        ResourceLimitExceeded,
        UnsupportedFormat,
        WrongPassword,
    )
    from .engine.markup import (
        MarkupAction,
        MarkupColor,
        MarkupExecutionResult,
        MarkupMode,
        MarkupRegion,
        MarkupRegionStatus,
        MarkupSelection,
        MarkupSourceType,
        RegionMarkupExecutionResult,
        ResolvedMarkupRegion,
    )
    from .engine.validation import OCRProfile
