"""Hostile and pathological rasters for the ruled-table detector.

Page rasters come from untrusted uploads. The detector must never raise into
the page pipeline, must bound its work, and must report a capped or failed
run as counts only. Synthetic images only; no private documents.
"""

from __future__ import annotations

import random
import re
import time
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from platen_document.engine import ruled_tables as rt
from platen_document.engine import table_ocr
from platen_document.engine.contracts import PageContentClassification, PageGeometry, PageProcessingSource, PageResult, PageStatus
from platen_document.engine.ruled_tables import RuledCell, RuledTableDetection, RuledTableGrid, detect_ruled_tables
from platen_document.engine.structured import _OCRLayoutLine, _ocr_structured_elements, _ruled_ocr_tables

# A 200 dpi A4 raster, as in test_ruled_tables.
PAGE = (1654, 2339)
# The detector's own wall budget plus slack for slow CI hosts. Pillow work
# before the first budget check (grayscale, reduction, skew) is bounded by
# MAX_ANALYSIS_PIXELS and MAX_PROCESSING_DIMENSION.
WALL_BOUND_SECONDS = rt.DEFAULT_TIME_BUDGET_SECONDS + 2.0


def _table(image: Image.Image, xs: tuple[int, ...] = (200, 700, 1200, 1450), ys: tuple[int, ...] = (500, 600, 700, 800)) -> Image.Image:
    draw = ImageDraw.Draw(image)
    fill = 0 if image.mode in {"L", "1"} else (0, 0, 0)
    for x in xs:
        draw.line((x, ys[0], x, ys[-1]), fill=fill, width=3)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill=fill, width=3)
    return image


def _noise() -> Image.Image:
    return Image.frombytes("L", PAGE, random.Random(7).randbytes(PAGE[0] * PAGE[1]))


def _checkerboard(square: int) -> Image.Image:
    image = Image.new("L", PAGE, 255)
    draw = ImageDraw.Draw(image)
    for y in range(0, PAGE[1], square):
        for x in range((y // square) % 2 * square, PAGE[0], 2 * square):
            draw.rectangle((x, y, x + square - 1, y + square - 1), fill=0)
    return image


def _hatch() -> Image.Image:
    image = Image.new("L", PAGE, 255)
    draw = ImageDraw.Draw(image)
    for offset in range(-PAGE[1], PAGE[0], 6):
        draw.line((offset, 0, offset + PAGE[1], PAGE[1]), fill=0, width=2)
    return image


def _many_rules() -> Image.Image:
    # 520 one-pixel horizontal rules, 4 px apart, crossed by 5 verticals.
    image = Image.new("L", PAGE, 255)
    draw = ImageDraw.Draw(image)
    for index in range(520):
        y = 100 + index * 4
        draw.line((80, y, PAGE[0] - 80, y), fill=0, width=1)
    for x in range(80, PAGE[0] - 79, (PAGE[0] - 160) // 4):
        draw.line((x, 100, x, 100 + 519 * 4), fill=0, width=1)
    return image


def _graph_paper() -> Image.Image:
    image = Image.new("L", PAGE, 255)
    draw = ImageDraw.Draw(image)
    for y in range(20, PAGE[1] - 20, 12):
        draw.line((20, y, PAGE[0] - 20, y), fill=0, width=1)
    for x in range(20, PAGE[0] - 20, 12):
        draw.line((x, 20, x, PAGE[1] - 20), fill=0, width=1)
    return image


def _transparent_rgba() -> Image.Image:
    lines = _table(Image.new("L", PAGE, 255))
    image = Image.new("RGBA", PAGE, (0, 0, 0, 0))
    image.paste(Image.new("RGBA", PAGE, (0, 0, 0, 255)), mask=lines.point(lambda value: 255 - value))
    return image


def _skewed_gradient() -> Image.Image:
    gradient = Image.linear_gradient("L").resize(PAGE).rotate(17, fillcolor=128)
    noise = Image.frombytes("L", PAGE, random.Random(3).randbytes(PAGE[0] * PAGE[1]))
    return Image.blend(gradient, noise, 0.25).convert("RGB")


PATHOLOGICAL = {
    "pure_noise": _noise,
    "all_black": lambda: Image.new("RGB", PAGE, "black"),
    "checkerboard_8px": lambda: _checkerboard(8),
    "checkerboard_40px": lambda: _checkerboard(40),
    "dense_hatch": _hatch,
    "520_thin_rules": _many_rules,
    "graph_paper_12px": _graph_paper,
    "one_pixel": lambda: Image.new("RGB", (1, 1), "black"),
    "zero_size": lambda: Image.new("L", (0, 0)),
    "strip_10000x10": lambda: Image.new("L", (10000, 10), 0),
    "strip_10x10000": lambda: Image.new("L", (10, 10000), 0),
    "palette": lambda: _table(Image.new("RGB", PAGE, "white")).convert("P"),
    "palette_transparency": lambda: _palette_with_transparent_background(),
    "rgba_transparent": _transparent_rgba,
    "grayscale": lambda: _table(Image.new("L", PAGE, 255)),
    "grayscale_alpha": lambda: _table(Image.new("L", PAGE, 255)).convert("LA"),
    "bilevel": lambda: _table(Image.new("L", PAGE, 255)).convert("1"),
    "int32": lambda: _table(Image.new("L", PAGE, 255)).convert("I"),
    "float": lambda: _table(Image.new("L", PAGE, 255)).convert("F"),
    "cmyk": lambda: _table(Image.new("RGB", PAGE, "white")).convert("CMYK"),
    "lab": lambda: _table(Image.new("RGB", PAGE, "white")).convert("LAB"),
    "skewed_gradient_photo": _skewed_gradient,
}


def _palette_with_transparent_background() -> Image.Image:
    # Index 2 is black but transparent: the background is paper, not ink.
    image = Image.new("P", PAGE, 2)
    image.putpalette([0, 0, 0, 255, 255, 255, 0, 0, 0])
    image.info["transparency"] = 2
    draw = ImageDraw.Draw(image)
    xs, ys = (200, 700, 1200, 1450), (500, 600, 700, 800)
    for x in xs:
        draw.line((x, ys[0], x, ys[-1]), fill=0, width=3)
    for y in ys:
        draw.line((xs[0], y, xs[-1], y), fill=0, width=3)
    return image


@pytest.mark.parametrize("name", sorted(PATHOLOGICAL))
def test_pathological_raster_never_raises_and_is_bounded(name: str) -> None:
    image = PATHOLOGICAL[name]()
    started = time.monotonic()
    detection = detect_ruled_tables(image)
    elapsed = time.monotonic() - started
    assert isinstance(detection, RuledTableDetection)
    assert elapsed < WALL_BOUND_SECONDS, f"{name}: {elapsed:.2f}s"
    assert set(detection.limits) <= {rt.LIMIT_PIXELS, rt.LIMIT_SEGMENTS, rt.LIMIT_TABLES, rt.LIMIT_CELLS, rt.LIMIT_TIME, rt.LIMIT_ERROR}
    if set(detection.limits) - {rt.LIMIT_PIXELS}:
        assert detection.grids == () and detection.segments == ()
    assert len(detection.grids) <= rt.MAX_TABLES
    assert sum(len(grid.cells) for grid in detection.grids) <= rt.MAX_CELLS


@pytest.mark.parametrize("name", ["pure_noise", "all_black", "checkerboard_8px", "dense_hatch", "graph_paper_12px", "skewed_gradient_photo", "one_pixel", "zero_size", "strip_10000x10"])
def test_non_table_rasters_yield_no_grids(name: str) -> None:
    assert detect_ruled_tables(PATHOLOGICAL[name]()).grids == ()


def test_520_rule_page_hits_the_segment_cap() -> None:
    detection = detect_ruled_tables(_many_rules(), time_budget=None)
    assert detection.limits == (rt.LIMIT_SEGMENTS,)
    assert detection.grids == ()


@pytest.mark.parametrize("name", ["palette", "palette_transparency", "rgba_transparent", "grayscale", "grayscale_alpha", "bilevel", "int32", "float", "cmyk", "lab"])
def test_table_is_found_in_other_pixel_modes(name: str) -> None:
    detection = detect_ruled_tables(PATHOLOGICAL[name](), time_budget=None)
    assert [(grid.row_count, grid.column_count) for grid in detection.grids] == [(3, 3)]
    assert detection.limits == ()


def test_very_large_raster_is_reduced_and_still_detected() -> None:
    # 5000 x 4000 = 20 MP, above MAX_ANALYSIS_PIXELS (the pipeline caps at 10 MP).
    image = _table(Image.new("L", (5000, 4000), 255), xs=(500, 2000, 3500, 4500), ys=(800, 1100, 1400, 1700))
    detection = detect_ruled_tables(image, time_budget=None)
    assert detection.limits == (rt.LIMIT_PIXELS,)
    assert (detection.image_width, detection.image_height) == (5000, 4000)
    assert [(grid.row_count, grid.column_count) for grid in detection.grids] == [(3, 3)]
    left, top, right, bottom = detection.grids[0].bbox
    assert abs(left - 500) <= 12 and abs(top - 800) <= 12 and abs(right - 4500) <= 12 and abs(bottom - 1700) <= 12


@pytest.mark.parametrize("error", [RuntimeError("boom"), MemoryError(), ZeroDivisionError(), RecursionError()])
def test_internal_error_returns_no_grids(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(rt, "_line_bands", explode)
    detection = detect_ruled_tables(_table(Image.new("RGB", PAGE, "white")))
    assert detection.grids == () and detection.limits == (rt.LIMIT_ERROR,)
    assert (detection.image_width, detection.image_height) == PAGE


def test_unreadable_image_object_returns_no_grids() -> None:
    detection = detect_ruled_tables(object())  # type: ignore[arg-type]
    assert detection.grids == () and detection.limits == (rt.LIMIT_ERROR,)


def test_time_budget_overrun_returns_no_grids() -> None:
    detection = detect_ruled_tables(_table(Image.new("RGB", PAGE, "white")), time_budget=0.0)
    assert detection.grids == () and detection.limits == (rt.LIMIT_TIME,)


@pytest.mark.parametrize(
    ("constant", "value", "limit"),
    [
        ("MAX_SEGMENTS", 3, rt.LIMIT_SEGMENTS),
        ("MAX_RAW_BANDS", 2, rt.LIMIT_SEGMENTS),
        ("MAX_LINE_GROUPS", 0, rt.LIMIT_TABLES),
        ("MAX_TABLES", 1, rt.LIMIT_TABLES),
        ("MAX_CELLS", 8, rt.LIMIT_CELLS),
    ],
)
def test_work_caps_end_detection_with_a_named_limit(monkeypatch: pytest.MonkeyPatch, constant: str, value: int, limit: str) -> None:
    image = _table(Image.new("RGB", PAGE, "white"))
    _table(image, ys=(1200, 1300, 1400, 1500))
    baseline = detect_ruled_tables(image, time_budget=None)
    assert len(baseline.grids) == 2 and baseline.limits == ()
    monkeypatch.setattr(rt, constant, value)
    detection = detect_ruled_tables(image, time_budget=None)
    assert detection.grids == () and detection.segments == ()
    assert detection.limits == (limit,)


def test_caps_do_not_change_a_normal_page() -> None:
    image = _table(Image.new("RGB", PAGE, "white"))
    assert detect_ruled_tables(image) == detect_ruled_tables(image, time_budget=None)


def test_prepare_table_ocr_survives_an_erase_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    # Long rules across the page trigger the historical long-line erase too.
    image = _table(Image.new("RGB", PAGE, "white"), xs=(100, 600, 1100, 1550), ys=(400, 700, 1000, 1300))

    def explode(*args: object, **kwargs: object) -> None:
        raise ValueError("bad mode")

    monkeypatch.setattr(table_ocr, "erase_segments", explode)
    preparation = table_ocr.prepare_table_ocr(image)
    assert preparation.ruled_tables.grids
    assert preparation.image.size == image.size


# -- structured integration --------------------------------------------------------------

def _page_result(ruled: object, geometry: PageGeometry | None = None) -> PageResult:
    return PageResult(
        0,
        "page-0",
        geometry or PageGeometry(700, 500, 0, pixel_width=700, pixel_height=500),
        PageContentClassification.IMAGE_SCAN,
        PageProcessingSource.OCR_RECOGNITION,
        PageStatus.SUCCESS,
        "",
        ruled_tables=ruled,
    )


def _token(text: str, x: float, y: float) -> tuple[str, dict[str, float], dict[str, float]]:
    box = {"x": x - 5.0, "y": y - 5.0, "width": 10.0, "height": 10.0}
    return (text, box, box)


def _line(line_id: str, *tokens: tuple[str, dict[str, float], dict[str, float]]) -> _OCRLayoutLine:
    boxes = [token[1] for token in tokens]
    left, top = min(box["x"] for box in boxes), min(box["y"] for box in boxes)
    right = max(box["x"] + box["width"] for box in boxes)
    bottom = max(box["y"] + box["height"] for box in boxes)
    bbox = {"x": left, "y": top, "width": right - left, "height": bottom - top}
    return _OCRLayoutLine(" ".join(token[0] for token in tokens), bbox, bbox, tuple(tokens), line_id)


def _merged_grid() -> RuledTableDetection:
    # 3 x 3 grid; row 1 has a cell spanning columns 0-1.
    rows, columns = (100, 200, 300, 400), (100, 300, 500, 650)
    spans = [(0, 0, 1, 1), (0, 1, 1, 1), (0, 2, 1, 1), (1, 0, 1, 2), (1, 2, 1, 1), (2, 0, 1, 1), (2, 1, 1, 1), (2, 2, 1, 1)]
    cells = tuple(
        RuledCell(row, column, row_span, column_span, (columns[column], rows[row], columns[column + column_span], rows[row + row_span]))
        for row, column, row_span, column_span in spans
    )
    grid = RuledTableGrid((columns[0], rows[0], columns[-1], rows[-1]), rows, columns, cells)
    return RuledTableDetection(700, 500, grids=(grid,))


def test_tokens_land_in_the_cell_that_holds_their_centre() -> None:
    lines = [
        _line("a", _token("A", 150, 150), _token("Edge", 300, 150), _token("C", 600, 150)),
        _line("b", _token("Merged", 400, 250), _token("Right", 550, 250)),
        _line("c", _token("Low", 150, 399), _token("Corner", 649, 399)),
    ]
    tables, inside, reduced = _ruled_ocr_tables(lines, _page_result(_merged_grid()), [], {})
    assert len(tables) == 1 and inside == {"a", "b", "c"} and reduced == {}
    data = tables[0].data
    assert [cell["text"] for cell in data["headers"]] == ["A", "Edge", "C"]
    assert [cell["text"] for cell in data["rows"][0]] == ["Merged", "", "Right"]
    assert data["rows"][0][0]["colspan"] == 2 and data["rows"][0][1].get("spanned")
    assert [cell["text"] for cell in data["rows"][1]] == ["Low", "", "Corner"]


def test_zero_size_page_geometry_is_ignored() -> None:
    page = _page_result(_merged_grid(), PageGeometry(0, 0, 0, pixel_width=700, pixel_height=500))
    lines = [_line("a", _token("A", 150, 150))]
    assert _ruled_ocr_tables(lines, page, [], {}) == ([], set(), {})


class _HostileDetection:
    limits = ()

    @property
    def grids(self) -> tuple[object, ...]:
        return (object(),)

    def to_image_frame(self, x: float, y: float) -> tuple[float, float]:
        raise RuntimeError("hostile")


def _ocr_page(ruled: object) -> PageResult:
    from platen_document.engine.contracts import OCRLine, OCRToken, Rect

    geometry = PageGeometry(700, 500, 0, pixel_width=700, pixel_height=500)
    tokens = (
        OCRToken("t1", "Name", Rect(110, 110, 60, 20), line_id="l1"),
        OCRToken("t2", "Value", Rect(310, 110, 60, 20), line_id="l1"),
    )
    lines = (OCRLine("l1", "Name Value", Rect(110, 110, 260, 20), ("t1", "t2")),)
    return PageResult(0, "page-0", geometry, PageContentClassification.IMAGE_SCAN, PageProcessingSource.OCR_RECOGNITION, PageStatus.SUCCESS, "Name Value", tokens=tokens, lines=lines, ruled_tables=ruled)


def test_structuring_survives_a_hostile_detection() -> None:
    page = _ocr_page(_HostileDetection())
    stats: dict[str, int] = {}
    elements = _ocr_structured_elements(page, enable_scanned_table_recognition=True, enable_ruled_tables=True, ruled_table_stats=stats)
    assert stats == {"limited": 1}
    assert elements == _ocr_structured_elements(page, enable_scanned_table_recognition=True)


def test_limited_detection_is_counted_in_stats() -> None:
    page = _ocr_page(RuledTableDetection(700, 500, limits=(rt.LIMIT_SEGMENTS, rt.LIMIT_TIME)))
    stats: dict[str, int] = {}
    _ocr_structured_elements(page, enable_scanned_table_recognition=True, enable_ruled_tables=True, ruled_table_stats=stats)
    assert stats == {"limited": 2}


def test_detector_failure_reaches_the_document_as_a_counts_only_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_ruled_scanned_tables import _form_page, _scan_pdf, _tables, _worker_processor

    def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError("hostile raster")

    monkeypatch.setattr(rt, "_line_bands", explode)
    pdf = _scan_pdf(tmp_path / "form.pdf", _form_page())
    result = _worker_processor().extract_document(pdf, routing_policy="FAST")
    assert "RULED_TABLE_DETECTION_LIMITED:1:0" in result.warnings
    assert not any(warning.startswith("RULED_TABLES_RECOGNIZED") for warning in result.warnings)
    assert all(re.fullmatch(r"RULED_[A-Z_]+:\d+:\d+", warning) for warning in result.warnings if warning.startswith("RULED_"))
    assert _tables(result) == []
    assert result.pages and all(page.status in {"SUCCESS", "PARTIAL"} for page in result.pages)
