"""Typed errors raised by the ``pd.open`` / ``pd.convert`` facade.

Every error has a stable machine-readable ``code`` and a human ``hint`` that
says how to fix the problem. These classes are raised at the facade
boundary (and, for encrypted PDFs, ``PasswordRequired`` / ``WrongPassword`` by
``DocumentProcessor`` too); the engine's internal exceptions are unchanged and
are kept as ``__cause__`` for debugging.
"""

from __future__ import annotations

__all__ = [
    "PlatenError",
    "InvalidOptions",
    "DocumentNotFound",
    "UnsupportedFormat",
    "PasswordRequired",
    "WrongPassword",
    "CorruptDocument",
    "PageOutOfRange",
    "LanguageDataMissing",
    "EngineUnavailable",
    "OperationTimeout",
    "OperationCancelled",
    "NotSupported",
    "ResourceLimitExceeded",
    "DocumentClosed",
    "ProcessingFailed",
]


class PlatenError(Exception):
    """Base class of every facade error: ``code`` is stable, ``hint`` is advice."""

    code: str = "platen_error"
    default_hint: str = ""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint if hint is not None else self.default_hint

    def __str__(self) -> str:
        return self.message

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "hint": self.hint}


class InvalidOptions(PlatenError, ValueError):
    code = "invalid_options"
    default_hint = "Check the option value against the examples in docs/quickstart.md."


class DocumentNotFound(PlatenError, FileNotFoundError):
    code = "document_not_found"
    default_hint = "Check the path; relative paths are resolved from the current directory."


class UnsupportedFormat(PlatenError):
    code = "unsupported_format"
    default_hint = "Use a PDF input; outputs may end in .md, .txt, .json or .pdf."


class PasswordRequired(PlatenError, ValueError):
    # Also a ValueError: DocumentProcessor raised a bare ValueError for
    # encrypted PDFs before 0.2.2, and ``except ValueError`` keeps working.
    code = "password_required"
    default_hint = "The PDF is encrypted: pass password='...' (CLI: --password or --password-file)."


class WrongPassword(PlatenError, ValueError):
    code = "wrong_password"
    default_hint = "The password was rejected: check it, including case and keyboard layout."


class CorruptDocument(PlatenError):
    code = "corrupt_document"
    default_hint = "The file could not be parsed as a PDF: re-download or re-export it."


class PageOutOfRange(PlatenError, IndexError):
    code = "page_out_of_range"
    default_hint = "Page numbers are 1-based; check doc.page_count."


class LanguageDataMissing(PlatenError):
    code = "language_data_missing"
    default_hint = (
        "Install the Tesseract language data (for example 'apt install tesseract-ocr-deu') "
        "or point TESSDATA_PREFIX at a directory containing <lang>.traineddata. "
        "English is bundled."
    )

    def __init__(self, message: str, *, missing: tuple[str, ...] = (), hint: str | None = None) -> None:
        super().__init__(message, hint=hint)
        self.missing = tuple(missing)


class EngineUnavailable(PlatenError):
    code = "engine_unavailable"
    default_hint = "Run 'platen-document doctor' to see which OCR engines are usable."


class OperationTimeout(PlatenError, TimeoutError):
    code = "timeout"
    default_hint = "Raise timeout=, or select fewer pages with pages=."


class OperationCancelled(PlatenError):
    code = "cancelled"
    default_hint = "The cancel signal was set; pages finished before it are cached on the Document."


class NotSupported(PlatenError):
    code = "not_supported"
    default_hint = "This feature is not available in the facade yet; see docs/design/0.2-facade.md."


class ResourceLimitExceeded(PlatenError):
    code = "resource_limit"
    default_hint = (
        "The document exceeds a configured safety limit; see docs/raster-security.md "
        "or pass config=EngineConfiguration(...) with a higher limit."
    )


class DocumentClosed(PlatenError):
    code = "document_closed"
    default_hint = "Open the file again with pd.open(...)."


class ProcessingFailed(PlatenError):
    code = "processing_failed"
    default_hint = "Inspect the __cause__ of this error; run 'platen-document doctor' for environment problems."
