"""Scanner-app watermark: page classification and repeated-stamp removal."""

from __future__ import annotations

import io
from pathlib import Path

import pymupdf as fitz
from PIL import Image, ImageDraw, ImageFont

from platen_document import DocumentProcessor
from platen_document.engine.contracts import (
    OCRLine,
    OCRToken,
    PageContentClassification,
    PageGeometry,
    PageProcessingSource,
    PageResult,
    PageStatus,
    Rect,
)
from platen_document.engine.native import NativeExtractionCandidate, NativeExtractor, NativeValidator
from platen_document.engine.watermark import PageMarks, drop_watermark_tokens, repeated_watermark_boxes

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
STAMP = "ScanApp Pro"
WIDTH, HEIGHT = 595.0, 842.0


def _png(image: Image.Image) -> bytes:
    encoded = io.BytesIO()
    image.save(encoded, format="PNG")
    return encoded.getvalue()


def _scan_image(lines: list[str]) -> bytes:
    image = Image.new("RGB", (1240, 1754), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(FONT, 44)
    for index, text in enumerate(lines):
        draw.text((120, 200 + index * 110), text, fill="black", font=font)
    return _png(image)


def _logo() -> bytes:
    image = Image.new("RGB", (120, 120), (40, 90, 200))
    ImageDraw.Draw(image).ellipse((20, 20, 100, 100), fill="white")
    return _png(image)


def _stamp(page: fitz.Page, text: str = STAMP, *, logo: bool = True) -> None:
    """A scanner-app stamp: small logo image and short native text in the bottom-right corner."""
    if logo:
        page.insert_image(fitz.Rect(WIDTH - 112, HEIGHT - 31, WIDTH - 90, HEIGHT - 9), stream=_logo())
    page.insert_text((WIDTH - 87, HEIGHT - 14), text, fontsize=11)


def _scan_page(document: fitz.Document, lines: list[str], *, landscape: bool = False) -> fitz.Page:
    width, height = (HEIGHT, WIDTH) if landscape else (WIDTH, HEIGHT)
    page = document.new_page(width=width, height=height)
    # The scan covers about 92% of the page, like a phone scan with a margin.
    page.insert_image(fitz.Rect(width * 0.02, height * 0.02, width * 0.98, height * 0.98), stream=_scan_image(lines))
    return page


def _classify(page: fitz.Page) -> tuple[PageContentClassification, tuple[str, ...], NativeExtractionCandidate]:
    candidate = NativeExtractor().extract(page, page.number)
    decision = NativeValidator().validate(candidate)
    return decision.classification, decision.reasons, candidate


def _watermarked_scan(path: Path, pages: int, *, stamp_logo: bool = True, stamp_text: str = STAMP) -> Path:
    with fitz.open() as document:
        for index in range(pages):
            page = _scan_page(document, [f"Quarterly review section {index + 1}", "The committee agreed the budget."])
            _stamp(page, stamp_text, logo=stamp_logo)
        document.save(str(path))
    return path


def _markdown_pages(path: Path) -> tuple[list[str], list[str]]:
    processor = DocumentProcessor()
    result = processor.extract_document(path, language="eng")
    markdown = processor.to_markdown(result, emit_page_breaks=True)
    return [page.classification for page in result.pages], markdown.split("<!-- pagebreak -->")


# --- classification -------------------------------------------------------


def test_one_page_watermarked_scan_is_an_image_scan_and_keeps_its_text_layer() -> None:
    with fitz.open() as document:
        page = _scan_page(document, ["Scanned body text"])
        _stamp(page)
        classification, reasons, candidate = _classify(page)
    assert classification is PageContentClassification.IMAGE_SCAN
    assert reasons == ("SCAN_IMAGE_WITH_MARGINAL_NATIVE_TEXT",)
    # The native text is not discarded; only the page's class changes.
    assert STAMP in candidate.text


def test_scanned_page_with_only_a_page_number_is_an_image_scan() -> None:
    with fitz.open() as document:
        page = _scan_page(document, ["Scanned body text"])
        page.insert_text((WIDTH / 2 - 20, HEIGHT - 16), "Page 3", fontsize=11)
        classification, _, _ = _classify(page)
    assert classification is PageContentClassification.IMAGE_SCAN


def test_landscape_watermarked_scan_is_an_image_scan() -> None:
    with fitz.open() as document:
        page = _scan_page(document, ["Scanned body text"], landscape=True)
        _stamp(page)
        classification, _, _ = _classify(page)
    assert classification is PageContentClassification.IMAGE_SCAN


def _photo_page(document: fitz.Document, caption: str, *, photo_height: float, caption_y: float) -> fitz.Page:
    photo = Image.linear_gradient("L").resize((600, 600)).convert("RGB")
    page = document.new_page(width=WIDTH, height=HEIGHT)
    page.insert_image(fitz.Rect(0, 20, WIDTH, 20 + photo_height), stream=_png(photo), keep_proportion=False)
    page.insert_text((220, caption_y), caption, fontsize=12)
    return page


def test_born_digital_photo_page_with_short_bottom_caption_counts_as_scan() -> None:
    # Documented decision: a near-full-page picture whose only text is a short
    # caption in the bottom band is treated like the same picture without a
    # caption (already IMAGE_SCAN). Its text is not lost: MIXED pages already
    # take their text from OCR of the rendered page, which shows the caption.
    with fitz.open() as document:
        page = _photo_page(document, "Fig. 1 Harbour", photo_height=0.76 * HEIGHT, caption_y=HEIGHT - 22)
        classification, _, _ = _classify(page)
    assert classification is PageContentClassification.IMAGE_SCAN


def test_born_digital_photo_pages_outside_the_rule_stay_mixed() -> None:
    cases = (
        ("Figure 1. The harbour at dawn", 0.76, HEIGHT - 22),  # caption over 20 characters
        ("Fig. 1 Harbour", 0.55, HEIGHT - 22),  # picture under 70% of the page
        ("Fig. 1 Harbour", 0.76, 0.86 * HEIGHT),  # caption outside the 6% edge band
    )
    results = []
    for caption, photo_share, caption_y in cases:
        with fitz.open() as document:
            page = _photo_page(document, caption, photo_height=photo_share * HEIGHT, caption_y=caption_y)
            results.append(_classify(page)[0])
    assert results == [PageContentClassification.MIXED] * 3


def test_hand_built_candidate_without_layout_facts_keeps_its_earlier_class() -> None:
    candidate = NativeExtractionCandidate(
        page_index=0, page_id="page-0", text="ScanApp", items=(), image_count=1,
        has_full_page_image=False, suspicious_text=False, geometry=PageGeometry(WIDTH, HEIGHT),
    )
    assert NativeValidator().validate(candidate).classification is PageContentClassification.MIXED


# --- repeated stamp detection -----------------------------------------------

_SPAN = (WIDTH - 87, HEIGHT - 25, WIDTH - 21, HEIGHT - 11)
_LOGO = (WIDTH - 112, HEIGHT - 31, WIDTH - 90, HEIGHT - 9)


def _marks(text: str = "scanapp pro", *, logo: bool = True, dx: float = 0.0, landscape: bool = False) -> PageMarks:
    width, height = (HEIGHT, WIDTH) if landscape else (WIDTH, HEIGHT)
    shift_x, shift_y = width - WIDTH, height - HEIGHT
    span = (_SPAN[0] + shift_x + dx, _SPAN[1] + shift_y, _SPAN[2] + shift_x + dx, _SPAN[3] + shift_y)
    image = (_LOGO[0] + shift_x + dx, _LOGO[1] + shift_y, _LOGO[2] + shift_x + dx, _LOGO[3] + shift_y)
    return PageMarks(width, height, ((text, span),), (image,) if logo else ())


def test_documents_under_three_pages_never_trigger() -> None:
    assert repeated_watermark_boxes([_marks(), _marks()]) == {}
    assert repeated_watermark_boxes([_marks()]) == {}


def test_stamp_on_three_pages_is_found_with_its_logo_box() -> None:
    boxes = repeated_watermark_boxes([_marks(), _marks(), _marks()])
    assert sorted(boxes) == [0, 1, 2]
    assert all(len(page_boxes) == 2 for page_boxes in boxes.values())


def test_stamp_needs_sixty_percent_of_the_pages() -> None:
    empty = PageMarks(WIDTH, HEIGHT)
    assert sorted(repeated_watermark_boxes([_marks(), _marks(), _marks(), empty, empty])) == [0, 1, 2]
    assert repeated_watermark_boxes([_marks(), _marks(), _marks(), empty, empty, empty]) == {}


def test_repeated_footer_text_without_a_logo_is_not_a_stamp() -> None:
    pages = [_marks("acme holdings ltd", logo=False) for _ in range(4)]
    assert repeated_watermark_boxes(pages) == {}


def test_moved_or_changing_text_is_not_a_stamp() -> None:
    # 1% of the page's shorter side is about 6 points.
    assert repeated_watermark_boxes([_marks(), _marks(dx=-9.0), _marks(dx=-18.0)]) == {}
    assert repeated_watermark_boxes([_marks(f"page {n}") for n in range(1, 5)]) == {}


def test_stamp_matches_across_portrait_and_landscape_pages() -> None:
    boxes = repeated_watermark_boxes([_marks(), _marks(landscape=True), _marks(landscape=True)])
    assert sorted(boxes) == [0, 1, 2]


def _token(token_id: str, text: str, x: float, y: float, line_id: str) -> OCRToken:
    return OCRToken(id=token_id, text=text, bbox=Rect(x, y, 40, 12), line_id=line_id, block_id="b0")


def test_drop_watermark_tokens_removes_only_tokens_inside_the_boxes() -> None:
    tokens = (
        _token("t0", "Body", 60, 100, "l0"),
        _token("t1", "text", 110, 100, "l0"),
        _token("t2", "Footer", 60, HEIGHT - 24, "l1"),
        _token("t3", "ScanApp", WIDTH - 85, HEIGHT - 24, "l1"),
        _token("t4", "Pro", WIDTH - 45, HEIGHT - 24, "l2"),
    )
    lines = (
        OCRLine("l0", "Body text", Rect(60, 100, 90, 12), ("t0", "t1")),
        OCRLine("l1", "Footer ScanApp", Rect(60, HEIGHT - 24, WIDTH - 105, 12), ("t2", "t3")),
        OCRLine("l2", "Pro", Rect(WIDTH - 45, HEIGHT - 24, 40, 12), ("t4",)),
    )
    page = PageResult(
        page_index=0, page_id="page-0", geometry=PageGeometry(WIDTH, HEIGHT),
        content_classification=PageContentClassification.IMAGE_SCAN,
        processing_source=PageProcessingSource.OCR_RECOGNITION, status=PageStatus.SUCCESS,
        text="Body text\nFooter ScanApp\nPro", tokens=tokens, lines=lines,
        reading_order=tuple(token.id for token in tokens),
    )
    cleaned, removed = drop_watermark_tokens(page, (_SPAN, _LOGO))
    assert removed == 1
    assert [token.id for token in cleaned.tokens] == ["t0", "t1", "t2"]
    assert [(line.id, line.text) for line in cleaned.lines] == [("l0", "Body text"), ("l1", "Footer")]
    assert cleaned.reading_order == ("t0", "t1", "t2")
    assert drop_watermark_tokens(page, ()) == (page, 0)


# --- end to end (real OCR) ----------------------------------------------------


def test_repeated_stamp_is_removed_from_a_three_page_scan(tmp_path: Path) -> None:
    classes, pages = _markdown_pages(_watermarked_scan(tmp_path / "three.pdf", 3))
    assert classes == ["IMAGE_SCAN"] * 3
    assert all("committee agreed" in page for page in pages)
    assert not any("ScanApp" in page for page in pages)


def test_two_page_watermarked_scan_keeps_its_stamp(tmp_path: Path) -> None:
    classes, pages = _markdown_pages(_watermarked_scan(tmp_path / "two.pdf", 2))
    assert classes == ["IMAGE_SCAN"] * 2
    assert all("ScanApp" in page for page in pages)


def test_company_footer_on_every_scanned_page_is_kept(tmp_path: Path) -> None:
    path = _watermarked_scan(tmp_path / "company.pdf", 3, stamp_logo=False, stamp_text="Acme Holdings")
    classes, pages = _markdown_pages(path)
    assert classes == ["IMAGE_SCAN"] * 3
    assert all("Acme Holdings" in page for page in pages)


def test_page_number_on_a_scan_is_still_read(tmp_path: Path) -> None:
    path = tmp_path / "numbered.pdf"
    with fitz.open() as document:
        for number in (1, 2, 3):
            page = _scan_page(document, ["The committee agreed the budget."])
            page.insert_text((WIDTH / 2 - 20, HEIGHT - 16), f"Page {number}", fontsize=11)
        document.save(str(path))
    classes, pages = _markdown_pages(path)
    assert classes == ["IMAGE_SCAN"] * 3
    assert [f"Page {number}" in page for number, page in zip((1, 2, 3), pages)] == [True] * 3


def test_photo_page_caption_is_still_read_and_makes_no_table(tmp_path: Path) -> None:
    path = tmp_path / "photo.pdf"
    with fitz.open() as document:
        _photo_page(document, "Fig. 1 Harbour", photo_height=0.76 * HEIGHT, caption_y=HEIGHT - 22)
        document.save(str(path))
    processor = DocumentProcessor()
    result = processor.extract_document(path, language="eng")
    assert result.pages[0].classification == "IMAGE_SCAN"
    assert "Harbour" in processor.to_markdown(result)
    assert not any(element.type.value == "TABLE" for element in result.pages[0].elements)
