"""Canonical structured-document extraction for OCR V2.

This module is deliberately engine-neutral. Native PDF structure is retained;
scanned pages may receive conservative headings, lists, and simple aligned
tables from existing Tesseract line/token geometry. Complex semantics remain
unsupported unless an upstream structured engine provides them.
"""

from __future__ import annotations

import time
import uuid
import os
import re
import unicodedata
from abc import ABC, abstractmethod
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pymupdf as fitz

from .markdown_support import (
    BULLET_REGEX,
    LIST_BULLET_GLYPHS,
    NUMBERED_LIST_REGEX,
    OCR_BULLET_MISREADS,
    calculate_document_base_font_size,
    classify_heading_level,
    is_bold_font,
    is_italic_font,
    list_marker,
    split_inline_list_items,
)
from .native_tables import extract_table_nodes_from_pdfplumber

from .contracts import (
    PageContentClassification,
    PageGeometry,
    PageProcessingSource,
    PageResult,
    ResultCapability,
)
from .geometry import PreparedRaster, effective_raster_limit, raster_env_int, raster_policy
from .orchestration import OCRV2Worker
from .adapters.tesseract import TesseractAdapter
from .errors import check_pdf_password
from .normalization import prune_page_result
from .watermark import collect_page_marks, drop_watermark_tokens, repeated_watermark_boxes


STRUCTURED_SCHEMA_VERSION = "ocr_v2_structured_document.v1"
DEFAULT_STRUCTURED_MAX_INPUT_BYTES = 100 * 1024 * 1024
DEFAULT_STRUCTURED_MAX_OUTPUT_BYTES = 20 * 1024 * 1024
DEFAULT_STRUCTURED_MAX_PAGES = 150
DEFAULT_STRUCTURED_MAX_RASTER_PIXELS = 25_000_000
DEFAULT_STRUCTURED_PAGE_TIMEOUT_SECONDS = 120.0


def _positive_env_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return max(1, value)


def structured_max_input_bytes() -> int:
    return _positive_env_int("OCR_V2_STRUCTURED_MAX_BYTES", DEFAULT_STRUCTURED_MAX_INPUT_BYTES)


def structured_max_output_bytes() -> int:
    return _positive_env_int("OCR_V2_STRUCTURED_MAX_OUTPUT_BYTES", DEFAULT_STRUCTURED_MAX_OUTPUT_BYTES)


def structured_max_pages() -> int:
    return _positive_env_int("OCR_V2_MAX_PAGES", DEFAULT_STRUCTURED_MAX_PAGES)


def structured_max_raster_pixels() -> int:
    return effective_raster_limit(raster_env_int("OCR_V2_STRUCTURED_MAX_RASTER_PIXELS", DEFAULT_STRUCTURED_MAX_RASTER_PIXELS))


def structured_page_timeout_seconds() -> float:
    try:
        value = float(os.getenv("OCR_V2_STRUCTURED_PAGE_TIMEOUT_SECONDS", str(DEFAULT_STRUCTURED_PAGE_TIMEOUT_SECONDS)))
    except ValueError:
        return DEFAULT_STRUCTURED_PAGE_TIMEOUT_SECONDS
    return max(1.0, value)


class StructuredElementType(str, Enum):
    DOCUMENT = "DOCUMENT"
    PAGE = "PAGE"
    REGION = "REGION"
    HEADING = "HEADING"
    PARAGRAPH = "PARAGRAPH"
    TEXT_BLOCK = "TEXT_BLOCK"
    LIST = "LIST"
    LIST_ITEM = "LIST_ITEM"
    TABLE = "TABLE"
    TABLE_ROW = "TABLE_ROW"
    TABLE_CELL = "TABLE_CELL"
    FORMULA = "FORMULA"
    IMAGE = "IMAGE"
    CAPTION = "CAPTION"


@dataclass(frozen=True)
class UnnormalizedStructuredPageOutput:
    """Structured-engine output before canonical normalization."""

    page_id: str
    elements: tuple[Mapping[str, Any], ...] = ()
    coordinate_space: str = "unknown"
    provenance: str = "structured-engine"
    raw_output: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


class StructuredEngineAdapter(ABC):
    """Boundary for future structured engines such as a VLM parser."""

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        raise NotImplementedError


class TesseractStructuredAdapter(StructuredEngineAdapter):
    """Structured adapter backed by Tesseract TSV line/block output.

    It intentionally exposes text and geometry only.  Tables, formulas, and
    hierarchy are not fabricated from this adapter's plain OCR output.
    """

    def __init__(self, language: str) -> None:
        self.engine = TesseractAdapter(language)

    def describe(self) -> dict[str, Any]:
        return {
            "id": "tesseract_structured_v1",
            "source": "tesseract-tsv",
            "capabilities": ["TEXT", "LINE_GEOMETRY", "BLOCK_GEOMETRY", "READING_ORDER"],
        }

    def recognize_page(
        self,
        page_id: str,
        raster: PreparedRaster,
        page_geometry: PageGeometry,
        language: str,
        cancellation_check: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> UnnormalizedStructuredPageOutput:
        if cancellation_check:
            cancellation_check()
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("structured OCR page deadline exceeded")
        output = self.engine.recognize_page(page_id, raster)
        return UnnormalizedStructuredPageOutput(
            page_id=page_id,
            elements=tuple(item for item in output.items if item.get("kind") == "line"),
            coordinate_space=output.coordinate_space,
            provenance="tesseract_structured_v1",
            raw_output=output.raw_output,
            metadata={"language": language, "page_geometry": page_geometry},
        )

@dataclass(frozen=True)
class StructuredElement:
    element_id: str
    type: StructuredElementType
    page_index: int
    text: str = ""
    bbox: dict[str, float] | None = None
    source: str = "unknown"
    confidence: float | None = None
    level: int | None = None
    ordered: bool | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "element_id": self.element_id,
            "type": self.type.value,
            "page_index": self.page_index,
            "text": self.text,
            "source": self.source,
        }
        if self.bbox is not None:
            value["bbox"] = dict(self.bbox)
        if self.confidence is not None:
            value["confidence"] = self.confidence
        if self.level is not None:
            value["level"] = self.level
        if self.ordered is not None:
            value["ordered"] = self.ordered
        if self.data:
            value["data"] = self.data
        return value


@dataclass(frozen=True)
class StructuredPage:
    page_index: int
    page_id: str
    geometry: dict[str, Any]
    classification: str
    processing_source: str
    status: str
    elements: tuple[StructuredElement, ...]
    reading_order: tuple[str, ...]
    capabilities: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    language: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_index": self.page_index,
            "page_id": self.page_id,
            "geometry": self.geometry,
            "classification": self.classification,
            "processing_source": self.processing_source,
            "status": self.status,
            "elements": [element.to_dict() for element in self.elements],
            "reading_order": list(self.reading_order),
            "capabilities": list(self.capabilities),
            "warnings": list(self.warnings),
            "language": self.language,
        }


@dataclass(frozen=True)
class StructuredDocumentResult:
    schema_version: str
    result_id: str
    source: dict[str, Any]
    elements: tuple[StructuredElement, ...]
    pages: tuple[StructuredPage, ...]
    capabilities: tuple[str, ...]
    available_capabilities: tuple[str, ...]
    warnings: tuple[str, ...]
    validation: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "result_id": self.result_id,
            "source": self.source,
            "elements": [element.to_dict() for element in self.elements],
            "pages": [page.to_dict() for page in self.pages],
            "capabilities": list(self.capabilities),
            "available_capabilities": list(self.available_capabilities),
            "warnings": list(self.warnings),
            "validation": self.validation,
        }


def _bbox(x0: float, y0: float, x1: float, y1: float) -> dict[str, float]:
    return {"x": float(x0), "y": float(y0), "width": max(0.0, float(x1 - x0)), "height": max(0.0, float(y1 - y0))}


def _raw_bbox(value: Any) -> dict[str, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        return _bbox(float(value[0]), float(value[1]), float(value[2]), float(value[3]))
    except (TypeError, ValueError):
        return None


def _element_sort_key(element: StructuredElement) -> tuple[float, float, int, str]:
    bbox = (element.data.get("layout_bbox") if element.data else None) or element.bbox or {}
    return (float(bbox.get("y", 0.0)), float(bbox.get("x", 0.0)), element.page_index, element.element_id)


def _overlaps(a: dict[str, float] | None, b: dict[str, float] | None) -> bool:
    if not a or not b:
        return False
    ax1 = a["x"] + a["width"]
    ay1 = a["y"] + a["height"]
    bx1 = b["x"] + b["width"]
    by1 = b["y"] + b["height"]
    return not (ax1 <= b["x"] or bx1 <= a["x"] or ay1 <= b["y"] or by1 <= a["y"])


def _native_elements(page: fitz.Page, page_index: int, base_font_size: float) -> list[StructuredElement]:
    elements: list[StructuredElement] = []
    text_page = page.get_text("dict")
    for block_index, block in enumerate(text_page.get("blocks", [])):
        if block.get("type") != 0:
            continue
        raw_lines = block.get("lines", [])
        texts: list[str] = []
        max_size = 10.0
        bold = False
        italic = False
        spans_for_data: list[dict[str, Any]] = []
        layout_lines: list[dict[str, Any]] = []
        for line in raw_lines:
            line_texts: list[str] = []
            line_spans: list[dict[str, Any]] = []
            for span in line.get("spans", []):
                text = str(span.get("text", "")).strip()
                if not text:
                    continue
                texts.append(text)
                line_texts.append(text)
                size = float(span.get("size", 10.0))
                max_size = max(max_size, size)
                font = str(span.get("font", ""))
                flags = int(span.get("flags", 0))
                bold = bold or is_bold_font(flags, font)
                italic = italic or is_italic_font(flags, font)
                span_data = {"text": text, "font_size": size, "bold": is_bold_font(flags, font), "italic": is_italic_font(flags, font)}
                span_box = _raw_bbox(span.get("bbox"))
                if span_box is not None:
                    span_data["bbox"] = span_box
                spans_for_data.append(span_data)
                line_spans.append(span_data)
            line_text = " ".join(line_texts).strip()
            if line_text:
                line_box = _raw_bbox(line.get("bbox"))
                if line_box is None:
                    span_boxes = [span["bbox"] for span in line_spans if "bbox" in span]
                    line_box = _bbox_union(span_boxes) if span_boxes else None
                line_data: dict[str, Any] = {"text": line_text}
                if line_box is not None:
                    line_data["bbox"] = line_box
                    line_data["layout_bbox"] = dict(line_box)
                if line_spans:
                    line_data["spans"] = line_spans
                layout_lines.append(line_data)
        text = " ".join(texts).strip()
        if not text:
            continue
        x0, y0, x1, y1 = block["bbox"]
        box = _bbox(x0, y0, x1, y1)
        segments = _native_list_segments(layout_lines)
        if segments is not None:
            elements.extend(_native_segment_elements(segments, page_index, block_index, box, base_font_size))
            continue
        heading = classify_heading_level(max_size, base_font_size, bold, text, is_isolated=True)
        element_type = StructuredElementType.HEADING if heading else StructuredElementType.PARAGRAPH
        ordered: bool | None = None
        data: dict[str, Any] = {"spans": spans_for_data, "layout_lines": layout_lines}
        if BULLET_REGEX.match(text) or NUMBERED_LIST_REGEX.match(text):
            element_type = StructuredElementType.LIST
            ordered = bool(NUMBERED_LIST_REGEX.match(text))
            pieces = split_inline_list_items(text)
            data["items"] = [
                {"item_index": index, "text": piece, "level": 0, "marker": "1." if ordered else "-"}
                for index, piece in enumerate(pieces)
            ]
        elements.append(StructuredElement(
            element_id=f"native-{page_index}-{block_index}",
            type=element_type,
            page_index=page_index,
            text=text,
            bbox=box,
            source="pymupdf_native",
            level=heading,
            ordered=ordered,
            data=data,
        ))
    return elements


def _native_list_segments(layout_lines: Sequence[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Split one native text block into paragraph and list runs by line markers.

    Returns ``None`` when no line of the block starts with a list marker (the
    block keeps its historical single-element handling). A line without a
    marker that follows a list line continues that item when it is indented
    to the item text, and starts a new paragraph run otherwise.
    """
    markers = [list_marker(str(line.get("text", ""))) for line in layout_lines]
    if not any(markers):
        return None
    segments: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    list_left: float | None = None
    for line, marker in zip(layout_lines, markers):
        line_text = str(line.get("text", "")).strip()
        box = line.get("bbox")
        left = float(box["x"]) if isinstance(box, Mapping) else None
        if marker is not None:
            ordered, _marker, rest = marker
            if current is None or current["kind"] != "list" or current["ordered"] != ordered:
                current = {"kind": "list", "ordered": ordered, "lines": [], "items": []}
                segments.append(current)
            pieces = split_inline_list_items(line_text)
            if pieces == [line_text]:
                pieces = [rest]
            current["lines"].append(line)
            current["items"].extend(piece for piece in pieces if piece)
            list_left = left
            continue
        continues_item = (
            current is not None
            and current["kind"] == "list"
            and current["items"]
            and (left is None or list_left is None or left > list_left + 2.0)
        )
        if continues_item:
            current["lines"].append(line)
            current["items"][-1] = f"{current['items'][-1]} {line_text}".strip()
            continue
        if current is None or current["kind"] != "text":
            current = {"kind": "text", "lines": []}
            segments.append(current)
        current["lines"].append(line)
    return segments


def _native_segment_elements(
    segments: Sequence[dict[str, Any]],
    page_index: int,
    block_index: int,
    block_box: dict[str, float],
    base_font_size: float,
) -> list[StructuredElement]:
    elements: list[StructuredElement] = []
    for segment_index, segment in enumerate(segments):
        lines = segment["lines"]
        spans = [span for line in lines for span in line.get("spans", [])]
        text = " ".join(str(line.get("text", "")).strip() for line in lines).strip()
        if not text:
            continue
        line_boxes = [line["bbox"] for line in lines if isinstance(line.get("bbox"), Mapping)]
        box = dict(block_box) if len(segments) == 1 or not line_boxes else _bbox_union(line_boxes)
        element_id = f"native-{page_index}-{block_index}" + (f"-{segment_index}" if segment_index else "")
        data: dict[str, Any] = {"spans": spans, "layout_lines": list(lines)}
        if segment["kind"] == "list":
            ordered = bool(segment["ordered"])
            data["items"] = [
                {"item_index": index, "text": item, "level": 0, "marker": "1." if ordered else "-"}
                for index, item in enumerate(segment["items"])
            ]
            elements.append(StructuredElement(
                element_id=element_id,
                type=StructuredElementType.LIST,
                page_index=page_index,
                text=text,
                bbox=box,
                source="pymupdf_native",
                ordered=ordered,
                data=data,
            ))
            continue
        max_size = max([10.0] + [float(span.get("font_size", 10.0)) for span in spans])
        bold = any(bool(span.get("bold")) for span in spans)
        heading = classify_heading_level(max_size, base_font_size, bold, text, is_isolated=True)
        elements.append(StructuredElement(
            element_id=element_id,
            type=StructuredElementType.HEADING if heading else StructuredElementType.PARAGRAPH,
            page_index=page_index,
            text=text,
            bbox=box,
            source="pymupdf_native",
            level=heading,
            data=data,
        ))
    return elements


def _heading_style(element: StructuredElement) -> tuple[float, bool]:
    spans = (element.data or {}).get("spans", [])
    size = max([10.0] + [float(span.get("font_size", 10.0)) for span in spans if isinstance(span, Mapping)])
    bold = any(bool(span.get("bold")) for span in spans if isinstance(span, Mapping))
    return size, bold


def _rank_native_heading_levels(pages: Sequence[list[StructuredElement]]) -> list[list[StructuredElement]]:
    """Assign native heading levels by the rank of their style across the document.

    The existing classifier still decides whether a block is a heading. Its
    level used fixed size ratios, which flattened mixed hierarchies (24/17/13.5
    pt all became H1/H2). Distinct styles (font sizes less than 0.6 pt from the
    next larger one share a level, then bold before regular) are ranked largest first and mapped to
    consecutive levels starting at the smallest level the classifier gave.
    Documents with a single heading style keep their levels unchanged.
    """
    headings = [
        element
        for elements in pages
        for element in elements
        if element.type is StructuredElementType.HEADING and element.level
    ]
    if len(headings) < 2:
        return [list(elements) for elements in pages]
    styles = {element.element_id: _heading_style(element) for element in headings}
    cluster_of: dict[float, int] = {}
    previous: float | None = None
    cluster = 0
    for size in sorted({size for size, _ in styles.values()}, reverse=True):
        if previous is not None and previous - size > 0.6:
            cluster += 1
        cluster_of[size] = cluster
        previous = size

    def style_key(style: tuple[float, bool]) -> tuple[int, bool]:
        size, bold = style
        return cluster_of[size], not bold
    ranked = sorted({style_key(style) for style in styles.values()})
    if len(ranked) < 2:
        return [list(elements) for elements in pages]
    start = min(element.level or 1 for element in headings)
    level_for = {key: min(6, start + index) for index, key in enumerate(ranked)}
    return [
        [
            replace(element, level=level_for[style_key(styles[element.element_id])])
            if element.element_id in styles
            else element
            for element in elements
        ]
        for elements in pages
    ]


def _ocr_elements(page_result: PageResult) -> list[StructuredElement]:
    elements: list[StructuredElement] = []
    for block in page_result.blocks:
        elements.append(StructuredElement(
            element_id=f"ocr-block-{page_result.page_index}-{block.id}",
            type=StructuredElementType.TEXT_BLOCK,
            page_index=page_result.page_index,
            text=block.text,
            bbox={"x": block.bbox.x, "y": block.bbox.y, "width": block.bbox.width, "height": block.bbox.height},
            source="tesseract_ocr",
            data={
                "line_ids": list(block.line_ids),
                "line_geometry_available": True,
                "word_geometry_available": bool(page_result.tokens),
                "layout_lines": [
                    {
                        "text": line.text,
                        "bbox": {"x": line.bbox.x, "y": line.bbox.y, "width": line.bbox.width, "height": line.bbox.height},
                        "layout_bbox": {"x": line.bbox.x, "y": line.bbox.y, "width": line.bbox.width, "height": line.bbox.height},
                    }
                    for line in page_result.lines
                    if line.id in block.line_ids
                ],
            },
        ))
    if not elements and page_result.text.strip():
        elements.append(StructuredElement(
            element_id=f"ocr-text-{page_result.page_index}",
            type=StructuredElementType.TEXT_BLOCK,
            page_index=page_result.page_index,
            text=page_result.text.strip(),
            source="tesseract_ocr",
        ))
    return elements


@dataclass(frozen=True)
class _OCRLayoutLine:
    """One OCR line in a rotation-normalized layout space.

    Tesseract receives the rendered page image, while PDF text extraction uses
    the page's unrotated crop-box coordinates.  Keeping both boxes lets the
    structure heuristics reason about an upright page without changing the
    canonical source geometry stored in the result.
    """

    text: str
    source_bbox: dict[str, float]
    layout_bbox: dict[str, float]
    tokens: tuple[tuple[str, dict[str, float], dict[str, float]], ...]
    line_id: str


def _rotate_bbox_for_layout(bbox: dict[str, float], geometry: PageGeometry) -> dict[str, float]:
    """Map OCR coordinates into an upright layout space for structure analysis."""
    x, y, width, height = bbox["x"], bbox["y"], bbox["width"], bbox["height"]
    rotation = geometry.rotation % 360
    if rotation == 90:
        return {"x": y, "y": geometry.width - (x + width), "width": height, "height": width}
    if rotation == 180:
        return {
            "x": geometry.width - (x + width),
            "y": geometry.height - (y + height),
            "width": width,
            "height": height,
        }
    if rotation == 270:
        return {"x": geometry.height - (y + height), "y": x, "width": height, "height": width}
    return dict(bbox)


def _bbox_union(boxes: Sequence[dict[str, float]]) -> dict[str, float]:
    if not boxes:
        return {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0}
    x0 = min(box["x"] for box in boxes)
    y0 = min(box["y"] for box in boxes)
    x1 = max(box["x"] + box["width"] for box in boxes)
    y1 = max(box["y"] + box["height"] for box in boxes)
    return {"x": x0, "y": y0, "width": max(0.0, x1 - x0), "height": max(0.0, y1 - y0)}


def _ocr_layout_lines(page_result: PageResult) -> list[_OCRLayoutLine]:
    token_map = page_result.tokens_by_id
    lines: list[_OCRLayoutLine] = []
    for line in page_result.lines:
        text = line.text.strip()
        if not text:
            continue
        source_bbox = {"x": line.bbox.x, "y": line.bbox.y, "width": line.bbox.width, "height": line.bbox.height}
        token_values: list[tuple[str, dict[str, float], dict[str, float]]] = []
        for token_id in line.token_ids:
            token = token_map.get(token_id)
            if token is None or not token.text.strip():
                continue
            token_source_bbox = {"x": token.bbox.x, "y": token.bbox.y, "width": token.bbox.width, "height": token.bbox.height}
            token_values.append((token.text.strip(), token_source_bbox, _rotate_bbox_for_layout(token_source_bbox, page_result.geometry)))
        token_values.sort(key=lambda value: (value[2]["x"], value[2]["y"]))
        lines.append(_OCRLayoutLine(text, source_bbox, _rotate_bbox_for_layout(source_bbox, page_result.geometry), tuple(token_values), line.id))
    return sorted(lines, key=lambda line: (line.layout_bbox["y"], line.layout_bbox["x"]))


def _layout_dimensions(page_result: PageResult) -> tuple[float, float]:
    if page_result.geometry.rotation % 360 in {90, 270}:
        return page_result.geometry.height, page_result.geometry.width
    return page_result.geometry.width, page_result.geometry.height


def _line_gap(previous: _OCRLayoutLine, current: _OCRLayoutLine) -> float:
    return max(0.0, current.layout_bbox["y"] - (previous.layout_bbox["y"] + previous.layout_bbox["height"]))


def _line_content_bbox(line: _OCRLayoutLine) -> dict[str, float]:
    """Use token extent when OCR line boxes are coarse block-width rectangles."""
    if line.tokens:
        return _bbox_union([token[2] for token in line.tokens])
    return line.layout_bbox


def _median_line_height(lines: Sequence[_OCRLayoutLine]) -> float:
    heights = sorted(line.layout_bbox["height"] for line in lines if line.layout_bbox["height"] > 0)
    if not heights:
        return 8.0
    middle = len(heights) // 2
    return heights[middle] if len(heights) % 2 else (heights[middle - 1] + heights[middle]) / 2.0


def _is_linguistic_line(text: str) -> bool:
    letters = sum(character.isalpha() for character in text)
    visible = sum(not character.isspace() for character in text)
    return letters >= 5 and visible > 0 and (letters / visible) >= 0.55


# A heading is one run of words. A gap between two consecutive words wider than
# 3x the line height is a column gap (a table row or a form line laid out in
# columns), not word spacing, so such a line is never an OCR heading. On a
# 13-page scanned form, 19 of 50 case-based and 18 of 54 size-based heading
# candidates were rows like these (largest gaps 3.1x-22.1x the line height);
# the candidates kept had gaps of at most 2.6x.
OCR_HEADING_MAX_WORD_GAP = 3.0


def _has_column_gap(line: _OCRLayoutLine) -> bool:
    if len(line.tokens) < 2:
        return False
    height = max(1.0, line.layout_bbox["height"])
    boxes = sorted((token[2] for token in line.tokens), key=lambda box: box["x"])
    widest = max(right["x"] - (left["x"] + left["width"]) for left, right in zip(boxes, boxes[1:]))
    return widest > OCR_HEADING_MAX_WORD_GAP * height


def _ocr_heading_level(line: _OCRLayoutLine, index: int, lines: Sequence[_OCRLayoutLine], page_width: float, page_height: float, median_height: float) -> int | None:
    text = line.text.strip()
    if not _is_linguistic_line(text) or len(text) > 100 or len(text.split()) > 12:
        return None
    if _has_column_gap(line):
        return None
    if text.endswith((".", ",", ";", ":", "?", "!")) or ":" in text:
        return None
    if line.layout_bbox["y"] > page_height * 0.92:
        return None

    letters = [character for character in text if character.isalpha()]
    upper_ratio = sum(character.isupper() for character in letters) / max(1, len(letters))
    words = [word for word in re.findall(r"[^\W\d_]+", text, flags=re.UNICODE) if word]
    word_count = len(text.split())
    title_case_words = sum(word[0].isupper() for word in words if word)
    title_like = len(words) >= 2 and title_case_words / len(words) >= 0.60
    content_bbox = _line_content_bbox(line)
    centered = abs((content_bbox["x"] + content_bbox["width"] / 2.0) - page_width / 2.0) <= page_width * 0.16
    previous_gap = _line_gap(lines[index - 1], line) if index else float("inf")
    next_gap = _line_gap(line, lines[index + 1]) if index + 1 < len(lines) else float("inf")
    isolated = max(previous_gap, next_gap) >= median_height * 1.15

    if upper_ratio >= 0.78 and ((centered and word_count <= 6) or (isolated and word_count <= 4)):
        return 1 if centered and len(text) <= 70 else 2
    title_connectors = {"a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "the", "to"}
    title_case_only = all(
        word.lower() in title_connectors or (word[0].isupper() and (len(word) == 1 or word[1:].islower()))
        for word in words
    )
    if title_like and title_case_only and centered and isolated and not any(character.isdigit() for character in text) and content_bbox["width"] <= page_width * 0.45:
        return 2
    return None


def _is_list_line(text: str) -> tuple[bool, bool, str]:
    clean = text.strip()
    if "|" in clean:
        return False, False, clean
    if BULLET_REGEX.match(clean):
        return True, False, BULLET_REGEX.sub("", clean, count=1).strip()
    if NUMBERED_LIST_REGEX.match(clean):
        return True, True, NUMBERED_LIST_REGEX.sub("", clean, count=1).strip()
    marker = list_marker(clean, ocr=True)
    if marker is not None:
        # Tesseract often reads a "•" bullet as "¢", "«" or "°".
        return True, marker[0], marker[2]
    return False, False, clean


_OCR_MISREAD_RUN = re.compile(rf"(^|\s)[{OCR_BULLET_MISREADS}](?=\s)")


def _ocr_list_items(line_text: str, stripped: str) -> list[str]:
    """Items of one OCR list line: split merged "• A • B" / "1. A 2. B" runs."""
    clean = line_text.strip()
    if clean[:1] in OCR_BULLET_MISREADS:
        clean = _OCR_MISREAD_RUN.sub(lambda match: match.group(1) + "\u2022", clean)
    pieces = split_inline_list_items(clean)
    return pieces if pieces != [clean] else [stripped]


# Share of the font size covered by a word's ink box, by letter classes
# (Helvetica-like proportions): ascenders/capitals plus descenders, ascenders
# or capitals only, descenders only, x-height only.
_ASCENDER_CHARACTERS = frozenset("bdfhijklt0123456789")
_DESCENDER_CHARACTERS = frozenset("gjpqy")


def _ocr_token_font_size(text: str, height: float) -> float | None:
    """Estimate a word's font size (in layout units) from its OCR box height."""
    characters = [character for character in text if character.isalnum()]
    if len(characters) < 2 or height <= 0:
        return None
    ascender = any(character in _ASCENDER_CHARACTERS or character.isupper() for character in characters)
    descender = any(character in _DESCENDER_CHARACTERS for character in characters)
    share = 0.93 if ascender and descender else 0.72 if ascender else 0.73 if descender else 0.52
    return height / share


def _ocr_line_font_size(line: _OCRLayoutLine) -> float | None:
    sizes = [size for token in line.tokens if (size := _ocr_token_font_size(token[0], token[2]["height"])) is not None]
    return _median_ocr_value(sizes) if sizes else None


def _ocr_line_confidences(page_result: PageResult) -> dict[str, float]:
    """Mean word confidence per OCR line on a 0-100 scale (lines without any omitted)."""
    tokens = page_result.tokens_by_id
    result: dict[str, float] = {}
    for line in page_result.lines:
        values = []
        for token_id in line.token_ids:
            confidence = getattr(tokens.get(token_id), "confidence", None)
            if confidence is None:
                continue
            value = float(confidence.raw_value)
            values.append(value * 100.0 if str(confidence.scale) == "0_1" else value)
        if values:
            result[line.id] = sum(values) / len(values)
    return result


# OCR lines that are noise, not text: a mean word confidence under 45 and
# either mostly non-letters or at most 3 visible characters (specks, ruling
# fragments, logo shards). A line of mostly letters longer than that, such as
# handwriting, is kept whatever its confidence, and a short line (a list
# number, a bullet, a page number) recognised at 45 or above stays. Letters
# include combining marks, so Sinhala and Tamil vowel signs count as letters.
OCR_JUNK_MAX_CONFIDENCE = 45.0
OCR_JUNK_MIN_LETTER_SHARE = 0.5
OCR_JUNK_MAX_VISIBLE_CHARACTERS = 3


def _junk_ocr_line_ids(page_result: PageResult) -> set[str]:
    confidences = _ocr_line_confidences(page_result)
    junk: set[str] = set()
    for line in page_result.lines:
        confidence = confidences.get(line.id)
        if confidence is None or confidence >= OCR_JUNK_MAX_CONFIDENCE:
            continue
        visible = [character for character in line.text if not character.isspace() and unicodedata.category(character) != "Cf"]
        if not visible:
            continue
        letters = sum(unicodedata.category(character)[0] in "LM" for character in visible)
        if letters / len(visible) < OCR_JUNK_MIN_LETTER_SHARE or len(visible) <= OCR_JUNK_MAX_VISIBLE_CHARACTERS:
            junk.add(line.id)
    return junk


# Size-based OCR headings need confidently recognised words: large glyphs of a
# script the OCR language does not cover come back as low-confidence noise.
OCR_HEADING_MIN_CONFIDENCE = 70.0


def _ocr_size_heading_levels(
    lines: Sequence[_OCRLayoutLine],
    excluded: set[str],
    page_height: float,
    confidences: Mapping[str, float] | None = None,
) -> dict[str, int]:
    """Heading levels from estimated font size, ranked within the page.

    A line is a candidate when its estimated font size is at least 1.2x the
    page's body size (median over lines with three or more words), it reads as
    a short title (linguistic, at most 12 words, no closing punctuation, not a
    list item, no word gap wider than ``OCR_HEADING_MAX_WORD_GAP`` line
    heights), its words were recognised with a mean confidence of at least
    ``OCR_HEADING_MIN_CONFIDENCE`` (when the engine reports confidences) and it
    is not part of a recovered table or the footer band.
    Candidate sizes are clustered (a new cluster below 85% of the previous
    one) and the largest cluster becomes level 1.
    """
    sizes = {line.line_id: _ocr_line_font_size(line) for line in lines}
    body = [size for line in lines if line.line_id not in excluded and len(line.tokens) >= 3 and (size := sizes[line.line_id])]
    if len(body) < 3:
        return {}
    body_size = _median_ocr_value(body)
    candidates: dict[str, float] = {}
    for line in lines:
        size = sizes[line.line_id]
        text = line.text.strip()
        if size is None or line.line_id in excluded or size < body_size * 1.2:
            continue
        if not _is_linguistic_line(text) or len(text) > 100 or len(text.split()) > 12:
            continue
        if text.endswith((".", ",", ";", ":")) or _is_list_line(text)[0] or "|" in text:
            continue
        if line.layout_bbox["y"] > page_height * 0.92 or _has_column_gap(line):
            continue
        confidence = (confidences or {}).get(line.line_id)
        if confidence is not None and confidence < OCR_HEADING_MIN_CONFIDENCE:
            continue
        candidates[line.line_id] = size
    # Cluster by the gap to the next larger size (below 88% starts a new level).
    rank_of: dict[float, int] = {}
    previous: float | None = None
    rank = 0
    for size in sorted(set(candidates.values()), reverse=True):
        if previous is not None and size < previous * 0.88:
            rank += 1
        rank_of[size] = rank
        previous = size
    return {line_id: min(6, rank_of[size] + 1) for line_id, size in candidates.items()}


def _normalized_heading_text(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.lower(), flags=re.UNICODE))


def _table_header_groups(line: _OCRLayoutLine) -> list[dict[str, Any]]:
    if len(line.tokens) < 3:
        return []
    sorted_tokens = list(line.tokens)
    span = max(1.0, line.layout_bbox["width"])
    break_gap = max(18.0, span * 0.05)
    groups: list[list[tuple[str, dict[str, float], dict[str, float]]]] = [[]]
    previous_right: float | None = None
    for token in sorted_tokens:
        token_left = token[2]["x"]
        if previous_right is not None and token_left - previous_right > break_gap:
            groups.append([])
        groups[-1].append(token)
        previous_right = max(previous_right or token[2]["x"], token[2]["x"] + token[2]["width"])
    if len(groups) < 3:
        return []
    return [{"text": " ".join(token[0] for token in group), "bbox": _bbox_union([token[1] for token in group]), "rowspan": 1, "colspan": 1} for group in groups]


def _simple_ocr_table(lines: Sequence[_OCRLayoutLine], page_result: PageResult, median_height: float) -> tuple[StructuredElement | None, set[str]]:
    """Recover only repeated, four-ish-column OCR rows with stable geometry."""
    row_candidates: list[_OCRLayoutLine] = []
    for line in lines:
        if len(line.tokens) < 3:
            continue
        # A column-header line can look like a short numbered row because
        # abbreviations such as "NO" are two characters long.  Keep headers
        # for the explicit header pass below, but never use them as data rows.
        alpha_values = [character for token in line.tokens for character in token[0] if character.isalpha()]
        header_like = (
            len(line.tokens) >= 3
            and not any(character.isdigit() for token in line.tokens for character in token[0])
            and bool(alpha_values)
            and sum(character.isupper() for character in alpha_values) / len(alpha_values) >= 0.75
        )
        if header_like:
            continue
        first = re.sub(r"[^\w]", "", line.tokens[0][0], flags=re.UNICODE)
        has_row_number = bool(re.search(r"\d", first)) or len(first) <= 2
        numeric_middle = [token for token in line.tokens[1:] if re.search(r"\d", token[0]) and token[2]["x"] > line.layout_bbox["x"] + line.layout_bbox["width"] * 0.58]
        tail = line.tokens[-1][0]
        has_status_tail = sum(character.isalpha() for character in tail) >= 4
        if has_row_number and (numeric_middle or has_status_tail or (len(line.tokens) >= 3 and any(character.isalpha() for token in line.tokens[1:] for character in token[0]))):
            row_candidates.append(line)
    if len(row_candidates) < 4:
        return None, set()
    row_candidates = sorted(row_candidates, key=lambda line: line.layout_bbox["y"])
    runs: list[list[_OCRLayoutLine]] = [[]]
    for line in row_candidates:
        if runs[-1] and line.layout_bbox["y"] - runs[-1][-1].layout_bbox["y"] > median_height * 3.0:
            runs.append([])
        runs[-1].append(line)
    row_candidates = max(runs, key=len)
    if len(row_candidates) < 4:
        return None, set()
    status_rows = sum(sum(character.isalpha() for character in line.tokens[-1][0]) >= 4 for line in row_candidates)
    if status_rows < 3:
        return None, set()

    first_row = row_candidates[0]
    preceding = [line for line in lines if line.layout_bbox["y"] < first_row.layout_bbox["y"] and first_row.layout_bbox["y"] - line.layout_bbox["y"] <= median_height * 3.0]
    header = max(preceding, key=lambda line: line.layout_bbox["y"], default=None)
    headers = _table_header_groups(header) if header else []
    if len(headers) < 3:
        return None, set()

    table_lines = [line for line in lines if first_row.layout_bbox["y"] - line.layout_bbox["y"] <= median_height * 3.0 and line.layout_bbox["y"] <= row_candidates[-1].layout_bbox["y"] + median_height * 1.5]
    table_left = min(line.layout_bbox["x"] for line in row_candidates)
    table_right = max(line.layout_bbox["x"] + line.layout_bbox["width"] for line in row_candidates)
    table_keys = {line.line_id for line in table_lines if line.layout_bbox["x"] <= table_right and line.layout_bbox["x"] + line.layout_bbox["width"] >= table_left}
    table_keys.update(line.line_id for line in row_candidates)

    def row_cells(line: _OCRLayoutLine) -> list[dict[str, Any]]:
        tokens = list(line.tokens)
        credits_index = max((index for index, token in enumerate(tokens[1:], start=1) if re.search(r"\d", token[0]) and token[2]["x"] > table_left + (table_right - table_left) * 0.58), default=-1)
        has_status_tail = sum(character.isalpha() for character in tokens[-1][0]) >= 4
        if credits_index <= 1:
            if has_status_tail:
                credits_index = len(tokens) - 1
                status_index = credits_index
            else:
                credits_index = len(tokens)
                status_index = credits_index
        else:
            status_index = credits_index + 1
        cells = [tokens[0:1], tokens[1:credits_index], tokens[credits_index:status_index], tokens[status_index:]]
        result: list[dict[str, Any]] = []
        for cell in cells:
            if not cell:
                result.append({"text": "", "bbox": None, "rowspan": 1, "colspan": 1})
            else:
                result.append({"text": " ".join(token[0] for token in cell), "bbox": _bbox_union([token[1] for token in cell]), "rowspan": 1, "colspan": 1})
        return result

    rows = [row_cells(line) for line in row_candidates]
    if any(len(row) != 4 or not row[1]["text"] for row in rows):
        return None, set()
    original_boxes = [line.source_bbox for line in table_lines]
    layout_boxes = [line.layout_bbox for line in table_lines]
    table = StructuredElement(
        element_id=f"ocr-table-{page_result.page_index}-0",
        type=StructuredElementType.TABLE,
        page_index=page_result.page_index,
        text="\n".join(" | ".join(cell["text"] for cell in row) for row in rows),
        bbox=_bbox_union(original_boxes),
        source="tesseract_ocr_structure",
        confidence=0.78,
        data={"headers": headers, "rows": rows, "row_count": len(rows), "column_count": 4, "reconstruction": "simple-aligned-ocr-table-v1", "layout_bbox": _bbox_union(layout_boxes)},
    )
    return table, table_keys


def _ocr_token_center(token: tuple[str, dict[str, float], dict[str, float]]) -> float:
    box = token[2]
    return box["x"] + box["width"] / 2.0


def _ocr_token_has_digit(token: tuple[str, dict[str, float], dict[str, float]]) -> bool:
    return bool(re.search(r"\d", token[0]))


def _assign_ocr_row_to_columns(
    line: _OCRLayoutLine,
    anchors: Sequence[float],
    tolerance: float,
) -> list[list[tuple[str, dict[str, float], dict[str, float]]]] | None:
    cells: list[list[tuple[str, dict[str, float], dict[str, float]]]] = [[] for _ in anchors]
    for token in line.tokens:
        center = _ocr_token_center(token)
        column = min(range(len(anchors)), key=lambda index: abs(center - anchors[index]))
        if abs(center - anchors[column]) > tolerance:
            return None
        cells[column].append(token)
    return cells


def _ocr_table_cells(
    cells: Sequence[Sequence[tuple[str, dict[str, float], dict[str, float]]]],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for tokens in cells:
        if not tokens:
            result.append({"text": "", "bbox": None, "rowspan": 1, "colspan": 1})
        else:
            result.append({
                "text": " ".join(token[0] for token in tokens),
                "bbox": _bbox_union([token[1] for token in tokens]),
                "rowspan": 1,
                "colspan": 1,
            })
    return result


def _median_ocr_value(values: Sequence[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _body_anchored_ocr_rows(
    header: _OCRLayoutLine,
    following_lines: Sequence[_OCRLayoutLine],
    median_height: float,
) -> tuple[list[tuple[_OCRLayoutLine, list[list[tuple[str, dict[str, float], dict[str, float]]]]]], list[float]] | None:
    """Infer column regions from repeated body rows, not header token centers."""
    column_count = len(header.tokens)
    if column_count < 3:
        return None

    body_lines: list[_OCRLayoutLine] = []
    previous = header
    for line in following_lines:
        step = line.layout_bbox["y"] - previous.layout_bbox["y"]
        if step <= 0 or step > median_height * 6.0 or len(line.tokens) != column_count:
            break
        body_lines.append(line)
        previous = line
    if not body_lines:
        return None

    anchors = [
        _median_ocr_value([_ocr_token_center(line.tokens[column]) for line in body_lines])
        for column in range(column_count)
    ]
    if any(right <= left for left, right in zip(anchors, anchors[1:])):
        return None
    boundaries = [(left + right) / 2.0 for left, right in zip(anchors, anchors[1:])]

    rows: list[tuple[_OCRLayoutLine, list[list[tuple[str, dict[str, float], dict[str, float]]]]]] = []
    for line in body_lines:
        centers = [_ocr_token_center(token) for token in line.tokens]
        if any(right <= left for left, right in zip(centers, centers[1:])):
            break
        if any(
            centers[column] >= boundary or centers[column + 1] <= boundary
            for column, boundary in enumerate(boundaries)
        ):
            break
        rows.append((line, [[token] for token in line.tokens]))
    if not rows:
        return None
    return rows, anchors


def _aligned_numeric_ocr_table(
    lines: Sequence[_OCRLayoutLine],
    page_result: PageResult,
    median_height: float,
) -> tuple[StructuredElement | None, set[str]]:
    """Recover a conservative table from repeated, aligned numeric OCR rows.

    This is intentionally separate from the historical four-column/status
    heuristic.  It needs a header, at least three subsequent rows, stable
    column anchors, and numeric content in most rows so ordinary prose is not
    promoted to a table merely because it has multiple OCR tokens.
    """
    best: tuple[tuple[int, int, int], _OCRLayoutLine, list[tuple[_OCRLayoutLine, list[list[tuple[str, dict[str, float], dict[str, float]]]]]], list[float]] | None = None
    for header_index, header in enumerate(lines):
        if len(header.tokens) < 3 or not any(character.isalpha() for token in header.tokens for character in token[0]):
            continue
        body_model = _body_anchored_ocr_rows(header, lines[header_index + 1:], median_height)
        if body_model is not None:
            data_rows, anchors = body_model
        else:
            anchors = [_ocr_token_center(token) for token in header.tokens]
            gaps = [right - left for left, right in zip(anchors, anchors[1:])]
            if not gaps or min(gaps) <= 0:
                continue
            tolerance = max(12.0, min(gaps) * 0.30)
            data_rows = []
            previous = header
            for line in lines[header_index + 1:]:
                step = line.layout_bbox["y"] - previous.layout_bbox["y"]
                if step <= 0 or step > median_height * 6.0:
                    break
                cells = _assign_ocr_row_to_columns(line, anchors, tolerance)
                if cells is None:
                    break
                coverage = sum(bool(cell) for cell in cells)
                minimum_coverage = max(3, (len(anchors) * 4 + 4) // 5)
                if len(line.tokens) < max(3, (len(anchors) * 3) // 5) or coverage < minimum_coverage:
                    break
                data_rows.append((line, cells))
                previous = line
        if len(data_rows) < 3:
            continue

        numeric_rows = sum(sum(_ocr_token_has_digit(token) for token in line.tokens) >= 2 for line, _ in data_rows)
        if numeric_rows < max(2, (len(data_rows) + 1) // 2):
            continue
        row_pitches = [
            current.layout_bbox["y"] - previous.layout_bbox["y"]
            for (previous, _), (current, _) in zip(data_rows, data_rows[1:])
        ]
        if row_pitches:
            pitch = sorted(row_pitches)[len(row_pitches) // 2]
            if any(value < pitch * 0.55 or value > pitch * 1.80 for value in row_pitches):
                continue

        header_left = min(_ocr_token_center(token) for token in header.tokens)
        header_right = max(_ocr_token_center(token) for token in header.tokens)
        data_left = min(line.layout_bbox["x"] for line, _ in data_rows)
        data_right = max(line.layout_bbox["x"] + line.layout_bbox["width"] for line, _ in data_rows)
        if min(header_right, data_right) <= max(header_left, data_left):
            continue
        score = (len(data_rows), len(anchors), numeric_rows)
        if best is None or score > best[0]:
            best = (score, header, data_rows, anchors)

    if best is None:
        return None, set()
    _, header, data_rows, anchors = best
    header_cells = _ocr_table_cells([[(token)] for token in header.tokens])
    rows = [_ocr_table_cells(cells) for _, cells in data_rows]
    table_lines = [header, *(line for line, _ in data_rows)]
    table = StructuredElement(
        element_id=f"ocr-table-{page_result.page_index}-0",
        type=StructuredElementType.TABLE,
        page_index=page_result.page_index,
        text="\n".join(
            [" | ".join(cell["text"] for cell in header_cells)]
            + [" | ".join(cell["text"] for cell in row) for row in rows]
        ),
        bbox=_bbox_union([line.source_bbox for line in table_lines]),
        source="tesseract_ocr_structure",
        confidence=None,
        data={
            "headers": header_cells,
            "rows": rows,
            "row_count": len(rows),
            "column_count": len(anchors),
            "reconstruction": "aligned-numeric-ocr-table-v1",
            "layout_bbox": _bbox_union([line.layout_bbox for line in table_lines]),
        },
    )
    return table, {line.line_id for line in table_lines}


# A detected ruled grid becomes a table only when its OCR text fills at least
# two rows and two columns; otherwise (blank forms, boxed text) it stays text.
RULED_TABLE_MIN_FILLED_ROWS = 2
RULED_TABLE_MIN_FILLED_COLUMNS = 2
# A cell holding more than 40 OCR tokens is a paragraph in a box, not a table
# value: such a grid stays text. On a 13-page scanned form set, table cells
# held at most 27 tokens and the one bordered prose box held 168.
RULED_TABLE_MAX_CELL_TOKENS = 40
# OCR reads a vertical rule as a one-glyph token such as "|" or "l". Such a
# token whose centre is within 0.6% of the page width of a vertical grid edge
# is a rule, not cell text: it is dropped with the table's lines.
RULED_TABLE_RULE_GLYPHS = frozenset("|!lI[]")
RULED_TABLE_RULE_DISTANCE = 0.006


def _ruled_ocr_tables(
    lines: Sequence[_OCRLayoutLine],
    page_result: PageResult,
    blocked_boxes: Sequence[dict[str, float]],
    stats: dict[str, int],
) -> tuple[list[StructuredElement], set[str], dict[str, _OCRLayoutLine]]:
    """Tables from the ruled grids table-aware OCR found on the page raster.

    Each OCR token goes to the cell that contains its centre (mapped into the
    grid's deskewed pixel frame). The first grid row is the header row. A grid
    that overlaps an already recognised OCR table (``blocked_boxes``) is left
    alone, so the existing table keeps precedence. Returns the tables, the ids
    of lines wholly inside them, and replacement lines for lines only partly
    inside (their remaining tokens stay in the text flow).
    """
    detection = page_result.ruled_tables
    grids = tuple(getattr(detection, "grids", ()) or ())
    geometry = page_result.geometry
    if (
        not grids
        or geometry.rotation % 360
        or not geometry.pixel_width
        or not geometry.pixel_height
        or not geometry.width
        or not geometry.height
    ):
        return [], set(), {}
    scale_x = geometry.pixel_width / geometry.width
    scale_y = geometry.pixel_height / geometry.height

    def box_in_points(box: tuple[int, int, int, int]) -> dict[str, float]:
        x0, y0, x1, y1 = box
        corners = [detection.to_image_frame(x, y) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
        left = max(0.0, min(x for x, _ in corners) / scale_x)
        top = max(0.0, min(y for _, y in corners) / scale_y)
        right = min(geometry.width, max(x for x, _ in corners) / scale_x)
        bottom = min(geometry.height, max(y for _, y in corners) / scale_y)
        return _bbox(left, top, max(left, right), max(top, bottom))

    candidates = []
    for grid in grids:
        grid_box = box_in_points(grid.bbox)
        if any(_overlaps(grid_box, blocked) for blocked in blocked_boxes):
            stats["superseded"] = stats.get("superseded", 0) + 1
            continue
        candidates.append((grid, grid_box))
    if not candidates:
        return [], set(), {}

    # (row, column) -> the cell covering that grid position, for an O(log n)
    # lookup instead of scanning every cell per token. Cells partition the
    # grid and their boxes lie on the grid edges, so the indexed cell is the
    # one the linear scan finds; the scan remains the fallback.
    cell_index: list[dict[tuple[int, int], Any] | None] = []
    for grid, _ in candidates:
        rows, columns = grid.row_edges, grid.column_edges
        if any(b < a for a, b in zip(rows, rows[1:])) or any(b < a for a, b in zip(columns, columns[1:])):
            cell_index.append(None)
            continue
        positions: dict[tuple[int, int], Any] = {}
        for cell in grid.cells:
            for row in range(cell.row, cell.row + cell.row_span):
                for column in range(cell.column, cell.column + cell.column_span):
                    positions.setdefault((row, column), cell)
        cell_index.append(positions)

    def cell_containing(candidate_index: int, grid: Any, grid_x: float, grid_y: float) -> Any:
        positions = cell_index[candidate_index]
        if positions is not None:
            cell = positions.get((bisect_right(grid.row_edges, grid_y) - 1, bisect_right(grid.column_edges, grid_x) - 1))
            if cell is not None:
                cx0, cy0, cx1, cy1 = cell.bbox
                if cx0 <= grid_x < cx1 and cy0 <= grid_y < cy1:
                    return cell
        for cell in grid.cells:
            cx0, cy0, cx1, cy1 = cell.bbox
            if cx0 <= grid_x < cx1 and cy0 <= grid_y < cy1:
                return cell
        return None

    rule_distance = RULED_TABLE_RULE_DISTANCE * geometry.pixel_width
    # (candidate index, row, column) -> [(line order, x, line index, token index)]
    placed: dict[tuple[int, int, int], list[tuple[int, float, int, int]]] = {}
    # candidate index -> [(line index, token index)] of rule glyphs on a vertical edge
    rule_tokens: dict[int, list[tuple[int, int]]] = {}
    for line_index, line in enumerate(lines):
        for token_index, token in enumerate(line.tokens):
            box = token[1]
            grid_x, grid_y = detection.to_grid_frame(
                (box["x"] + box["width"] / 2.0) * scale_x,
                (box["y"] + box["height"] / 2.0) * scale_y,
            )
            for candidate_index, (grid, _) in enumerate(candidates):
                x0, y0, x1, y1 = grid.bbox
                if not (x0 - rule_distance <= grid_x < x1 + rule_distance and y0 <= grid_y < y1):
                    continue
                if token[0] in RULED_TABLE_RULE_GLYPHS and any(abs(grid_x - edge) <= rule_distance for edge in grid.column_edges):
                    rule_tokens.setdefault(candidate_index, []).append((line_index, token_index))
                    break
                if not (x0 <= grid_x < x1):
                    break
                cell = cell_containing(candidate_index, grid, grid_x, grid_y)
                if cell is not None:
                    placed.setdefault((candidate_index, cell.row, cell.column), []).append(
                        (line_index, box["x"], line_index, token_index)
                    )
                break

    tables: list[StructuredElement] = []
    consumed: dict[int, set[int]] = {}
    for candidate_index, (grid, grid_box) in enumerate(candidates):
        lattice: list[list[dict[str, Any]]] = [
            [{"text": "", "bbox": None, "rowspan": 1, "colspan": 1} for _ in range(grid.column_count)]
            for _ in range(grid.row_count)
        ]
        filled_rows: set[int] = set()
        filled_columns: set[int] = set()
        used: list[tuple[int, int]] = []
        for cell in grid.cells:
            members = sorted(placed.get((candidate_index, cell.row, cell.column), ()))
            tokens = [lines[line_index].tokens[token_index] for _, _, line_index, token_index in members]
            text = " ".join(token[0] for token in tokens)
            lattice[cell.row][cell.column] = {
                "text": text,
                "bbox": _bbox_union([token[1] for token in tokens]) if tokens else None,
                "rowspan": cell.row_span,
                "colspan": cell.column_span,
                "cell_bbox": box_in_points(cell.bbox),
            }
            for row in range(cell.row, cell.row + cell.row_span):
                for column in range(cell.column, cell.column + cell.column_span):
                    if (row, column) != (cell.row, cell.column):
                        lattice[row][column] = {"text": "", "bbox": None, "rowspan": 1, "colspan": 1, "spanned": True}
            if text:
                filled_rows.add(cell.row)
                filled_columns.add(cell.column)
                used.extend((line_index, token_index) for _, _, line_index, token_index in members)
        largest_cell = max((len(cell["text"].split()) for row in lattice for cell in row), default=0)
        if (
            len(filled_rows) < RULED_TABLE_MIN_FILLED_ROWS
            or len(filled_columns) < RULED_TABLE_MIN_FILLED_COLUMNS
            or largest_cell > RULED_TABLE_MAX_CELL_TOKENS
        ):
            stats["left_as_text"] = stats.get("left_as_text", 0) + 1
            continue
        for line_index, token_index in (*used, *rule_tokens.get(candidate_index, ())):
            consumed.setdefault(line_index, set()).add(token_index)
        stats["rule_glyphs_dropped"] = stats.get("rule_glyphs_dropped", 0) + len(rule_tokens.get(candidate_index, ()))
        headers, rows = lattice[0], lattice[1:]
        tables.append(StructuredElement(
            element_id=f"ocr-ruled-table-{page_result.page_index}-{len(tables)}",
            type=StructuredElementType.TABLE,
            page_index=page_result.page_index,
            text="\n".join(" | ".join(cell["text"] for cell in row) for row in lattice),
            bbox=grid_box,
            source="tesseract_ocr_structure",
            confidence=None,
            data={
                "headers": headers,
                "rows": rows,
                "row_count": len(rows),
                "column_count": grid.column_count,
                "reconstruction": "ruled-grid-ocr-table-v1",
                "layout_bbox": dict(grid_box),
                "skew_degrees": detection.skew_degrees,
            },
        ))
    stats["recognized"] = stats.get("recognized", 0) + len(tables)

    inside: set[str] = set()
    reduced: dict[str, _OCRLayoutLine] = {}
    for line_index, token_indices in consumed.items():
        line = lines[line_index]
        if len(token_indices) == len(line.tokens):
            inside.add(line.line_id)
            continue
        kept = tuple(token for index, token in enumerate(line.tokens) if index not in token_indices)
        reduced[line.line_id] = _OCRLayoutLine(
            " ".join(token[0] for token in kept),
            _bbox_union([token[1] for token in kept]),
            _bbox_union([token[2] for token in kept]),
            kept,
            line.line_id,
        )
    return tables, inside, reduced


def _ocr_structured_elements(
    page_result: PageResult,
    *,
    enable_scanned_table_recognition: bool = False,
    enable_legacy_table_reconstruction: bool = True,
    native_heading_levels: Mapping[str, int] | None = None,
    enable_ruled_tables: bool = False,
    ruled_table_stats: dict[str, int] | None = None,
) -> list[StructuredElement]:
    """Structure one OCR page.

    ``native_heading_levels`` (normalized heading text -> level) is given for
    MIXED pages: their OCR lines become sized headings only when they repeat a
    heading of the page's native text layer, because size estimates there would
    mostly promote text inside embedded pictures. Scanned pages estimate
    heading levels from the OCR box heights instead.

    ``enable_ruled_tables`` adds tables for the ruled grids found on the page
    raster (``page_result.ruled_tables``); counts go to ``ruled_table_stats``.
    """
    lines = _ocr_layout_lines(page_result)
    if not lines:
        return _ocr_elements(page_result)
    page_width, page_height = _layout_dimensions(page_result)
    median_height = _median_line_height(lines)
    table = None
    table_line_ids: set[str] = set()
    if enable_scanned_table_recognition:
        table, table_line_ids = _aligned_numeric_ocr_table(lines, page_result, median_height)
    if table is None and enable_legacy_table_reconstruction:
        table, table_line_ids = _simple_ocr_table(lines, page_result, median_height)
    ruled_tables: list[StructuredElement] = []
    if enable_scanned_table_recognition and enable_ruled_tables and page_result.ruled_tables is not None:
        stats = ruled_table_stats if ruled_table_stats is not None else {}
        # Work caps or an error in the detector: counts only, never content.
        limits = getattr(page_result.ruled_tables, "limits", ()) or ()
        if limits:
            stats["limited"] = stats.get("limited", 0) + len(limits)
        attempt: dict[str, int] = {}
        try:
            ruled_tables, ruled_line_ids, reduced_lines = _ruled_ocr_tables(
                lines,
                page_result,
                [table.bbox] if table is not None and table.bbox else [],
                attempt,
            )
        except Exception:
            # A malformed detection must not fail the page: it stays text.
            ruled_tables, ruled_line_ids, reduced_lines = [], set(), {}
            attempt = {"limited": 1}
        for key, value in attempt.items():
            stats[key] = stats.get(key, 0) + value
        if ruled_tables:
            # Lines inside a table are table text: never headings or paragraphs.
            table_line_ids = table_line_ids | ruled_line_ids
            lines = [reduced_lines.get(line.line_id, line) for line in lines]
    heading_levels = {line.line_id: _ocr_heading_level(line, index, lines, page_width, page_height, median_height) for index, line in enumerate(lines)}
    if native_heading_levels is None:
        size_levels = _ocr_size_heading_levels(lines, table_line_ids, page_height, _ocr_line_confidences(page_result))
    else:
        size_levels = {
            line.line_id: native_heading_levels[key]
            for line in lines
            if line.line_id not in table_line_ids
            and (key := _normalized_heading_text(line.text)) in native_heading_levels
        }
    if size_levels and native_heading_levels is None:
        # Scanned page: size levels are the page's evidence, so headings only
        # the old heuristic found go below them.
        deepest = max(size_levels.values())
        heading_levels = {
            line_id: size_levels.get(line_id) or (min(6, max(level, deepest + 1)) if level else None)
            for line_id, level in heading_levels.items()
        }
    elif size_levels:
        # MIXED page: lines repeating a native heading take its ranked level;
        # the other headings keep their levels (one matched heading says
        # nothing about the rest of the page).
        heading_levels = {line_id: size_levels.get(line_id) or level for line_id, level in heading_levels.items()}
    elements: list[StructuredElement] = []
    current: list[_OCRLayoutLine] = []

    def flush_paragraph() -> None:
        if not current:
            return
        elements.append(StructuredElement(
            element_id=f"ocr-paragraph-{page_result.page_index}-{len(elements)}",
            type=StructuredElementType.PARAGRAPH,
            page_index=page_result.page_index,
            text=" ".join(line.text for line in current),
            bbox=_bbox_union([line.source_bbox for line in current]),
            source="tesseract_ocr_structure",
            confidence=0.72,
            data={
                "line_ids": [line.line_id for line in current],
                "layout_geometry_available": True,
                "layout_bbox": _bbox_union([line.layout_bbox for line in current]),
                "layout_lines": [
                    {"text": line.text, "bbox": dict(line.source_bbox), "layout_bbox": dict(line.layout_bbox)}
                    for line in current
                ],
            },
        ))
        current.clear()

    def compatible(previous: _OCRLayoutLine, line: _OCRLayoutLine) -> bool:
        previous_box, box = previous.layout_bbox, line.layout_bbox
        previous_right = previous_box["x"] + previous_box["width"]
        right = box["x"] + box["width"]
        overlap = max(0.0, min(previous_right, right) - max(previous_box["x"], box["x"]))
        min_width = max(1.0, min(previous_box["width"], box["width"]))
        return abs(previous_box["x"] - box["x"]) <= max(12.0, page_width * 0.04) or overlap / min_width >= 0.35

    index = 0
    while index < len(lines):
        line = lines[index]
        if line.line_id in table_line_ids:
            flush_paragraph()
            index += 1
            continue
        heading_level = heading_levels.get(line.line_id)
        if heading_level is not None:
            flush_paragraph()
            elements.append(StructuredElement(
                element_id=f"ocr-heading-{page_result.page_index}-{len(elements)}",
                type=StructuredElementType.HEADING,
                page_index=page_result.page_index,
                text=line.text,
                bbox=line.source_bbox,
                source="tesseract_ocr_structure",
                confidence=0.80,
                level=heading_level,
                data={"line_ids": [line.line_id], "layout_bbox": line.layout_bbox},
            ))
            index += 1
            continue
        is_list, ordered, list_text = _is_list_line(line.text)
        if is_list:
            flush_paragraph()
            list_lines = [line]
            list_values = [(ordered, item) for item in _ocr_list_items(line.text, list_text)]
            while index + 1 < len(lines):
                next_line = lines[index + 1]
                next_is_list, next_ordered, next_text = _is_list_line(next_line.text)
                if not next_is_list or next_ordered != ordered or _line_gap(list_lines[-1], next_line) > median_height * 2.5:
                    break
                list_lines.append(next_line)
                list_values.extend((next_ordered, item) for item in _ocr_list_items(next_line.text, next_text))
                index += 1
            elements.append(StructuredElement(
                element_id=f"ocr-list-{page_result.page_index}-{len(elements)}",
                type=StructuredElementType.LIST,
                page_index=page_result.page_index,
                text="\n".join(value[1] for value in list_values),
                bbox=_bbox_union([item.source_bbox for item in list_lines]),
                source="tesseract_ocr_structure",
                confidence=0.76,
                ordered=ordered,
                data={"items": [{"item_index": item_index, "text": value[1], "level": 0, "marker": f"{item_index + 1}." if ordered else "-"} for item_index, value in enumerate(list_values)]},
            ))
            index += 1
            continue
        if current and (_line_gap(current[-1], line) > median_height * 1.9 or not compatible(current[-1], line)):
            flush_paragraph()
        current.append(line)
        index += 1
    flush_paragraph()
    if table is not None:
        elements.append(table)
    elements.extend(ruled_tables)
    return sorted(elements, key=_element_sort_key)


def _table_elements(pdf_page: Any, page_index: int) -> list[StructuredElement]:
    elements: list[StructuredElement] = []
    for index, table in enumerate(extract_table_nodes_from_pdfplumber(pdf_page, page_index + 1)):
        rows = [[{"text": cell.text, "rowspan": cell.rowspan, "colspan": cell.colspan} for cell in row] for row in table.rows]
        headers = [{"text": cell.text, "rowspan": cell.rowspan, "colspan": cell.colspan} for cell in table.headers]
        elements.append(StructuredElement(
            element_id=f"native-table-{page_index}-{index}",
            type=StructuredElementType.TABLE,
            page_index=page_index,
            text="\n".join(" | ".join(cell["text"] for cell in row) for row in ([headers] + rows if headers else rows)),
            bbox={"x": table.bbox.x0, "y": table.bbox.y0, "width": table.bbox.x1 - table.bbox.x0, "height": table.bbox.y1 - table.bbox.y0},
            source="pdfplumber_native",
            data={"headers": headers, "rows": rows, "row_count": len(rows), "column_count": len(headers) if headers else max((len(row) for row in rows), default=0)},
        ))
    return elements


def _validate_result(pages: tuple[StructuredPage, ...]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in pages:
        if page.status == "FAILED":
            issues.append({"code": "OCR_PAGE_FAILED", "page_index": page.page_index})
        page_ids = {element.element_id for element in page.elements}
        if len(page_ids) != len(page.elements):
            issues.append({"code": "DUPLICATE_ELEMENT_ID", "page_index": page.page_index})
        if set(page.reading_order) != page_ids:
            issues.append({"code": "READING_ORDER_MISMATCH", "page_index": page.page_index})
        if seen.intersection(page_ids):
            issues.append({"code": "DUPLICATE_ELEMENT_ID", "page_index": page.page_index})
        seen.update(page_ids)
        for element in page.elements:
            if element.bbox:
                if element.bbox["x"] < 0 or element.bbox["y"] < 0 or element.bbox["x"] + element.bbox["width"] > page.geometry["width"] + 1e-3 or element.bbox["y"] + element.bbox["height"] > page.geometry["height"] + 1e-3:
                    issues.append({"code": "ELEMENT_OUT_OF_BOUNDS", "page_index": page.page_index, "element_id": element.element_id})
    return {"valid": not issues, "issues": issues}


_MARKDOWN_LIST_MARKER = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)")


def _element_layout_box(element: Any) -> dict[str, float] | None:
    data = getattr(element, "data", {}) or {}
    box = data.get("layout_bbox") or getattr(element, "bbox", None)
    if not isinstance(box, Mapping):
        return None
    try:
        return {
            "x": float(box.get("x", 0.0)),
            "y": float(box.get("y", 0.0)),
            "width": max(0.0, float(box.get("width", 0.0))),
            "height": max(0.0, float(box.get("height", 0.0))),
        }
    except (TypeError, ValueError):
        return None


def _layout_item_box(item: Any) -> dict[str, float] | None:
    if isinstance(item, Mapping):
        box = item.get("layout_bbox") or item.get("bbox")
        if not isinstance(box, Mapping):
            return None
        try:
            return {
                "x": float(box.get("x", 0.0)),
                "y": float(box.get("y", 0.0)),
                "width": max(0.0, float(box.get("width", 0.0))),
                "height": max(0.0, float(box.get("height", 0.0))),
            }
        except (TypeError, ValueError):
            return None
    return _element_layout_box(item)


def _cluster_layout_items(
    items: Sequence[Any],
    *,
    page_width: float,
    minimum_gap: float,
    gap_ratio: float,
) -> list[list[Any]]:
    threshold = max(minimum_gap, page_width * gap_ratio)
    clusters: list[list[Any]] = []
    anchors: list[float] = []
    for item in sorted(items, key=lambda value: (_layout_item_box(value) or {}).get("x", 0.0)):
        box = _layout_item_box(item)
        if box is None:
            continue
        if not clusters or box["x"] - anchors[-1] > threshold:
            clusters.append([item])
            anchors.append(box["x"])
            continue
        clusters[-1].append(item)
        anchors[-1] = sum((_layout_item_box(value) or {"x": box["x"]})["x"] for value in clusters[-1]) / len(clusters[-1])
    return clusters


def _layout_text_blocks(element: StructuredElement, page_width: float) -> list[str]:
    """Return paragraph blocks in reading order using retained line geometry."""

    data = element.data or {}
    raw_lines = data.get("layout_lines", [])
    if not isinstance(raw_lines, list):
        return [element.text] if element.text else []
    lines = [
        line
        for line in raw_lines
        if isinstance(line, Mapping) and str(line.get("text", "")).strip() and _layout_item_box(line) is not None
    ]
    if len(lines) < 2:
        return [element.text] if element.text else []
    clusters = _cluster_layout_items(lines, page_width=page_width, minimum_gap=12.0, gap_ratio=0.04)
    if len(clusters) < 2 or any(len(cluster) < 2 for cluster in clusters):
        return [" ".join(str(line.get("text", "")).strip() for line in sorted(lines, key=lambda value: (_layout_item_box(value) or {}).get("y", 0.0)))]
    return [
        " ".join(str(line.get("text", "")).strip() for line in sorted(cluster, key=lambda value: (_layout_item_box(value) or {}).get("y", 0.0)))
        for cluster in clusters
    ]


def _page_layout_order(page: Any) -> list[StructuredElement]:
    """Order separate text blocks by column bands when geometry proves columns."""

    by_id = {element.element_id: element for element in page.elements}
    ordered = [by_id[element_id] for element_id in page.reading_order if element_id in by_id]
    if len(ordered) < 4:
        return ordered
    geometry = getattr(page, "geometry", {}) or {}
    try:
        page_width = float(geometry.get("width", 0.0))
    except (AttributeError, TypeError, ValueError):
        page_width = 0.0
    if page_width <= 0.0:
        page_width = max((_element_layout_box(element) or {}).get("x", 0.0) + (_element_layout_box(element) or {}).get("width", 0.0) for element in ordered)
    text_types = {StructuredElementType.PARAGRAPH, StructuredElementType.TEXT_BLOCK}
    candidates = [
        element
        for element in ordered
        if element.type in text_types
        and (box := _element_layout_box(element)) is not None
        and box["width"] <= page_width * 0.65
    ]
    if len(candidates) < 4:
        return ordered
    clusters = _cluster_layout_items(candidates, page_width=page_width, minimum_gap=24.0, gap_ratio=0.12)
    columns = [cluster for cluster in clusters if len(cluster) >= 2]
    if len(columns) < 2:
        return ordered
    column_anchors = [sum((_element_layout_box(item) or {"x": 0.0})["x"] for item in column) / len(column) for column in columns]
    column_start = min((_element_layout_box(item) or {"y": 0.0})["y"] for column in columns for item in column)
    column_end = max(
        (_element_layout_box(item) or {"y": 0.0, "height": 0.0})["y"] + (_element_layout_box(item) or {"height": 0.0})["height"]
        for column in columns
        for item in column
    )
    assignment_tolerance = max(24.0, page_width * 0.12)
    column_items: list[list[StructuredElement]] = [[] for _ in columns]
    full_width: list[StructuredElement] = []
    for element in ordered:
        box = _element_layout_box(element)
        if box is None or element.type not in text_types or box["width"] > page_width * 0.65:
            full_width.append(element)
            continue
        if box["y"] + box["height"] < column_start or box["y"] > column_end:
            full_width.append(element)
            continue
        index = min(range(len(column_anchors)), key=lambda value: abs(box["x"] - column_anchors[value]))
        if abs(box["x"] - column_anchors[index]) > assignment_tolerance:
            full_width.append(element)
        else:
            column_items[index].append(element)
    if not full_width and not any(column_items):
        return ordered

    def grouped(items: Sequence[StructuredElement]) -> list[StructuredElement]:
        result: list[StructuredElement] = []
        for index in sorted(range(len(column_items)), key=lambda value: column_anchors[value]):
            selected = [item for item in items if item in column_items[index]]
            result.extend(sorted(selected, key=lambda item: (_element_layout_box(item) or {}).get("y", 0.0)))
        return result

    remaining = list(ordered)
    result: list[StructuredElement] = []
    for anchor in sorted(full_width, key=lambda item: (_element_layout_box(item) or {}).get("y", 0.0)):
        box = _element_layout_box(anchor) or {"y": 0.0}
        if box["y"] <= column_start:
            result.append(anchor)
            remaining.remove(anchor)
            continue
        before = [item for item in remaining if item in [candidate for column in column_items for candidate in column] and (_element_layout_box(item) or {}).get("y", 0.0) < box["y"]]
        result.extend(grouped(before))
        for item in before:
            remaining.remove(item)
        result.append(anchor)
        remaining.remove(anchor)
    result.extend(grouped([item for item in remaining if item in [candidate for column in column_items for candidate in column]]))
    for item in remaining:
        if item not in result:
            result.append(item)
    return result if {item.element_id for item in result} == {item.element_id for item in ordered} else ordered


def _markdown_cell(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("text", "")
    text = "" if value is None else str(value)
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>").replace("|", "\\|")


def _markdown_table(element: StructuredElement) -> str:
    data = element.data or {}
    headers = [_markdown_cell(cell) for cell in data.get("headers", [])]
    rows = [[_markdown_cell(cell) for cell in row] for row in data.get("rows", [])]
    all_rows = ([headers] if headers else []) + rows
    if not all_rows:
        return ""
    columns = max(len(row) for row in all_rows)
    all_rows = [row + [""] * (columns - len(row)) for row in all_rows]
    alignments = data.get("alignments", [])
    markers = []
    for index in range(columns):
        alignment = alignments[index] if isinstance(alignments, list) and index < len(alignments) else "left"
        markers.append({"center": ":---:", "right": "---:"}.get(str(alignment).lower(), "---"))
    lines = [
        "| " + " | ".join(all_rows[0]) + " |",
        "| " + " | ".join(markers) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in all_rows[1:])
    return "\n".join(lines)


_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")


def _escape_pipes(text: str) -> str:
    """Escape ``|`` in non-table text so a stray pipe never forms a GFM table."""
    return _UNESCAPED_PIPE.sub(r"\\|", text)


def _list_item_texts(raw: str) -> list[str]:
    """One stored list item, split when it holds several merged items."""
    pieces = split_inline_list_items(raw)
    if pieces != [raw]:
        return pieces
    return [_MARKDOWN_LIST_MARKER.sub("", raw)]


def _markdown_list(element: StructuredElement) -> str:
    lines: list[str] = []
    number = 0
    for item in (element.data or {}).get("items", []):
        if not isinstance(item, Mapping):
            item = {"text": item}
        try:
            level = max(0, int(item.get("level", 0) or 0))
        except (TypeError, ValueError):
            level = 0
        for text in _list_item_texts(str(item.get("text", "")).strip()):
            number += 1
            marker = f"{number}." if element.ordered else "-"
            lines.append(f"{'  ' * level}{marker} {_escape_pipes(text)}".rstrip())
    return "\n".join(lines)


def _markdown_text_block(text: str) -> str:
    """A paragraph; a run of glyph bullets ("• A • B") is rendered as a list."""
    stripped = text.strip()
    if stripped[:1] and stripped[0] in LIST_BULLET_GLYPHS:
        pieces = split_inline_list_items(stripped)
        if len(pieces) >= 2:
            return "\n".join(f"- {_escape_pipes(piece)}" for piece in pieces)
    return _escape_pipes(text)


def render_structured_markdown(result: StructuredDocumentResult, *, emit_page_breaks: bool = True) -> str:
    """Render canonical structured elements into deterministic GFM Markdown."""

    chunks: list[str] = []
    for page_index, page in enumerate(result.pages):
        if emit_page_breaks and page_index:
            chunks.append("<!-- pagebreak -->")
        geometry = getattr(page, "geometry", {}) or {}
        try:
            page_width = float(geometry.get("width", 0.0))
        except (AttributeError, TypeError, ValueError):
            page_width = 0.0
        for element in _page_layout_order(page):
            if element.type is StructuredElementType.HEADING:
                chunks.append(f"{'#' * max(1, min(6, element.level or 1))} {_escape_pipes(element.text)}".strip())
            elif element.type in (StructuredElementType.PARAGRAPH, StructuredElementType.TEXT_BLOCK):
                chunks.extend(_markdown_text_block(block) for block in _layout_text_blocks(element, page_width))
            elif element.type is StructuredElementType.LIST:
                rendered = _markdown_list(element)
                if rendered:
                    chunks.append(rendered)
            elif element.type is StructuredElementType.TABLE:
                rendered = _markdown_table(element)
                if rendered:
                    chunks.append(rendered)
            elif element.type is StructuredElementType.IMAGE:
                chunks.append(f"![{element.data.get('alt_text', 'Figure')}]({element.data.get('url', '')})")
            elif element.type is StructuredElementType.CAPTION:
                chunks.append(f"*{_escape_pipes(element.text)}*")
            elif element.type is StructuredElementType.FORMULA:
                if element.text:
                    chunks.append(f"$${element.text}$$")
            elif element.text:
                chunks.append(_escape_pipes(element.text))
    rendered = "\n\n".join(chunk.strip() for chunk in chunks if chunk and chunk.strip())
    return f"{rendered}\n" if rendered else ""


class StructuredDocumentProcessor:
    """Native-first structured document processor using current local engines."""

    def __init__(
        self,
        structured_adapter: StructuredEngineAdapter | None = None,
        ocr_worker: OCRV2Worker | None = None,
        *,
        enable_scanned_table_recognition: bool = False,
    ) -> None:
        self.structured_adapter = structured_adapter
        self.ocr_worker = ocr_worker
        self.enable_scanned_table_recognition = enable_scanned_table_recognition

    def process_document(
        self,
        pdf_path: str | Path,
        *,
        language: str = "eng",
        language_mode: str | None = None,
        languages: Sequence[str] | None = None,
        language_usage: Mapping[str, float] | None = None,
        routing_policy: str = "AUTO",
        cancellation_check: Callable[[], None] | None = None,
        page_progress_callback: Callable[[int, int, StructuredPage], None] | None = None,
        password: str | None = None,
    ) -> StructuredDocumentResult:
        """Build the structured result for a local PDF.

        ``password`` opens an encrypted PDF (ignored for unencrypted files);
        a missing or rejected password raises ``PDFPasswordError``.
        """
        source_path = Path(pdf_path)
        started = time.monotonic()
        source_size = source_path.stat().st_size
        if source_size > structured_max_input_bytes():
            raise ValueError("structured OCR input exceeds the configured byte limit")
        with fitz.open(str(source_path)) as document:
            check_pdf_password(document, password)
            if len(document) == 0 or len(document) > structured_max_pages():
                raise ValueError("structured OCR input exceeds the configured page limit")
            ocr_worker = self.ocr_worker or OCRV2Worker(
                max_raster_pixels=structured_max_raster_pixels(),
                table_aware_ocr=self.enable_scanned_table_recognition,
            )
            from .routing import RoutePolicy
            from .validation import OCRProfile

            if routing_policy in {"FAST", "LANGUAGE_FALLBACK"}:
                ocr_worker.router.policy = RoutePolicy(preferred_engine="tesseract_v2", fallback_engine="tesseract_v2")
            with raster_policy(structured_max_raster_pixels(), cancellation_check):
                ocr_result = ocr_worker.process_document(
                    source_path,
                    password=password,
                    language=language,
                    language_mode=language_mode,
                    languages=languages,
                    language_usage=language_usage,
                    profile=OCRProfile.OCR_TEXT_V2,
                    cancellation_check=cancellation_check,
                    page_timeout_seconds=structured_page_timeout_seconds(),
                    page_progress_callback=None,
                )
            base_font_size = calculate_document_base_font_size(document)
            # Native elements for every page first, so heading levels can be
            # ranked across the whole document (pages with a native text layer
            # take part; MIXED pages reuse their ranked native headings).
            native_pages: list[list[StructuredElement]] = []
            for page_index, (pdf_page, ocr_page) in enumerate(zip(document, ocr_result.pages)):
                if cancellation_check:
                    cancellation_check()
                native_pages.append(_native_elements(pdf_page, page_index, base_font_size))
            uses_native = [
                ocr_page.content_classification.value in {PageContentClassification.TEXT_NATIVE.value, PageContentClassification.MIXED.value}
                or ocr_page.processing_source is PageProcessingSource.NATIVE_EXTRACTION
                for ocr_page in ocr_result.pages[:len(native_pages)]
            ]
            def ranking_input(elements: list[StructuredElement], ocr_page: PageResult) -> list[StructuredElement]:
                if ocr_page.content_classification.value != PageContentClassification.MIXED.value:
                    return elements
                # A MIXED page shows its OCR lines; only native headings that an
                # OCR line repeats reach the output, so only they are ranked.
                seen = {_normalized_heading_text(line.text) for line in ocr_page.lines}
                return [
                    element
                    for element in elements
                    if element.type is not StructuredElementType.HEADING
                    or _normalized_heading_text(element.text) in seen
                ]

            # A scanner-app stamp repeated across the document is dropped from
            # the OCR lines of scanned pages (see engine/watermark.py).
            watermark_boxes = repeated_watermark_boxes([collect_page_marks(pdf_page) for pdf_page in document])
            ranked_pages = _rank_native_heading_levels(
                [
                    ranking_input(elements, ocr_page) if used else []
                    for elements, used, ocr_page in zip(native_pages, uses_native, ocr_result.pages)
                ]
            )
            native_pages = [
                ranked if used else elements
                for elements, ranked, used in zip(native_pages, ranked_pages, uses_native)
            ]
            plumber_doc = None
            plumber_attempted = False
            try:
                pages: list[StructuredPage] = []
                all_capabilities: set[str] = {"STRUCTURED_DOCUMENT", "REGIONS"}
                warnings: list[str] = []
                for page_index, (pdf_page, ocr_page) in enumerate(zip(document, ocr_result.pages)):
                    if cancellation_check:
                        cancellation_check()
                    classification = ocr_page.content_classification.value
                    if classification == PageContentClassification.IMAGE_SCAN.value and page_index in watermark_boxes:
                        ocr_page, _ = drop_watermark_tokens(ocr_page, watermark_boxes[page_index])
                    junk_lines = _junk_ocr_line_ids(ocr_page)
                    if junk_lines:
                        # Count only: the dropped text is never echoed in warnings.
                        ocr_page, dropped_lines = prune_page_result(ocr_page, line_ids=junk_lines)
                        warnings.append(f"LOW_CONFIDENCE_OCR_LINES_DROPPED:{dropped_lines}:{page_index}")
                    native = native_pages[page_index]
                    tables: list[StructuredElement] = []
                    if classification in {PageContentClassification.TEXT_NATIVE.value, PageContentClassification.MIXED.value} and not plumber_attempted:
                        # Open pdfplumber once, and only when a page can use
                        # its tables; pure-scan documents never parse the PDF
                        # a second time. Failure still degrades to no tables.
                        plumber_attempted = True
                        try:
                            import pdfplumber
                            plumber_doc = (
                                pdfplumber.open(str(source_path), password=password)
                                if password
                                else pdfplumber.open(str(source_path))
                            )
                        except Exception:
                            plumber_doc = None
                    if plumber_doc is not None and classification in {PageContentClassification.TEXT_NATIVE.value, PageContentClassification.MIXED.value}:
                        tables = _table_elements(plumber_doc.pages[page_index], page_index)
                        table_boxes = [table.bbox for table in tables]
                        native = [element for element in native if not any(_overlaps(element.bbox, box) for box in table_boxes)]
                    native_headings = None
                    if classification == PageContentClassification.MIXED.value:
                        native_headings = {
                            _normalized_heading_text(element.text): element.level
                            for element in native
                            if element.type is StructuredElementType.HEADING and element.level
                        }
                    ruled_stats: dict[str, int] = {}
                    ocr = _ocr_structured_elements(
                        ocr_page,
                        enable_scanned_table_recognition=self.enable_scanned_table_recognition,
                        enable_legacy_table_reconstruction=classification != PageContentClassification.MIXED.value,
                        native_heading_levels=native_headings,
                        # Ruled grids only on scanned pages: MIXED pages may
                        # carry native tables for the same rules.
                        enable_ruled_tables=classification == PageContentClassification.IMAGE_SCAN.value,
                        ruled_table_stats=ruled_stats,
                    )
                    # Counts only: cell text is never echoed in warnings.
                    if ruled_stats.get("recognized"):
                        warnings.append(f"RULED_TABLES_RECOGNIZED:{ruled_stats['recognized']}:{page_index}")
                    if ruled_stats.get("left_as_text"):
                        warnings.append(f"RULED_TABLE_CANDIDATES_LEFT_AS_TEXT:{ruled_stats['left_as_text']}:{page_index}")
                    if ruled_stats.get("limited"):
                        warnings.append(f"RULED_TABLE_DETECTION_LIMITED:{ruled_stats['limited']}:{page_index}")
                    if classification == PageContentClassification.TEXT_NATIVE.value or ocr_page.processing_source is PageProcessingSource.NATIVE_EXTRACTION:
                        elements = native + tables
                        processing_source = "NATIVE_EXTRACTION"
                    elif classification == PageContentClassification.MIXED.value:
                        # Pages carrying an OCR text layer are classified as
                        # MIXED, but their text layer is not necessarily
                        # trustworthy native authoring text.  Prefer the
                        # rendered OCR line structure here; otherwise the
                        # same page is duplicated and every OCR line can be
                        # mistaken for a large-font native heading.
                        elements = ocr + tables
                        processing_source = "HYBRID"
                        warnings.append(f"MIXED_PAGE_RECONCILED:{page_index}")
                    else:
                        elements = ocr + tables
                        processing_source = "OCR_RECOGNITION"
                    elements.sort(key=_element_sort_key)
                    page_caps: set[str] = {"STRUCTURED_DOCUMENT"}
                    if any(element.text for element in elements):
                        page_caps.add(ResultCapability.TEXT.value)
                    if any(element.bbox for element in elements):
                        page_caps.update({"REGIONS", ResultCapability.BLOCK_GEOMETRY.value})
                    if ocr_page.lines:
                        page_caps.add(ResultCapability.LINE_GEOMETRY.value)
                    if ocr_page.tokens:
                        page_caps.add(ResultCapability.WORD_GEOMETRY.value)
                    table_elements = [element for element in elements if element.type is StructuredElementType.TABLE]
                    if table_elements:
                        page_caps.add("TABLES")
                    if any(element.type is StructuredElementType.HEADING for element in elements):
                        page_caps.add("HEADINGS")
                    if any(element.type is StructuredElementType.LIST for element in elements):
                        page_caps.add("LISTS")
                    if classification in {PageContentClassification.IMAGE_SCAN.value, PageContentClassification.MIXED.value} and not table_elements:
                        warnings.append(f"TABLE_STRUCTURE_UNAVAILABLE:{page_index}")
                    if (
                        elements
                        and ocr_page.language.requested_mode == "AUTO"
                        and ocr_page.language.language_status == "UNDETERMINED"
                    ):
                        # AUTO found no language evidence on this page; its text
                        # was recognized with the other pages' languages.
                        warnings.append(f"LANGUAGE_DETECTION_UNCERTAIN:{page_index}")
                    page_warnings = tuple(warning for warning in warnings if warning.endswith(f":{page_index}"))
                    reading_order = tuple(element.element_id for element in elements)
                    geometry = {"width": ocr_page.geometry.width, "height": ocr_page.geometry.height, "rotation": ocr_page.geometry.rotation, "coordinate_space": ocr_page.geometry.coordinate_space}
                    status = "FAILED" if ocr_page.status.value == "FAILED" else "BLANK" if not elements else "SUCCESS"
                    structured_page = StructuredPage(page_index, ocr_page.page_id, geometry, classification, processing_source, status, tuple(elements), reading_order, tuple(sorted(page_caps)), page_warnings, {
                        "requested": list(ocr_page.language.requested_languages),
                        "detected": list(ocr_page.language.detected_languages),
                        "status": ocr_page.language.language_status,
                        "mode": ocr_page.language.requested_mode,
                        "confidence": ocr_page.language.detection_confidence,
                        "scripts": list(ocr_page.language.detected_scripts),
                        "reason": ocr_page.language.detection_reason,
                    })
                    pages.append(structured_page)
                    all_capabilities.update(page_caps)
                    if page_progress_callback:
                        page_progress_callback(page_index + 1, len(document), structured_page)
            finally:
                if plumber_doc is not None:
                    plumber_doc.close()
        structured_pages = tuple(pages)
        validation = _validate_result(structured_pages)
        if "TABLES" not in all_capabilities and any(page.classification in {"IMAGE_SCAN", "MIXED"} for page in structured_pages):
            warnings.append("STRUCTURED_TABLES_REQUIRE_NATIVE_TABLES_OR_STRUCTURED_ENGINE")
        if any(page.classification in {"IMAGE_SCAN", "MIXED"} for page in structured_pages):
            warnings.append("FORMULA_STRUCTURE_UNAVAILABLE_WITH_CURRENT_LOCAL_ENGINES")
        available = {"STRUCTURED_DOCUMENT", "REGIONS", "BLOCK_GEOMETRY", "LINE_GEOMETRY", "WORD_GEOMETRY", "READING_ORDER", "HEADINGS", "LISTS", "TABLES", "FORMULAS", "IMAGE", "CAPTION"}
        document_elements = [StructuredElement(
            element_id="document-0",
            type=StructuredElementType.DOCUMENT,
            page_index=-1,
            source="ocr_v2_structured_normalizer",
            data={"page_ids": [page.page_id for page in structured_pages]},
        )]
        document_elements.extend(
            StructuredElement(
                element_id=f"page-{page.page_index}",
                type=StructuredElementType.PAGE,
                page_index=page.page_index,
                bbox={"x": 0.0, "y": 0.0, "width": page.geometry["width"], "height": page.geometry["height"]},
                source="ocr_v2_structured_normalizer",
                data={"page_id": page.page_id, "element_ids": list(page.reading_order)},
            )
            for page in structured_pages
        )
        return StructuredDocumentResult(
            schema_version=STRUCTURED_SCHEMA_VERSION,
            result_id=str(uuid.uuid4()),
            # Result JSON is a product boundary; never expose the worker's
            # local input path.  The generated result id correlates the
            # durable artifact without disclosing storage or filesystem data.
            source={"source_id": "structured-document", "filename": source_path.name, "page_count": len(structured_pages)},
            elements=tuple(document_elements),
            pages=structured_pages,
            capabilities=tuple(sorted(all_capabilities)),
            available_capabilities=tuple(sorted(available)),
            warnings=tuple(dict.fromkeys(warnings)),
            validation=validation | {"elapsed_seconds": time.monotonic() - started},
        )
