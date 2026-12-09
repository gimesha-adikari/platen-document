"""Ruled-table detector on synthetic rasters (no OCR, no private documents)."""

from __future__ import annotations

import random
import time

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from platen_document.engine.ruled_tables import (
    RuledTableDetection,
    detect_ruled_tables,
    erase_segments,
    estimate_skew,
    binarize,
    otsu_threshold,
)

# A 200 dpi A4 raster.
PAGE = (1654, 2339)
_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _font(size: int = 30) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_FONT, size)


def _page() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGB", PAGE, "white")
    return image, ImageDraw.Draw(image)


def _prose(draw: ImageDraw.ImageDraw, top: int, lines: int = 4, left: int = 150) -> None:
    for index in range(lines):
        draw.text((left, top + index * 48), "The quick brown fox jumps over the lazy dog again.", fill="black", font=_font(30))


def _grid(
    draw: ImageDraw.ImageDraw,
    xs: tuple[int, ...],
    ys: tuple[int, ...],
    *,
    width: int = 3,
    outer_vertical: bool = True,
    text: bool = True,
) -> None:
    for x in xs if outer_vertical else xs[1:-1]:
        draw.line((x, ys[0], x, ys[-1]), fill="black", width=width)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill="black", width=width)
    if text:
        for row in range(len(ys) - 1):
            for column in range(len(xs) - 1):
                draw.text((xs[column] + 14, ys[row] + 14), f"R{row}C{column}", fill="black", font=_font(28))


def _shape(detection: RuledTableDetection) -> list[tuple[int, int]]:
    return [(grid.row_count, grid.column_count) for grid in detection.grids]


def test_clean_table_is_found_with_cells() -> None:
    image, draw = _page()
    _prose(draw, 150)
    xs, ys = (150, 600, 1000, 1500), (500, 580, 660, 740, 820)
    _grid(draw, xs, ys)
    _prose(draw, 950)
    detection = detect_ruled_tables(image)
    assert _shape(detection) == [(4, 3)]
    grid = detection.grids[0]
    assert len(grid.cells) == 12
    assert all(abs(a - b) <= 3 for a, b in zip(grid.column_edges, xs))
    assert all(abs(a - b) <= 3 for a, b in zip(grid.row_edges, ys))
    assert detection.skew_degrees == 0.0
    # Segments for erasure cover every drawn rule.
    assert sum(segment.orientation == "h" for segment in detection.segments) == 5
    assert sum(segment.orientation == "v" for segment in detection.segments) == 4


def test_noisy_scan_with_dropouts_is_found() -> None:
    image, draw = _page()
    xs, ys = (200, 700, 1200, 1450), (400, 490, 580, 670)
    _grid(draw, xs, ys, width=2)
    rng = random.Random(7)
    # Scanner dropouts: short white gaps in the rules.
    for y in ys:
        for _ in range(6):
            x = rng.randint(xs[0] + 20, xs[-1] - 20)
            draw.rectangle((x, y - 3, x + rng.randint(3, 8), y + 3), fill="white")
    for x in xs:
        x_gap_y = rng.randint(ys[0] + 10, ys[-1] - 20)
        draw.rectangle((x - 3, x_gap_y, x + 3, x_gap_y + 5), fill="white")
    # Speckle noise and a soft blur.
    pixels = image.load()
    for _ in range(20000):
        pixels[rng.randrange(PAGE[0]), rng.randrange(PAGE[1])] = (0, 0, 0)
    image = image.filter(ImageFilter.GaussianBlur(0.8))
    detection = detect_ruled_tables(image)
    assert _shape(detection) == [(3, 3)]


def test_one_degree_skew_is_corrected() -> None:
    image, draw = _page()
    _prose(draw, 150, lines=6)
    xs, ys = (200, 700, 1100, 1450), (600, 690, 780, 870, 960)
    _grid(draw, xs, ys)
    _prose(draw, 1100, lines=8)
    skewed = image.rotate(1.0, resample=Image.Resampling.BICUBIC, fillcolor="white")
    detection = detect_ruled_tables(skewed)
    assert abs(detection.skew_degrees + 1.0) <= 0.15
    assert _shape(detection) == [(4, 3)]
    # The grid frame maps back onto the skewed image: the top-left corner of
    # the grid lies where the drawn corner was rotated to.
    grid = detection.grids[0]
    x, y = detection.to_image_frame(grid.bbox[0], grid.bbox[1])
    expected = Image.new("L", PAGE, 0)
    ImageDraw.Draw(expected).ellipse((xs[0] - 2, ys[0] - 2, xs[0] + 2, ys[0] + 2), fill=255)
    box = expected.rotate(1.0, resample=Image.Resampling.NEAREST).getbbox()
    assert box is not None
    assert abs(x - (box[0] + box[2]) / 2) <= 8 and abs(y - (box[1] + box[3]) / 2) <= 8


def test_grid_frame_round_trip() -> None:
    detection = RuledTableDetection(1000, 800, skew_degrees=1.5)
    x, y = detection.to_grid_frame(123.0, 456.0)
    back = detection.to_image_frame(x, y)
    assert abs(back[0] - 123.0) < 1e-9 and abs(back[1] - 456.0) < 1e-9


def test_table_without_outer_vertical_border_gets_synthetic_border() -> None:
    image, draw = _page()
    xs, ys = (200, 800, 1400), (500, 580, 660, 740, 820)
    _grid(draw, xs, ys, outer_vertical=False)
    detection = detect_ruled_tables(image)
    assert _shape(detection) == [(4, 2)]
    assert detection.grids[0].synthesized_borders == 2
    assert not any(segment.synthetic for segment in detection.segments)


def test_two_tables_on_one_page() -> None:
    image, draw = _page()
    _grid(draw, (150, 600, 1000), (300, 380, 460, 540))
    _prose(draw, 640)
    _grid(draw, (300, 700, 1100, 1500), (1100, 1180, 1260))
    detection = detect_ruled_tables(image)
    assert _shape(detection) == [(3, 2), (2, 3)]


def test_boxed_paragraph_is_not_a_table() -> None:
    image, draw = _page()
    draw.rectangle((150, 400, 1500, 800), outline="black", width=3)
    _prose(draw, 450, lines=6, left=200)
    # A boxed paragraph with a rule under its heading is still one column.
    draw.rectangle((150, 1000, 1500, 1400), outline="black", width=3)
    draw.line((150, 1080, 1500, 1080), fill="black", width=3)
    _prose(draw, 1100, lines=5, left=200)
    detection = detect_ruled_tables(image)
    assert detection.grids == ()
    reasons = dict(detection.rejected)
    assert reasons.get("single_frame", 0) + reasons.get("single_column", 0) == 2


def test_underline_and_signature_line_are_ignored() -> None:
    image, draw = _page()
    draw.text((150, 400), "Applicant name", fill="black", font=_font(32))
    draw.line((150, 445, 600, 445), fill="black", width=3)  # underline
    draw.text((150, 1500), "Signature", fill="black", font=_font(30))
    draw.line((350, 1530, 900, 1530), fill="black", width=2)  # signature line
    draw.line((1100, 1530, 1500, 1530), fill="black", width=2)  # date line
    detection = detect_ruled_tables(image)
    assert detection.grids == ()
    assert detection.segments == ()


def test_highlight_rectangles_do_not_create_or_break_tables() -> None:
    image, draw = _page()
    _prose(draw, 200, lines=6)
    overlay = Image.new("RGB", PAGE, "white")
    overlay_draw = ImageDraw.Draw(overlay)
    overlay_draw.rectangle((140, 195, 1100, 290), fill=(255, 240, 60))  # yellow
    overlay_draw.rectangle((140, 340, 1100, 390), fill=(120, 120, 120))  # dark grey band
    xs, ys = (200, 700, 1300), (700, 790, 880, 970)
    _grid(draw, xs, ys)
    overlay_draw.rectangle((205, 795, 1295, 875), fill=(140, 230, 140))  # green row
    highlighted = ImageChops.multiply(image, overlay)
    detection = detect_ruled_tables(highlighted)
    assert _shape(detection) == [(3, 2)]


def test_table_split_by_page_edge_keeps_its_columns() -> None:
    image, draw = _page()
    xs = (200, 700, 1200, 1450)
    ys = (2000, 2090, 2180, 2270)
    for x in xs:
        draw.line((x, ys[0], x, PAGE[1] - 1), fill="black", width=3)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill="black", width=3)
    detection = detect_ruled_tables(image)
    assert len(detection.grids) == 1
    grid = detection.grids[0]
    assert grid.column_count == 3
    assert grid.row_count >= 3


def test_merged_cell_from_missing_inner_rule() -> None:
    image, draw = _page()
    xs, ys = (200, 600, 1000, 1400), (500, 580, 660, 740)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill="black", width=3)
    for x in (xs[0], xs[-1]):
        draw.line((x, ys[0], x, ys[-1]), fill="black", width=3)
    # Inner verticals do not cross the first row: it is one merged cell.
    for x in xs[1:-1]:
        draw.line((x, ys[1], x, ys[-1]), fill="black", width=3)
    detection = detect_ruled_tables(image)
    assert _shape(detection) == [(3, 3)]
    first_row = [cell for cell in detection.grids[0].cells if cell.row == 0]
    assert len(first_row) == 1 and first_row[0].column_span == 3


def test_digit_boxes_are_not_a_table() -> None:
    image, draw = _page()
    # Two rows of small character boxes, as on ID-number fields.
    for row in range(2):
        for column in range(13):
            x, y = 300 + column * 22, 600 + row * 22
            draw.rectangle((x, y, x + 22, y + 22), outline="black", width=2)
    detection = detect_ruled_tables(image)
    assert detection.grids == ()


def test_erase_segments_whitens_rules_only() -> None:
    image, draw = _page()
    xs, ys = (200, 700, 1200), (500, 580, 660)
    _grid(draw, xs, ys, text=False)
    draw.text((230, 520), "KEEP", fill="black", font=_font(30))
    detection = detect_ruled_tables(image)
    erased = erase_segments(image, detection).convert("L")
    assert erased.crop((xs[0] - 4, ys[0] - 4, xs[-1] + 4, ys[0] + 4)).getextrema()[0] >= 250
    assert erased.crop((230, 520, 330, 560)).getextrema()[0] < 100


def test_otsu_and_skew_helpers_are_stable_on_blank_pages() -> None:
    blank = Image.new("L", (800, 1000), 255)
    assert 64 <= otsu_threshold(blank) <= 200
    assert estimate_skew(binarize(blank, 128)) == 0.0
    assert detect_ruled_tables(blank.convert("RGB")).grids == ()


def test_detector_time_per_page_is_bounded() -> None:
    image, draw = _page()
    _prose(draw, 150, lines=10)
    _grid(draw, (150, 600, 1000, 1500), (700, 780, 860, 940, 1020))
    _prose(draw, 1100, lines=20)
    detect_ruled_tables(image)
    started = time.process_time()
    for _ in range(3):
        detect_ruled_tables(image)
    per_page = (time.process_time() - started) / 3
    # Budget is ~0.4 s CPU per 200 dpi page; allow slack for slow CI hosts.
    assert per_page < 1.0
