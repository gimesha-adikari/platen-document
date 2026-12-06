"""Immutable, serialisable facade results (schema: ``schemas/facade-1.schema.json``)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "SCHEMA_VERSION",
    "schema_path",
    "PageText",
    "DocumentText",
    "MarkdownResult",
    "Table",
    "SearchableResult",
    "HighlightMatch",
    "HighlightResult",
    "ConversionResult",
]

SCHEMA_VERSION = "1.0"
_SOURCES = {
    "NATIVE_EXTRACTION": "text_layer",
    "OCR_RECOGNITION": "ocr",
    "HYBRID": "hybrid",
    "NONE": "none",
}
_STATUSES = {"SUCCESS": "ok", "BLANK": "blank", "PARTIAL": "partial", "FAILED": "failed"}


def schema_path() -> Path:
    """Path of the JSON schema shipped with the package for ``SCHEMA_VERSION``."""
    return Path(__file__).with_name("schemas") / f"facade-{SCHEMA_VERSION.split('.')[0]}.schema.json"


def _head(kind: str) -> dict[str, Any]:
    return {"kind": kind, "schema_version": SCHEMA_VERSION}


@dataclass(frozen=True)
class PageText:
    """Text of one page and how it was obtained (``source``: text_layer, ocr, hybrid, none)."""

    index: int
    text: str
    source: str
    status: str
    width: float
    height: float
    rotation: int = 0
    error_code: str | None = None

    @property
    def number(self) -> int:
        return self.index + 1

    @property
    def used_ocr(self) -> bool:
        return self.source in {"ocr", "hybrid"}

    def to_dict(self) -> dict[str, Any]:
        return _head("page_text") | {
            "index": self.index,
            "number": self.number,
            "text": self.text,
            "source": self.source,
            "status": self.status,
            "width": self.width,
            "height": self.height,
            "rotation": self.rotation,
            "error_code": self.error_code,
        }

    @classmethod
    def _from_engine(cls, page: Any) -> "PageText":
        return cls(
            index=int(page.page_index),
            text=page.text,
            source=_SOURCES.get(page.processing_source.value, "none"),
            status=_STATUSES.get(page.status.value, "failed"),
            width=float(page.geometry.width),
            height=float(page.geometry.height),
            rotation=int(page.geometry.rotation),
            error_code=page.failure_code,
        )


@dataclass(frozen=True)
class DocumentText:
    """Text of the selected pages, joined with blank lines, plus per-page detail."""

    text: str
    pages: tuple[PageText, ...]
    page_count: int
    filename: str

    @property
    def ocr_pages(self) -> tuple[int, ...]:
        return tuple(page.number for page in self.pages if page.used_ocr)

    @property
    def text_layer_pages(self) -> tuple[int, ...]:
        return tuple(page.number for page in self.pages if page.source == "text_layer")

    def __str__(self) -> str:
        return self.text

    def to_dict(self) -> dict[str, Any]:
        return _head("document_text") | {
            "filename": self.filename,
            "page_count": self.page_count,
            "text": self.text,
            "ocr_pages": list(self.ocr_pages),
            "text_layer_pages": list(self.text_layer_pages),
            "pages": [page.to_dict() for page in self.pages],
        }

    @classmethod
    def _from_pages(cls, pages: tuple[PageText, ...], page_count: int, filename: str) -> "DocumentText":
        return cls("\n\n".join(page.text.rstrip() for page in pages), pages, page_count, filename)


@dataclass(frozen=True)
class MarkdownResult:
    """Structured Markdown of the selected pages; ``str(result)`` is the Markdown."""

    markdown: str
    pages: tuple[int, ...]
    page_count: int
    ocr_pages: tuple[int, ...]
    warnings: tuple[str, ...] = ()

    def __str__(self) -> str:
        return self.markdown

    def to_dict(self) -> dict[str, Any]:
        return _head("markdown") | {
            "markdown": self.markdown,
            "pages": list(self.pages),
            "page_count": self.page_count,
            "ocr_pages": list(self.ocr_pages),
            "warnings": list(self.warnings),
        }


def _cell_text(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("text", "")
    return "" if value is None else str(value)


@dataclass(frozen=True)
class Table:
    """One table found by the structured layer (``page`` is 1-based)."""

    page: int
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    bbox: tuple[float, float, float, float] | None = None
    source: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return _head("table") | {
            "page": self.page,
            "headers": list(self.headers),
            "rows": [list(row) for row in self.rows],
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "source": self.source,
        }

    @classmethod
    def _from_element(cls, element: Any, page_number: int) -> "Table":
        data = element.data or {}
        box = element.bbox or (data.get("layout_bbox") if isinstance(data.get("layout_bbox"), Mapping) else None)
        bbox = None
        if box:
            bbox = (float(box["x"]), float(box["y"]), float(box["width"]), float(box["height"]))
        return cls(
            page=page_number,
            headers=tuple(_cell_text(cell) for cell in data.get("headers", ()) or ()),
            rows=tuple(tuple(_cell_text(cell) for cell in row) for row in data.get("rows", ()) or ()),
            bbox=bbox,
            source=str(element.source),
        )


@dataclass(frozen=True)
class SearchableResult:
    """A searchable PDF written to ``output`` (``pages`` are source page numbers)."""

    output: str
    pages: tuple[int, ...]
    ocr_pages: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return _head("searchable") | {
            "output": self.output,
            "pages": list(self.pages),
            "ocr_pages": list(self.ocr_pages),
        }


@dataclass(frozen=True)
class HighlightMatch:
    term: str
    page: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return _head("highlight_match") | {"term": self.term, "page": self.page, "text": self.text}


@dataclass(frozen=True)
class HighlightResult:
    """Highlights written to ``output``; terms with no match are in ``not_found``."""

    output: str
    terms: tuple[str, ...]
    matches: tuple[HighlightMatch, ...]
    not_found: tuple[str, ...]
    pages: tuple[int, ...]
    ocr_pages: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return _head("highlight") | {
            "output": self.output,
            "terms": list(self.terms),
            "matches": [match.to_dict() for match in self.matches],
            "not_found": list(self.not_found),
            "pages": list(self.pages),
            "ocr_pages": list(self.ocr_pages),
        }


@dataclass(frozen=True)
class ConversionResult:
    """What ``pd.convert`` wrote: ``format`` is md, txt, json or pdf."""

    output: str
    format: str
    pages: tuple[int, ...]
    ocr_pages: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return _head("conversion") | {
            "output": self.output,
            "format": self.format,
            "pages": list(self.pages),
            "ocr_pages": list(self.ocr_pages),
        }
