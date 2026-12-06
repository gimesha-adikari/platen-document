"""Typed failures for the OCR V2 worker-core boundary."""

from __future__ import annotations


class OCRV2Error(Exception):
    """Base class for failures safe to classify at the page/document boundary."""


class ConfigurationError(OCRV2Error, ValueError):
    pass


class RasterAdmissionError(OCRV2Error, ValueError):
    """Document-fatal rejection of unsafe raster geometry or allocation size."""


class EngineUnavailableError(OCRV2Error):
    pass


class TessdataMissingError(EngineUnavailableError):
    """Requested Tesseract language data is not available to the bundled engine.

    ``missing`` lists the language ids (``osd`` is never reported here: missing
    orientation data only disables orientation detection).  ``hint`` tells the
    caller how to supply the data.
    """

    def __init__(self, missing: tuple[str, ...], searched: tuple[str, ...], hint: str) -> None:
        self.missing = tuple(missing)
        self.searched = tuple(searched)
        self.hint = hint
        super().__init__(
            f"Tesseract language data not found for: {', '.join(self.missing)}. "
            f"Searched: {', '.join(self.searched) or 'no directories'}. {hint}"
        )


class NativeTextUndecidedError(OCRV2Error):
    pass


class PageValidationError(OCRV2Error):
    pass


class DocumentValidationError(OCRV2Error):
    pass


class RenderingNotEligibleError(OCRV2Error):
    """Fail-closed render/validation error with safe forensic context."""

    def __init__(
        self,
        message: str,
        *,
        substage: str | None = None,
        reason_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.substage = substage
        self.reason_code = reason_code


class OCRCancellationError(OCRV2Error):
    pass


class OCRTimeoutError(OCRV2Error):
    pass


class LanguageDetectionUncertainError(OCRV2Error):
    """AUTO mode could not choose a safe language set within its budget."""
    pass


class MarkupError(OCRV2Error):
    """Base class for safe OCR-aware markup classifications."""


class TextNotFoundError(MarkupError):
    pass


class AmbiguousSelectionError(MarkupError):
    pass


class WordGeometryUnavailableError(MarkupError):
    pass


class AnnotationWriteError(MarkupError):
    pass
