"""Repeated scanner-app watermark detection for structured output.

A scanner app stamps the same short native text span, next to a small logo
image, at the same place on every page of a scan. OCR reads that stamp (and
the logo) again on every page. When the stamp repeats on enough pages, the OCR
tokens inside its box are dropped from the page before structuring, so the
Markdown and structured result do not repeat it. Only scanned pages
(``IMAGE_SCAN``) are cleaned; the PDF and its text layer are not changed.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Any, Sequence

from .contracts import OCRBlock, OCRLine, PageResult, Rect

# (x0, y0, x1, y1) in PDF points of the visible page, top-left origin (the
# coordinate space of OCR page results).
Box = tuple[float, float, float, float]

WATERMARK_MAX_CHARS = 20
# Same span text at the same place: the span's offsets from its nearest page
# corner, and its width and height, agree within 1% of the page size. Corner
# offsets (not page fractions) let a stamp match across portrait and landscape
# pages, where scanner apps keep the same distance from the corner.
WATERMARK_POSITION_TOLERANCE = 0.01
# Repeats on at least 3 pages and at least 60% of the document's pages.
WATERMARK_MIN_PAGES = 3
WATERMARK_MIN_PAGE_SHARE = 0.6
# The logo: an image under 1% of the page area, within 1% of the page size of the span.
WATERMARK_LOGO_MAX_AREA = 0.01
WATERMARK_LOGO_GAP = 0.01
# OCR boxes do not match the native box exactly; a token whose centre falls
# within 1% of the page size around the watermark is part of it.
WATERMARK_TOKEN_MARGIN = 0.01


@dataclass(frozen=True)
class PageMarks:
    """Short native text lines and small images of one page (visible-page points)."""

    width: float
    height: float
    spans: tuple[tuple[str, Box], ...] = ()
    small_images: tuple[Box, ...] = ()


def _visible(rect: Any, matrix: Any, width: float, height: float) -> Box:
    visible = rect * matrix
    return (
        min(max(float(visible.x0), 0.0), width),
        min(max(float(visible.y0), 0.0), height),
        min(max(float(visible.x1), 0.0), width),
        min(max(float(visible.y1), 0.0), height),
    )


def collect_page_marks(page: Any) -> PageMarks:
    """Read one PyMuPDF page's short native lines and small images.

    Best effort: a page that cannot be read has no marks, so it never fails
    the document; it only cannot take part in stamp detection.
    """
    try:
        return _collect_page_marks(page)
    except Exception:
        return PageMarks(1.0, 1.0)


def _collect_page_marks(page: Any) -> PageMarks:
    import pymupdf

    width = max(float(page.rect.width), 1.0)
    height = max(float(page.rect.height), 1.0)
    matrix = page.rotation_matrix
    lines: dict[tuple[int, int], list[Any]] = defaultdict(list)
    for word in page.get_text("words") or []:
        if len(word) >= 7 and str(word[4]).strip():
            lines[(int(word[5]), int(word[6]))].append(word)
    spans: list[tuple[str, Box]] = []
    for words in lines.values():
        text = " ".join(str(word[4]).strip() for word in words)
        if len("".join(text.split())) > WATERMARK_MAX_CHARS:
            continue
        rect = pymupdf.Rect(
            min(float(word[0]) for word in words),
            min(float(word[1]) for word in words),
            max(float(word[2]) for word in words),
            max(float(word[3]) for word in words),
        )
        spans.append((" ".join(text.casefold().split()), _visible(rect, matrix, width, height)))
    images: list[Box] = []
    for image in page.get_images(full=True) or []:
        try:
            rects = page.get_image_rects(image)
        except Exception:
            continue
        for rect in rects:
            box = _visible(rect, matrix, width, height)
            if 0 < (box[2] - box[0]) * (box[3] - box[1]) < WATERMARK_LOGO_MAX_AREA * width * height:
                images.append(box)
    return PageMarks(width, height, tuple(spans), tuple(images))


def _anchor(box: Box, width: float, height: float) -> tuple[bool, bool, float, float, float, float]:
    """Nearest corner, offsets from it, and size of a box (points)."""
    right = (box[0] + box[2]) / 2 > width / 2
    bottom = (box[1] + box[3]) / 2 > height / 2
    dx = width - box[2] if right else box[0]
    dy = height - box[3] if bottom else box[1]
    return right, bottom, dx, dy, box[2] - box[0], box[3] - box[1]


def _same_place(first: tuple[PageMarks, Box], second: tuple[PageMarks, Box]) -> bool:
    (page_a, box_a), (page_b, box_b) = first, second
    anchor_a = _anchor(box_a, page_a.width, page_a.height)
    anchor_b = _anchor(box_b, page_b.width, page_b.height)
    if anchor_a[:2] != anchor_b[:2]:
        return False
    tolerance = WATERMARK_POSITION_TOLERANCE * min(page_a.width, page_a.height, page_b.width, page_b.height)
    return all(abs(a - b) <= tolerance for a, b in zip(anchor_a[2:], anchor_b[2:]))


def _near(first: Box, second: Box, gap_x: float, gap_y: float) -> bool:
    return (
        first[0] - gap_x <= second[2]
        and second[0] - gap_x <= first[2]
        and first[1] - gap_y <= second[3]
        and second[1] - gap_y <= first[3]
    )


def repeated_watermark_boxes(pages: Sequence[PageMarks]) -> dict[int, tuple[Box, ...]]:
    """Watermark boxes per page index; empty unless a stamp repeats often enough.

    A stamp is a short native span with a small image next to it. It counts
    on a page when that page has the same text at the same place and a small
    image next to it. Documents under three pages never qualify.
    """
    total = len(pages)
    if total < WATERMARK_MIN_PAGES:
        return {}
    needed = max(WATERMARK_MIN_PAGES, WATERMARK_MIN_PAGE_SHARE * total)
    stamps: dict[str, list[tuple[int, Box, tuple[Box, ...]]]] = defaultdict(list)
    for index, marks in enumerate(pages):
        gap_x, gap_y = WATERMARK_LOGO_GAP * marks.width, WATERMARK_LOGO_GAP * marks.height
        for text, box in marks.spans:
            logos = tuple(image for image in marks.small_images if _near(box, image, gap_x, gap_y))
            if logos:
                stamps[text].append((index, box, logos))
    found: dict[int, list[Box]] = defaultdict(list)
    for occurrences in stamps.values():
        for anchor_index, anchor, _ in occurrences:
            matching = [
                item for item in occurrences
                if _same_place((pages[anchor_index], anchor), (pages[item[0]], item[1]))
            ]
            if len({item[0] for item in matching}) < needed:
                continue
            for index, box, logos in matching:
                for region in (box, *logos):
                    if region not in found[index]:
                        found[index].append(region)
    return {index: tuple(boxes) for index, boxes in found.items()}


def _inside(rect: Rect, boxes: Sequence[Box], width: float, height: float) -> bool:
    cx = rect.x + rect.width / 2
    cy = rect.y + rect.height / 2
    mx, my = WATERMARK_TOKEN_MARGIN * width, WATERMARK_TOKEN_MARGIN * height
    return any(box[0] - mx <= cx <= box[2] + mx and box[1] - my <= cy <= box[3] + my for box in boxes)


def _union(rects: Sequence[Rect]) -> Rect:
    x0 = min(rect.x for rect in rects)
    y0 = min(rect.y for rect in rects)
    return Rect(x0, y0, max(rect.x1 for rect in rects) - x0, max(rect.y1 for rect in rects) - y0)


def drop_watermark_tokens(page: PageResult, boxes: Sequence[Box]) -> tuple[PageResult, int]:
    """The page without OCR tokens inside ``boxes``, and how many lines it lost."""
    if not boxes:
        return page, 0
    width = max(float(page.geometry.width), 1.0)
    height = max(float(page.geometry.height), 1.0)
    dropped = {token.id for token in page.tokens if _inside(token.bbox, boxes, width, height)}
    tokens_by_id = page.tokens_by_id
    lines: list[OCRLine] = []
    removed_lines: set[str] = set()
    for line in page.lines:
        if not line.token_ids:
            if _inside(line.bbox, boxes, width, height):
                removed_lines.add(line.id)
            else:
                lines.append(line)
            continue
        kept = [tokens_by_id[token_id] for token_id in line.token_ids if token_id in tokens_by_id and token_id not in dropped]
        if len(kept) == len(line.token_ids):
            lines.append(line)
        elif kept:
            lines.append(replace(
                line,
                text=" ".join(token.text for token in kept),
                bbox=_union([token.bbox for token in kept]),
                token_ids=tuple(token.id for token in kept),
            ))
        else:
            removed_lines.add(line.id)
    if not dropped and not removed_lines:
        return page, 0
    lines_by_id = {line.id: line for line in lines}
    original_lines = {line.id: line for line in page.lines}
    blocks: list[OCRBlock] = []
    for block in page.blocks:
        kept_lines = [lines_by_id[line_id] for line_id in block.line_ids if line_id in lines_by_id]
        if len(kept_lines) == len(block.line_ids) and all(line is original_lines.get(line.id) for line in kept_lines):
            blocks.append(block)
        elif kept_lines:
            blocks.append(replace(
                block,
                text="\n".join(line.text for line in kept_lines),
                bbox=_union([line.bbox for line in kept_lines]),
                line_ids=tuple(line.id for line in kept_lines),
            ))
    cleaned = replace(
        page,
        text="\n".join(line.text for line in lines),
        tokens=tuple(token for token in page.tokens if token.id not in dropped),
        lines=tuple(lines),
        blocks=tuple(blocks),
        reading_order=tuple(token_id for token_id in page.reading_order if token_id not in dropped),
    )
    return cleaned, len(removed_lines)
