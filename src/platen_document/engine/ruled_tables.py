"""Ruled-table (grid) detection on scanned page rasters, Pillow only.

The detector finds tables drawn with ruling lines -- label/value forms, grade
tables, small range tables -- and returns their cells as pixel rectangles. It
never runs OCR and never changes the supplied image.

Steps, all on the raster that already exists for OCR:

1. grayscale and binarise with Otsu's threshold (clamped);
2. estimate a small skew (about -2..+2 degrees) from the horizontal projection
   profile of a reduced copy, and work in that deskewed "grid frame";
3. find horizontal and vertical line bands: a box resize along the line
   direction turns long dark runs into dark windows, and a bytes regex finds
   runs with small gaps (scanner dropouts) at C speed;
4. synthesise a missing outer border when at least three parallel lines share
   both ends and an inner perpendicular line crosses them all;
5. keep only lines that touch at least two perpendicular lines (underlines,
   signature lines and stray marks touch none or one), group touching lines
   with union-find, build row/column edges, trim open outer edges, merge
   cells across missing inner rules, and merge stacked sub-grids that share an
   edge and the same column edges;
6. reject single frames, single rows or columns and grids whose cells are too
   small to hold text (digit boxes).

Coordinates are pixels of the supplied image. When a skew was corrected, cells
are axis-aligned in the grid frame; :meth:`RuledTableDetection.to_grid_frame`
maps an image point into it and :meth:`RuledTableDetection.to_image_frame`
maps back.

Page rasters come from untrusted uploads, so :func:`detect_ruled_tables` never
raises and bounds its work: rasters above :data:`MAX_ANALYSIS_PIXELS` are
reduced first, and too many line bands, line groups, tables or cells, a
wall-time budget overrun, or any internal error end detection with no grids.
The caps that were hit are named in :attr:`RuledTableDetection.limits`.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field

from PIL import Image, ImageOps

# -- thresholds ------------------------------------------------------------------------
# Lengths are fractions of the page raster so they hold at any DPI. A 200 dpi
# A4 raster is about 1654 x 2339 pixels.
# A horizontal rule is at least 6% of the page width (~100 px at 200 dpi):
# shorter dark runs are bold strokes or short dashes.
MIN_HORIZONTAL_FRACTION = 0.06
# A vertical rule is at least 2.5% of the page height (~58 px at 200 dpi), the
# height of one small form row; glyph stems of body text are shorter.
MIN_VERTICAL_FRACTION = 0.025
# A rule is thin: at most 0.8% of the shorter page side (~13 px at 200 dpi)
# and at least 6 px, so filled boxes, highlight bands and text lines are not
# rules.
MAX_THICKNESS_FRACTION = 0.008
MIN_MAX_THICKNESS = 6
# Scanner dropouts: gaps up to 0.6% of the line direction (~10 px) are bridged.
GAP_FRACTION = 0.006
# A window along the line counts as dark when at least 60% of it is dark.
WINDOW_DARK_SHARE = 0.60
# At least 80% of a band's columns hold a dark pixel (rejects text baselines).
MIN_BAND_FILL = 0.80
# Endpoints and crossings within 0.5% of the longer side (~12 px) touch.
TOUCH_FRACTION = 0.005
MIN_TOUCH = 4
# A boundary is present in a row/column when segments cover >= 60% of it.
BOUNDARY_COVERAGE = 0.60
# Cells must hold text: median row height >= 1% of the page height and median
# column width >= 1.5% of the page width (rejects digit-box strips).
MIN_ROW_FRACTION = 0.010
MIN_COLUMN_FRACTION = 0.015
# Skew search.
SKEW_RANGE_DEGREES = 2.0
SKEW_COARSE_STEP = 0.25
SKEW_FINE_STEP = 0.05
SKEW_MIN_APPLIED = 0.2
SKEW_SAMPLE_WIDTH = 500
# Rasters larger than this (longer side) are reduced first to bound CPU.
MAX_PROCESSING_DIMENSION = 2600
OTSU_MIN, OTSU_MAX = 64, 200

# -- work limits (untrusted rasters) -----------------------------------------------------
# Rasters with more pixels are first reduced by an integer factor, so the
# grayscale copy stays small. The page pipeline already caps rasters at 10 MP
# (geometry.HARD_MAX_RASTER_PIXELS), so only direct callers reach this cap.
MAX_ANALYSIS_PIXELS = 12_000_000
# Ruling-line bands kept per orientation. Real forms have well under 200; a
# page of hatching or graph paper has many more and is not a table.
MAX_SEGMENTS = 400
# Raw dark-run bands per orientation before the fill check (noise, halftone).
MAX_RAW_BANDS = 50_000
# Connected line groups before stacked sub-grids are merged.
MAX_LINE_GROUPS = 200
# Tables emitted per page, and grid positions (rows x columns) per grid and
# over all grids of a page.
MAX_TABLES = 40
MAX_CELLS = 2_500
# Wall-time budget for one page; an overrun ends detection with no grids.
DEFAULT_TIME_BUDGET_SECONDS = 2.0
# How often (in scan rows) the band scan checks the budget.
_BUDGET_CHECK_ROWS = 64
# Names used in RuledTableDetection.limits (fixed vocabulary, no page content).
LIMIT_PIXELS = "pixels"
LIMIT_SEGMENTS = "segments"
LIMIT_TABLES = "tables"
LIMIT_CELLS = "cells"
LIMIT_TIME = "time"
LIMIT_ERROR = "error"

Box = tuple[int, int, int, int]  # x0, y0, x1, y1 (inclusive pixel bounds)


@dataclass(frozen=True)
class RuledSegment:
    """One ruling-line band in the grid frame."""

    orientation: str  # "h" or "v"
    position0: int  # first row (h) / column (v) of the band
    position1: int  # last row / column of the band
    start: int  # first pixel along the line
    end: int  # last pixel along the line
    synthetic: bool = False

    @property
    def center(self) -> float:
        return (self.position0 + self.position1) / 2.0

    @property
    def length(self) -> int:
        return self.end - self.start + 1

    @property
    def thickness(self) -> int:
        return self.position1 - self.position0 + 1

    def box(self) -> Box:
        if self.orientation == "h":
            return (self.start, self.position0, self.end, self.position1)
        return (self.position0, self.start, self.position1, self.end)


@dataclass(frozen=True)
class RuledCell:
    row: int
    column: int
    row_span: int
    column_span: int
    bbox: Box  # grid-frame pixels, between the ruling lines


@dataclass(frozen=True)
class RuledTableGrid:
    bbox: Box
    row_edges: tuple[int, ...]
    column_edges: tuple[int, ...]
    cells: tuple[RuledCell, ...]
    synthesized_borders: int = 0

    @property
    def row_count(self) -> int:
        return len(self.row_edges) - 1

    @property
    def column_count(self) -> int:
        return len(self.column_edges) - 1


@dataclass(frozen=True)
class RuledTableDetection:
    """All grids found on one raster, plus what is needed to use them."""

    image_width: int
    image_height: int
    skew_degrees: float = 0.0
    grids: tuple[RuledTableGrid, ...] = ()
    # Non-synthetic segments of accepted grids, for line erasure before OCR.
    segments: tuple[RuledSegment, ...] = ()
    # Candidate groups that were not emitted, by reason (counts only).
    rejected: tuple[tuple[str, int], ...] = ()
    # Work limits hit on this raster (LIMIT_* names, sorted). Any limit other
    # than LIMIT_PIXELS means detection stopped and ``grids`` is empty.
    limits: tuple[str, ...] = ()

    def _rotation(self) -> tuple[float, float, float, float]:
        radians = math.radians(self.skew_degrees)
        return math.cos(radians), math.sin(radians), self.image_width / 2.0, self.image_height / 2.0

    def to_grid_frame(self, x: float, y: float) -> tuple[float, float]:
        """Map an image-frame pixel point into the (deskewed) grid frame."""
        if not self.skew_degrees:
            return x, y
        cos, sin, cx, cy = self._rotation()
        dx, dy = x - cx, y - cy
        return cx + dx * cos + dy * sin, cy - dx * sin + dy * cos

    def to_image_frame(self, x: float, y: float) -> tuple[float, float]:
        """Inverse of :meth:`to_grid_frame`."""
        if not self.skew_degrees:
            return x, y
        cos, sin, cx, cy = self._rotation()
        dx, dy = x - cx, y - cy
        return cx + dx * cos - dy * sin, cy + dx * sin + dy * cos


# -- work budget -----------------------------------------------------------------------

class _LimitExceeded(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Budget:
    """Wall-time deadline plus the names of caps hit so far."""

    def __init__(self, seconds: float | None) -> None:
        self.deadline = None if seconds is None else time.monotonic() + max(0.0, seconds)
        self.hits: set[str] = set()

    def check(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise _LimitExceeded(LIMIT_TIME)

    def require(self, within_limit: bool, reason: str) -> None:
        if not within_limit:
            raise _LimitExceeded(reason)
        self.check()


_NO_BUDGET = _Budget(None)


# -- image helpers ---------------------------------------------------------------------

def _grayscale(image: Image.Image) -> Image.Image:
    """``L`` copy of any Pillow mode; transparent pixels count as white paper."""
    has_alpha = image.mode in {"RGBA", "LA", "PA", "RGBa", "La"} or (image.mode == "P" and "transparency" in image.info)
    if has_alpha:
        # One-byte channels only: gray over white paper, weighted by alpha.
        gray, alpha = image.convert("LA").split()
        return Image.composite(gray, Image.new("L", image.size, 255), alpha)
    try:
        return ImageOps.grayscale(image)
    except ValueError:
        # Modes without a direct conversion (e.g. LAB) go through RGB when
        # Pillow can; otherwise the caller's error guard ends detection.
        return image.convert("RGB").convert("L")


def otsu_threshold(gray: Image.Image) -> int:
    """Otsu's threshold of an ``L`` image, clamped to a sane range."""
    histogram = gray.histogram()[:256]
    total = sum(histogram)
    if not total:
        return 128
    sum_all = sum(index * count for index, count in enumerate(histogram))
    weight_background = 0
    sum_background = 0.0
    best_threshold, best_variance = 128, -1.0
    for threshold in range(256):
        weight_background += histogram[threshold]
        if weight_background == 0:
            continue
        weight_foreground = total - weight_background
        if weight_foreground == 0:
            break
        sum_background += threshold * histogram[threshold]
        mean_background = sum_background / weight_background
        mean_foreground = (sum_all - sum_background) / weight_foreground
        variance = weight_background * weight_foreground * (mean_background - mean_foreground) ** 2
        if variance > best_variance:
            best_variance, best_threshold = variance, threshold
    return max(OTSU_MIN, min(OTSU_MAX, best_threshold))


def binarize(gray: Image.Image, threshold: int) -> Image.Image:
    """``L`` image with dark pixels 0 and the rest 255."""
    table = [0 if value <= threshold else 255 for value in range(256)]
    return gray.point(table)


def _projection_score(inverted: Image.Image, angle: float) -> float:
    rotated = inverted.rotate(angle, resample=Image.Resampling.NEAREST, fillcolor=0) if angle else inverted
    profile = rotated.resize((1, rotated.height), Image.Resampling.BOX).tobytes()
    return float(sum(value * value for value in profile))


def estimate_skew(binary: Image.Image) -> float:
    """Correction angle (degrees, counter-clockwise as Pillow's ``rotate``).

    Maximises the sharpness of the horizontal projection profile of a reduced
    copy over -2..+2 degrees (coarse 0.25-degree steps, then 0.05 around the
    best). Text lines and ruling lines both sharpen it.
    """
    width, height = binary.size
    scale = min(1.0, SKEW_SAMPLE_WIDTH / float(max(1, width)))
    small = binary.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.BOX)
    inverted = ImageOps.invert(small)
    steps = int(round(SKEW_RANGE_DEGREES / SKEW_COARSE_STEP))
    scores = {round(index * SKEW_COARSE_STEP, 4): 0.0 for index in range(-steps, steps + 1)}
    for angle in scores:
        scores[angle] = _projection_score(inverted, angle)
    best = max(scores, key=lambda angle: (scores[angle], -abs(angle)))
    fine_steps = int(round(SKEW_COARSE_STEP / SKEW_FINE_STEP))
    fine = {round(best + index * SKEW_FINE_STEP, 4) for index in range(-fine_steps + 1, fine_steps)}
    for angle in fine:
        if angle not in scores and abs(angle) <= SKEW_RANGE_DEGREES:
            scores[angle] = _projection_score(inverted, angle)
    best = max(scores, key=lambda angle: (scores[angle], -abs(angle)))
    return best if abs(best) >= SKEW_MIN_APPLIED else 0.0


# -- line bands ------------------------------------------------------------------------

def _line_bands(
    binary: Image.Image,
    *,
    horizontal: bool,
    min_length: int,
    max_thickness: int,
    budget: _Budget = _NO_BUDGET,
) -> list[RuledSegment]:
    scan = binary if horizontal else binary.transpose(Image.Transpose.TRANSPOSE)
    width, height = scan.size
    factor = max(2, int(round(width / 500.0)))
    small_width = max(1, width // factor)
    scale = width / float(small_width)
    cutoff = int(255 * (1.0 - WINDOW_DARK_SHARE))
    windows = scan.resize((small_width, height), Image.Resampling.BOX).point(
        [0 if value <= cutoff else 255 for value in range(256)]
    )
    data = windows.tobytes()
    gap = max(1, int(round(GAP_FRACTION * width / scale)))
    pattern = re.compile(rb"\x00(?:\xff{0,%d}\x00)*" % gap)
    min_run = max(2, int(math.ceil(min_length / scale)))
    bridge = int(math.ceil(gap * scale))

    open_bands: list[list[int]] = []  # [p0, p1, s0, s1]
    closed: list[list[int]] = []
    for row in range(height):
        if row % _BUDGET_CHECK_ROWS == 0:
            budget.require(len(closed) + len(open_bands) <= MAX_RAW_BANDS, LIMIT_SEGMENTS)
        line = data[row * small_width:(row + 1) * small_width]
        runs = [
            (int(match.start() * scale), int(math.ceil(match.end() * scale)) - 1)
            for match in pattern.finditer(line)
            if match.end() - match.start() >= min_run
        ]
        still_open: list[list[int]] = []
        for band in open_bands:
            if band[1] < row - 1:
                closed.append(band)
            else:
                still_open.append(band)
        open_bands = still_open
        for start, end in runs:
            for band in open_bands:
                if start <= band[3] + bridge and end >= band[2] - bridge:
                    band[1] = row
                    band[2] = min(band[2], start)
                    band[3] = max(band[3], end)
                    break
            else:
                open_bands.append([row, row, start, end])
    closed.extend(open_bands)
    budget.require(len(closed) <= MAX_RAW_BANDS, LIMIT_SEGMENTS)

    segments: list[RuledSegment] = []
    for index, (p0, p1, s0, s1) in enumerate(closed):
        if index % 256 == 0:
            budget.check()
        s1 = min(s1, width - 1)
        if p1 - p0 + 1 > max_thickness or s1 - s0 + 1 < min_length:
            continue
        strip = scan.crop((s0, p0, s1 + 1, p1 + 1)).resize((s1 - s0 + 1, 1), Image.Resampling.BOX).tobytes()
        filled = sum(1 for value in strip if value < 245)
        if filled < MIN_BAND_FILL * len(strip):
            continue
        segments.append(RuledSegment("h" if horizontal else "v", p0, p1, s0, s1))
        budget.require(len(segments) <= MAX_SEGMENTS, LIMIT_SEGMENTS)
    return segments


# -- grid assembly ---------------------------------------------------------------------

def _touches(h: RuledSegment, v: RuledSegment, tol: int) -> bool:
    return h.start - tol <= v.center <= h.end + tol and v.start - tol <= h.center <= v.end + tol


def _crosses_inside(line: RuledSegment, other: RuledSegment, tol: int) -> bool:
    """``other`` crosses ``line`` strictly between its ends (perpendicular)."""
    return line.start + tol < other.center < line.end - tol and other.start - tol <= line.center <= other.end + tol


def _cluster(values: list[float], tol: int) -> list[list[int]]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    clusters: list[list[int]] = []
    for index in order:
        if clusters and values[index] - values[clusters[-1][-1]] <= tol:
            clusters[-1].append(index)
        else:
            clusters.append([index])
    return clusters


def _synthesize_borders(lines: list[RuledSegment], crossing: list[RuledSegment], tol: int, budget: _Budget = _NO_BUDGET) -> list[RuledSegment]:
    """Missing outer borders of tables drawn without them.

    When at least three parallel ``lines`` share both ends (within ``tol``) and
    one perpendicular line crosses all of them inside, a perpendicular border
    is added at each shared end that has no line yet.
    """
    added: list[RuledSegment] = []
    orientation = "v" if lines and lines[0].orientation == "h" else "h"
    for cross in crossing:
        budget.check()
        crossed = [line for line in lines if _crosses_inside(line, cross, tol)]
        if len(crossed) < 3:
            continue
        for start_cluster in _cluster([float(line.start) for line in crossed], tol):
            group = [crossed[index] for index in start_cluster]
            if len(group) < 3:
                continue
            for end_cluster in _cluster([float(line.end) for line in group], tol):
                members = [group[index] for index in end_cluster]
                if len(members) < 3:
                    continue
                first = min(line.center for line in members)
                last = max(line.center for line in members)
                # The crossing line must span nearly all members.
                if cross.end - cross.start + 1 < 0.9 * (last - first):
                    continue
                for end_value in (
                    int(round(sum(line.start for line in members) / len(members))),
                    int(round(sum(line.end for line in members) / len(members))),
                ):
                    if any(
                        abs(existing.center - end_value) <= tol
                        and existing.start - tol <= first and existing.end + tol >= last
                        for existing in [*crossing, *added]
                    ):
                        continue
                    added.append(RuledSegment(orientation, end_value, end_value, int(first), int(last), synthetic=True))
    return added


def _prune(horizontal: list[RuledSegment], vertical: list[RuledSegment], tol: int, budget: _Budget = _NO_BUDGET) -> tuple[list[RuledSegment], list[RuledSegment]]:
    """Keep lines that touch at least two perpendicular lines (to a fixpoint)."""
    while True:
        budget.check()
        kept_h = [h for h in horizontal if sum(_touches(h, v, tol) for v in vertical) >= 2]
        kept_v = [v for v in vertical if sum(_touches(h, v, tol) for h in kept_h) >= 2]
        if len(kept_h) == len(horizontal) and len(kept_v) == len(vertical):
            return kept_h, kept_v
        horizontal, vertical = kept_h, kept_v


def _groups(horizontal: list[RuledSegment], vertical: list[RuledSegment], tol: int, budget: _Budget = _NO_BUDGET) -> list[tuple[list[RuledSegment], list[RuledSegment]]]:
    parent = list(range(len(horizontal) + len(vertical)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for h_index, h in enumerate(horizontal):
        budget.check()
        for v_index, v in enumerate(vertical):
            if _touches(h, v, tol):
                parent[find(h_index)] = find(len(horizontal) + v_index)
    buckets: dict[int, tuple[list[RuledSegment], list[RuledSegment]]] = {}
    for h_index, h in enumerate(horizontal):
        buckets.setdefault(find(h_index), ([], []))[0].append(h)
    for v_index, v in enumerate(vertical):
        buckets.setdefault(find(len(horizontal) + v_index), ([], []))[1].append(v)
    return list(buckets.values())


def _covered(segments: list[RuledSegment], position: float, low: float, high: float, tol: int) -> bool:
    """Do segments at ``position`` cover >= BOUNDARY_COVERAGE of [low, high]?"""
    if high <= low:
        return True
    intervals = sorted(
        (max(low, segment.start), min(high, segment.end))
        for segment in segments
        if abs(segment.center - position) <= tol and segment.end >= low and segment.start <= high
    )
    covered = 0.0
    cursor = low
    for start, end in intervals:
        start = max(start, cursor)
        if end > start:
            covered += end - start
            cursor = end
    return covered >= BOUNDARY_COVERAGE * (high - low)


@dataclass
class _Lattice:
    rows: list[float]
    columns: list[float]
    horizontal: list[RuledSegment]
    vertical: list[RuledSegment]
    synthesized: int = 0
    rejected: str | None = field(default=None)


def _lattice(horizontal: list[RuledSegment], vertical: list[RuledSegment], tol: int) -> _Lattice:
    rows = [sum(horizontal[i].center for i in cluster) / len(cluster) for cluster in _cluster([h.center for h in horizontal], tol)]
    columns = [sum(vertical[i].center for i in cluster) / len(cluster) for cluster in _cluster([v.center for v in vertical], tol)]
    return _Lattice(rows, columns, horizontal, vertical, sum(segment.synthetic for segment in (*horizontal, *vertical)))


def _trim_open_edges(lattice: _Lattice, tol: int, budget: _Budget = _NO_BUDGET) -> None:
    """Drop outer rows/columns whose outer border is not drawn."""
    while len(lattice.rows) >= 3 and len(lattice.columns) >= 3:
        budget.check()
        rows, columns = lattice.rows, lattice.columns
        coverage = {
            "top": sum(_covered(lattice.horizontal, rows[0], columns[j], columns[j + 1], tol) for j in range(len(columns) - 1)) / (len(columns) - 1),
            "bottom": sum(_covered(lattice.horizontal, rows[-1], columns[j], columns[j + 1], tol) for j in range(len(columns) - 1)) / (len(columns) - 1),
            "left": sum(_covered(lattice.vertical, columns[0], rows[i], rows[i + 1], tol) for i in range(len(rows) - 1)) / (len(rows) - 1),
            "right": sum(_covered(lattice.vertical, columns[-1], rows[i], rows[i + 1], tol) for i in range(len(rows) - 1)) / (len(rows) - 1),
        }
        side = min(coverage, key=lambda key: coverage[key])
        if coverage[side] >= 1.0:
            return
        if side == "top":
            lattice.rows = rows[1:]
        elif side == "bottom":
            lattice.rows = rows[:-1]
        elif side == "left":
            lattice.columns = columns[1:]
        else:
            lattice.columns = columns[:-1]


def _cells(lattice: _Lattice, tol: int, budget: _Budget = _NO_BUDGET) -> list[RuledCell]:
    rows, columns = lattice.rows, lattice.columns
    row_count, column_count = len(rows) - 1, len(columns) - 1
    budget.require(row_count * column_count <= MAX_CELLS, LIMIT_CELLS)
    parent = list(range(row_count * column_count))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for i in range(row_count):
        budget.check()
        for j in range(column_count - 1):
            if not _covered(lattice.vertical, columns[j + 1], rows[i], rows[i + 1], tol):
                parent[find(i * column_count + j)] = find(i * column_count + j + 1)
    for i in range(row_count - 1):
        for j in range(column_count):
            if not _covered(lattice.horizontal, rows[i + 1], columns[j], columns[j + 1], tol):
                parent[find(i * column_count + j)] = find((i + 1) * column_count + j)
    components: dict[int, list[tuple[int, int]]] = {}
    for i in range(row_count):
        for j in range(column_count):
            components.setdefault(find(i * column_count + j), []).append((i, j))

    cells: list[RuledCell] = []
    for members in components.values():
        top = min(i for i, _ in members)
        bottom = max(i for i, _ in members)
        left = min(j for _, j in members)
        right = max(j for _, j in members)
        rectangular = len(members) == (bottom - top + 1) * (right - left + 1)
        spans = [(top, left, bottom - top + 1, right - left + 1)] if rectangular else [(i, j, 1, 1) for i, j in members]
        for row, column, row_span, column_span in spans:
            cells.append(RuledCell(
                row, column, row_span, column_span,
                (
                    int(round(columns[column])), int(round(rows[row])),
                    int(round(columns[column + column_span])), int(round(rows[row + row_span])),
                ),
            ))
    return sorted(cells, key=lambda cell: (cell.row, cell.column))


def _grid_from_lattice(lattice: _Lattice, tol: int, budget: _Budget = _NO_BUDGET) -> RuledTableGrid:
    rows = tuple(int(round(value)) for value in lattice.rows)
    columns = tuple(int(round(value)) for value in lattice.columns)
    return RuledTableGrid(
        bbox=(columns[0], rows[0], columns[-1], rows[-1]),
        row_edges=rows,
        column_edges=columns,
        cells=tuple(_cells(lattice, tol, budget)),
        synthesized_borders=lattice.synthesized,
    )


def _merge_stacked(lattices: list[_Lattice], tol: int, budget: _Budget = _NO_BUDGET) -> list[_Lattice]:
    """Merge sub-grids that share an edge and have the same column (or row) edges."""
    merged = True
    while merged:
        merged = False
        for a_index, a in enumerate(lattices):
            budget.check()
            for b_index, b in enumerate(lattices):
                if a_index == b_index:
                    continue
                same_columns = len(a.columns) == len(b.columns) and all(abs(x - y) <= tol for x, y in zip(a.columns, b.columns))
                same_rows = len(a.rows) == len(b.rows) and all(abs(x - y) <= tol for x, y in zip(a.rows, b.rows))
                if same_columns and abs(a.rows[-1] - b.rows[0]) <= 2 * tol:
                    rows = [*a.rows[:-1], (a.rows[-1] + b.rows[0]) / 2.0, *b.rows[1:]]
                    columns = a.columns
                elif same_rows and abs(a.columns[-1] - b.columns[0]) <= 2 * tol:
                    rows = a.rows
                    columns = [*a.columns[:-1], (a.columns[-1] + b.columns[0]) / 2.0, *b.columns[1:]]
                else:
                    continue
                combined = _Lattice(rows, columns, a.horizontal + b.horizontal, a.vertical + b.vertical, a.synthesized + b.synthesized)
                lattices = [lattice for index, lattice in enumerate(lattices) if index not in {a_index, b_index}] + [combined]
                merged = True
                break
            if merged:
                break
    return lattices


def detect_ruled_tables(
    image: Image.Image,
    *,
    time_budget: float | None = DEFAULT_TIME_BUDGET_SECONDS,
) -> RuledTableDetection:
    """Detect ruled tables on a page raster. Pure function of the pixels.

    Never raises: an internal error, a work cap (:data:`MAX_SEGMENTS`,
    :data:`MAX_LINE_GROUPS`, :data:`MAX_TABLES`, :data:`MAX_CELLS`) or a
    ``time_budget`` overrun (wall seconds; ``None`` disables it) returns a
    detection with no grids whose ``limits`` names what stopped it.
    """
    try:
        width, height = (int(value) for value in image.size)
    except Exception:
        return RuledTableDetection(0, 0, limits=(LIMIT_ERROR,))
    budget = _Budget(time_budget)
    try:
        return _detect(image, width, height, budget)
    except _LimitExceeded as exc:
        return RuledTableDetection(width, height, limits=tuple(sorted(budget.hits | {exc.reason})))
    except Exception:
        # Includes MemoryError: a hostile raster must never fail the page.
        return RuledTableDetection(width, height, limits=tuple(sorted(budget.hits | {LIMIT_ERROR})))


def _strictly_increasing(values: list[float]) -> bool:
    return all(b > a for a, b in zip(values, values[1:]))


def _detect(image: Image.Image, width: int, height: int, budget: _Budget) -> RuledTableDetection:
    if width < 2 or height < 2:
        return RuledTableDetection(width, height)
    source = image
    pixels = width * height
    if pixels > MAX_ANALYSIS_PIXELS:
        # Reduce first (integer box factor) so the grayscale copy is small.
        budget.hits.add(LIMIT_PIXELS)
        factor = int(math.ceil(math.sqrt(pixels / float(MAX_ANALYSIS_PIXELS))))
        try:
            source = image.reduce(factor)
        except (ValueError, NotImplementedError):
            source = image.resize((max(1, width // factor), max(1, height // factor)), Image.Resampling.NEAREST)
    gray = _grayscale(source)
    scale = 1.0
    if max(width, height) > MAX_PROCESSING_DIMENSION:
        scale = MAX_PROCESSING_DIMENSION / float(max(width, height))
        gray = gray.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.BOX)
    elif gray.size != (width, height):
        # Unreachable with the default caps (MAX_ANALYSIS_PIXELS implies a side
        # above MAX_PROCESSING_DIMENSION); keeps the coordinate contract anyway.
        gray = gray.resize((width, height), Image.Resampling.BOX)
    budget.check()
    binary = binarize(gray, otsu_threshold(gray))
    skew = estimate_skew(binary)
    if skew:
        binary = binary.rotate(skew, resample=Image.Resampling.NEAREST, fillcolor=255)
    budget.check()
    work_width, work_height = binary.size
    tol = max(MIN_TOUCH, int(round(TOUCH_FRACTION * max(work_width, work_height))))
    max_thickness = max(MIN_MAX_THICKNESS, int(round(MAX_THICKNESS_FRACTION * min(work_width, work_height))))
    horizontal = _line_bands(binary, horizontal=True, min_length=int(MIN_HORIZONTAL_FRACTION * work_width), max_thickness=max_thickness, budget=budget)
    vertical = _line_bands(binary, horizontal=False, min_length=int(MIN_VERTICAL_FRACTION * work_height), max_thickness=max_thickness, budget=budget)

    synthetic_v = _synthesize_borders(horizontal, vertical, tol, budget)
    synthetic_h = _synthesize_borders(vertical, horizontal, tol, budget)
    budget.require(len(horizontal) + len(synthetic_h) <= MAX_SEGMENTS and len(vertical) + len(synthetic_v) <= MAX_SEGMENTS, LIMIT_SEGMENTS)
    horizontal, vertical = _prune(horizontal + synthetic_h, vertical + synthetic_v, tol, budget)

    rejected: dict[str, int] = {}
    lattices: list[_Lattice] = []
    for group_h, group_v in _groups(horizontal, vertical, tol, budget):
        lattice = _lattice(group_h, group_v, tol)
        if len(lattice.rows) < 2 or len(lattice.columns) < 2:
            rejected["fragment"] = rejected.get("fragment", 0) + 1
            continue
        lattices.append(lattice)
    budget.require(len(lattices) <= MAX_LINE_GROUPS, LIMIT_TABLES)
    lattices = _merge_stacked(lattices, tol, budget)

    grids: list[RuledTableGrid] = []
    segments: list[RuledSegment] = []
    for lattice in lattices:
        budget.require((len(lattice.rows) - 1) * (len(lattice.columns) - 1) <= MAX_CELLS, LIMIT_CELLS)
        _trim_open_edges(lattice, tol, budget)
        row_count, column_count = len(lattice.rows) - 1, len(lattice.columns) - 1
        if row_count < 1 or column_count < 1:
            reason = "open_border"
        elif not (_strictly_increasing(lattice.rows) and _strictly_increasing(lattice.columns)):
            # Only a stacked-grid merge can produce this; such a grid has
            # empty or inverted cells and is not emitted.
            reason = "malformed"
        elif row_count == 1 and column_count == 1:
            reason = "single_frame"
        elif row_count == 1:
            reason = "single_row"
        elif column_count == 1:
            reason = "single_column"
        else:
            heights = sorted(b - a for a, b in zip(lattice.rows, lattice.rows[1:]))
            widths = sorted(b - a for a, b in zip(lattice.columns, lattice.columns[1:]))
            if heights[len(heights) // 2] < MIN_ROW_FRACTION * work_height or widths[len(widths) // 2] < MIN_COLUMN_FRACTION * work_width:
                reason = "cells_too_small"
            else:
                grid = _grid_from_lattice(lattice, tol, budget)
                if len(grid.cells) < 2 or all(cell.column_span == column_count for cell in grid.cells):
                    reason = "single_column"
                elif all(cell.row_span == row_count for cell in grid.cells):
                    reason = "single_row"
                else:
                    reason = None
                    grids.append(grid)
                    budget.require(len(grids) <= MAX_TABLES, LIMIT_TABLES)
                    budget.require(sum(len(item.cells) for item in grids) <= MAX_CELLS, LIMIT_CELLS)
                    segments.extend(
                        segment
                        for segment in (*lattice.horizontal, *lattice.vertical)
                        if not segment.synthetic
                    )
        if reason:
            rejected[reason] = rejected.get(reason, 0) + 1

    grids.sort(key=lambda grid: (grid.bbox[1], grid.bbox[0]))
    if scale != 1.0:
        grids = [_scale_grid(grid, 1.0 / scale) for grid in grids]
        segments = [_scale_segment(segment, 1.0 / scale) for segment in segments]
    return RuledTableDetection(
        image_width=width,
        image_height=height,
        skew_degrees=skew,
        grids=tuple(grids),
        segments=tuple(dict.fromkeys(segments)),
        rejected=tuple(sorted(rejected.items())),
        limits=tuple(sorted(budget.hits)),
    )


def _scale_box(box: Box, factor: float) -> Box:
    return tuple(int(round(value * factor)) for value in box)  # type: ignore[return-value]


def _scale_grid(grid: RuledTableGrid, factor: float) -> RuledTableGrid:
    return RuledTableGrid(
        bbox=_scale_box(grid.bbox, factor),
        row_edges=tuple(int(round(value * factor)) for value in grid.row_edges),
        column_edges=tuple(int(round(value * factor)) for value in grid.column_edges),
        cells=tuple(
            RuledCell(cell.row, cell.column, cell.row_span, cell.column_span, _scale_box(cell.bbox, factor))
            for cell in grid.cells
        ),
        synthesized_borders=grid.synthesized_borders,
    )


def _scale_segment(segment: RuledSegment, factor: float) -> RuledSegment:
    return RuledSegment(
        segment.orientation,
        int(math.floor(segment.position0 * factor)),
        int(math.ceil(segment.position1 * factor)),
        int(math.floor(segment.start * factor)),
        int(math.ceil(segment.end * factor)),
        segment.synthetic,
    )


def erase_segments(image: Image.Image, detection: RuledTableDetection, *, padding: int = 1) -> Image.Image:
    """A copy of ``image`` with the detection's ruling segments painted white."""
    from PIL import ImageDraw

    prepared = image.copy()
    draw = ImageDraw.Draw(prepared)
    fill = 255 if prepared.mode in {"L", "1"} else (255, 255, 255)
    for segment in detection.segments:
        x0, y0, x1, y1 = segment.box()
        corners = [(x0 - padding, y0 - padding), (x1 + padding, y0 - padding), (x1 + padding, y1 + padding), (x0 - padding, y1 + padding)]
        draw.polygon([detection.to_image_frame(x, y) for x, y in corners], fill=fill)
    return prepared


__all__ = [
    "DEFAULT_TIME_BUDGET_SECONDS",
    "MAX_ANALYSIS_PIXELS",
    "MAX_CELLS",
    "MAX_LINE_GROUPS",
    "MAX_SEGMENTS",
    "MAX_TABLES",
    "RuledCell",
    "RuledSegment",
    "RuledTableDetection",
    "RuledTableGrid",
    "binarize",
    "detect_ruled_tables",
    "erase_segments",
    "estimate_skew",
    "otsu_threshold",
]
