"""Native PDF text extraction and conservative page classification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .contracts import PageContentClassification, PageGeometry


class NativeDecision(str):
    TRUST_NATIVE = "TRUST_NATIVE"
    VISUAL_OCR_REQUIRED = "VISUAL_OCR_REQUIRED"
    MIXED_OR_REGION_REVIEW = "MIXED_OR_REGION_REVIEW"
    UNDECIDED = "UNDECIDED"


@dataclass(frozen=True)
class NativeExtractionCandidate:
    page_index: int
    page_id: str
    text: str
    items: tuple[dict[str, Any], ...]
    image_count: int
    has_full_page_image: bool
    suspicious_text: bool
    geometry: PageGeometry
    # Layout facts for the scan-watermark rule (NativeValidator). The defaults
    # never trigger it, so hand-built candidates keep their earlier result.
    largest_image_ratio: float = 0.0
    native_text_area_ratio: float = 0.0
    native_text_edge_depth: float = 1.0


@dataclass(frozen=True)
class NativeValidationResult:
    decision: str
    classification: PageContentClassification
    reasons: tuple[str, ...] = ()


_SUSPICIOUS_RE = re.compile(r"[\ufffd\u200b\u200c\u200d]")

# A scanner app (CamScanner and similar) stamps a short native text span, often
# with a small logo image, into a page margin of an otherwise image-only scan.
# Such a page is a scan, not MIXED: OCR still runs on the rendered page (which
# shows the stamped text too), and the native text layer is left as it is.
# All four conditions must hold. Measured on a 13-page scanner-app document:
# 10 characters, every word within 4.8% of the nearest page edge, words cover
# 0.23% of the page, and the scan image covers 81.8%-94.5% of it.
SCAN_WATERMARK_MAX_CHARS = 20
SCAN_WATERMARK_EDGE_BAND = 0.06
SCAN_WATERMARK_MAX_TEXT_AREA = 0.01
SCAN_WATERMARK_MIN_IMAGE_RATIO = 0.70


class NativeExtractor:
    def extract(self, page: Any, page_index: int) -> NativeExtractionCandidate:
        words = page.get_text("words") or []
        items: list[dict[str, Any]] = []
        page_width = max(float(page.rect.width), 0.0)
        page_height = max(float(page.rect.height), 0.0)
        for index, word in enumerate(words):
            if len(word) < 5 or not str(word[4]).strip():
                continue
            # PyMuPDF can return glyph boxes that extend by a few points past
            # the visible crop box when text is positioned at an edge. Keep
            # the extractor's real geometry, clipped to the visible page
            # contract, instead of allowing one edge glyph to invalidate an
            # otherwise trustworthy native-text result.
            x0 = min(max(float(word[0]), 0.0), page_width)
            y0 = min(max(float(word[1]), 0.0), page_height)
            x1 = min(max(float(word[2]), x0), page_width)
            y1 = min(max(float(word[3]), y0), page_height)
            if x1 <= x0 or y1 <= y0:
                continue
            items.append(
                {
                    "id": f"native-{page_index}-{index}",
                    "text": str(word[4]),
                    "bbox": [x0, y0, x1, y1],
                    "block_id": str(word[5]) if len(word) > 5 else None,
                    "line_id": f"{word[5] if len(word) > 5 else 0}:{word[6] if len(word) > 6 else 0}",
                }
            )
        text = str(page.get_text("text") or "")
        images = page.get_images(full=True) or []
        page_area = max(float(page.rect.width * page.rect.height), 1.0)
        full_page = False
        largest_image = 0.0
        # Word and image boxes are in unrotated page space, so the layout
        # ratios below are measured against the unrotated page size.
        rotation = int(getattr(page, "rotation", 0) or 0) % 360
        unrotated_width = max(page_height if rotation in (90, 270) else page_width, 1.0)
        unrotated_height = max(page_width if rotation in (90, 270) else page_height, 1.0)
        for image in images:
            try:
                rects = page.get_image_rects(image)
                full_page = full_page or any((rect.width * rect.height) / page_area >= 0.95 for rect in rects)
                for rect in rects:
                    width = min(float(rect.x1), unrotated_width) - max(float(rect.x0), 0.0)
                    height = min(float(rect.y1), unrotated_height) - max(float(rect.y0), 0.0)
                    if width > 0 and height > 0:
                        largest_image = max(largest_image, width * height / (unrotated_width * unrotated_height))
            except Exception:
                continue
        text_area = 0.0
        edge_depth = 0.0
        for word in words:
            if len(word) < 5 or not str(word[4]).strip():
                continue
            x0 = min(max(float(word[0]), 0.0), unrotated_width) / unrotated_width
            y0 = min(max(float(word[1]), 0.0), unrotated_height) / unrotated_height
            x1 = min(max(float(word[2]), 0.0), unrotated_width) / unrotated_width
            y1 = min(max(float(word[3]), 0.0), unrotated_height) / unrotated_height
            text_area += max(x1 - x0, 0.0) * max(y1 - y0, 0.0)
            # How far the word reaches in from its nearest page edge.
            edge_depth = max(edge_depth, min(y1, 1.0 - y0, x1, 1.0 - x0))
        return NativeExtractionCandidate(
            page_index=page_index,
            page_id=f"page-{page_index}",
            text=text,
            items=tuple(items),
            image_count=len(images),
            has_full_page_image=full_page,
            suspicious_text=bool(_SUSPICIOUS_RE.search(text)),
            geometry=PageGeometry(float(page.rect.width), float(page.rect.height), int(getattr(page, "rotation", 0) or 0)),
            largest_image_ratio=largest_image,
            native_text_area_ratio=text_area,
            native_text_edge_depth=edge_depth if items else 1.0,
        )


class NativeValidator:
    def validate(self, candidate: NativeExtractionCandidate) -> NativeValidationResult:
        text = candidate.text.strip()
        if not text:
            if candidate.image_count:
                return NativeValidationResult(
                    NativeDecision.VISUAL_OCR_REQUIRED,
                    PageContentClassification.IMAGE_SCAN,
                    ("NO_NATIVE_TEXT", "IMAGE_CONTENT_PRESENT"),
                )
            return NativeValidationResult(NativeDecision.TRUST_NATIVE, PageContentClassification.BLANK, ("NO_CONTENT",))
        if len(text) <= 3 and candidate.image_count:
            return NativeValidationResult(
                NativeDecision.VISUAL_OCR_REQUIRED,
                PageContentClassification.NEAR_BLANK,
                ("NEAR_BLANK_TEXT", "IMAGE_CONTENT_PRESENT"),
            )
        if candidate.suspicious_text:
            return NativeValidationResult(
                NativeDecision.VISUAL_OCR_REQUIRED,
                PageContentClassification.SUSPICIOUS_TEXT_LAYER,
                ("SUSPICIOUS_UNICODE",),
            )
        if _is_scan_with_marginal_text(candidate, text):
            return NativeValidationResult(
                NativeDecision.VISUAL_OCR_REQUIRED,
                PageContentClassification.IMAGE_SCAN,
                ("SCAN_IMAGE_WITH_MARGINAL_NATIVE_TEXT",),
            )
        if candidate.has_full_page_image:
            return NativeValidationResult(
                NativeDecision.MIXED_OR_REGION_REVIEW,
                PageContentClassification.MIXED,
                ("FULL_PAGE_IMAGE_WITH_NATIVE_TEXT",),
            )
        if candidate.image_count:
            return NativeValidationResult(
                NativeDecision.MIXED_OR_REGION_REVIEW,
                PageContentClassification.MIXED,
                ("NATIVE_TEXT_AND_IMAGES",),
            )
        return NativeValidationResult(NativeDecision.TRUST_NATIVE, PageContentClassification.TEXT_NATIVE, ("NATIVE_TEXT_VALIDATED",))


def _is_scan_with_marginal_text(candidate: NativeExtractionCandidate, text: str) -> bool:
    """A page-sized scan image whose only native text is a short margin stamp."""
    return (
        bool(candidate.image_count)
        and len("".join(text.split())) <= SCAN_WATERMARK_MAX_CHARS
        and candidate.native_text_edge_depth <= SCAN_WATERMARK_EDGE_BAND
        and candidate.native_text_area_ratio < SCAN_WATERMARK_MAX_TEXT_AREA
        and candidate.largest_image_ratio >= SCAN_WATERMARK_MIN_IMAGE_RATIO
    )
