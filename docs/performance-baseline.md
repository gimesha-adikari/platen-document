# Performance baseline (measurement only)

Produced by `benchmarks/profile_baseline.py`. No engine, API, CLI, default or
dependency was changed. Machine: Linux, Python 3.12.13, PyMuPDF 1.28.2,
Tesseract 5.5.0 (`eng`, `sin`, `tam`). **PP-OCRv6 is not installed here
(`paddleocr` missing), so every OCR number below is Tesseract.** Timings are
single runs on a shared workstation (`OMP_THREAD_LIMIT=1`); treat differences
under ~10 % as noise.

## Re-running

```bash
.venv/bin/python benchmarks/profile_baseline.py run                  # matrix -> output/performance-baseline-01/baseline.json
.venv/bin/python benchmarks/profile_baseline.py profile extract_text:scanned-3page
.venv/bin/python benchmarks/profile_baseline.py parity               # one-command output-parity check (exit 0 = unchanged)
.venv/bin/python benchmarks/profile_baseline.py parity --save        # re-store the baseline (only when a change is intended)
```

`parity` runs the unmodified `benchmarks/run_parity.py` from a temporary
directory layout (its path constants assume a different checkout layout) under
the `pdfnest-worker` venv (the frozen internal engine needs `pydantic`), then
compares the safe-metadata summary (hashes, counts, geometry) of all 10 cases,
internal and SDK side, with `output/performance-baseline-01/parity-baseline.json`.
Baseline sha256 prefix `db891338bc898504`. The run is deterministic (second run:
no change). Nothing under `output/extraction-parity-01/` is touched.

Note: the 2026-08-31 `parity-summary.json` differs from today's result only in
the Markdown hash/length of the four structured cases (466 -> 462 chars,
identically on the internal and SDK side), so that file is stale relative to
HEAD; the new baseline is the reference for later phases.

## Results

wall / CPU in seconds; CPU = Python process + Tesseract children. Peak = RSS
growth above the post-import baseline (~77 MB). Rasters = `Page.get_pixmap`
calls. Tess = Tesseract subprocesses. Opens = `pymupdf.open` (+ pdfplumber).

| Operation | Fixture | Wall | CPU py | CPU tess | Peak MB | Rasters | Tess | Opens |
|---|---|---|---|---|---|---|---|---|
| extract_text | native (1p) | 0.01 | 0.01 | 0 | 1.5 | 0 | 0 | 1 |
| extract_text | scanned-english (1p) | 1.83 | 0.74 | 1.10 | 92 | 1 | 1 | 1 |
| extract_text | scanned 3 pages | 6.55 | 1.37 | 5.27 | 94 | 3 | 3 | 1 |
| extract_text | mixed (native+scan) | 3.23 | 0.32 | 2.95 | 17 | 1 | 1 | 1 |
| extract_text AUTO | bilingual | 9.95 | 0.65 | 9.41 | 20 | 1 | 4 (3 probes) | 1 |
| extract_text | same, explicit eng+sin | 3.23 | 0.32 | 2.95 | 16 | 1 | 1 | 1 |
| extract_document | scanned-english | 2.03 | 0.95 | 1.10 | 92 | 1 | 1 | 3 (+1 plumber) |
| extract_document | scanned 3 pages | 6.90 | 1.73 | 5.22 | 94 | 3 | 3 | 3 (+1) |
| extract_document | native | 0.02 | 0.02 | 0 | 2 | 0 | 0 | 3 (+1) |
| to_markdown(path) | scanned 3 pages | 4.99 | 1.72 | 3.32 | 94 | 3 | 3 | 3 (+1) |
| make_searchable_pdf | scanned-english | 1.98 | 0.90 | 1.09 | 93 | 3 | 1 | 5 |
| make_searchable_pdf | bilingual | 4.42 | 1.31 | 3.12 | 21 | 3 | 1 | 5 (+20 `fc-match`) |
| apply_markup | mixed | 3.33 | 0.44 | 2.92 | 17 | 1 | 1 | 2 |
| apply_markup_regions (SMART) | scanned-english | 1.80 | 0.73 | 1.09 | 92 | 1 | 1 | 2 |
| apply_markup_regions | native / mixed (region on native page) | 0.01 | 0.01 | 0 | <2 | 0 | 0 | 2 |
| text then searchable, no reuse | scanned-english | 3.75 | 1.59 | 2.19 | 105 | 4 | 2 | 6 |
| text then searchable, `result=` reused | scanned-english | 1.98 | 0.90 | 1.09 | 92 | 3 | 1 | 5 |
| text then regions, no reuse | scanned-english | 3.64 | 1.45 | 2.21 | 105 | 2 | 2 | 3 |

Model/engine loads: `DocumentProcessor()` takes ~0.00 s and builds 2
`OCRV2Worker`, 2 `TesseractAdapter`, 2 `PPOCRv6MediumAdapter`. Tesseract has no
resident model; every call spawns a process that loads its language data.
PP-OCR load time is not measurable here.

Cells that raised (measured up to the failure, errors are existing product
behaviour, not caused by the profiler): `make_searchable_pdf` on `mixed` and
`scanned-3page` (`RenderingNotEligibleError`), `apply_markup` query `the` on
`native` / `scanned-english` (`TextNotFoundError`; OCR cost still incurred).

## Hotspots (extract_text, scanned 3 pages, 6.5 s wall; cProfile + RSS sampler)

| # | Where | Share of wall |
|---|---|---|
| 1 | `adapters/tesseract.py:_recognize_page` -> `run_hardened_subprocess` (Tesseract subprocess, one per page, serial) | 80 % |
| 2 | `orchestration.py:process_document` own Python work, all pages | 21 % (includes 3-4) |
| 3 | `pymupdf fz_write_pixmap_as_png` (`RasterPreparer.prepare`, PNG encode of the 200 DPI raster) | 5.7 % |
| 4 | `pymupdf fz_run_display_list` (render page) | 2.2 % |
| 5 | `select.epoll` poll in `_compat.run_hardened_subprocess` | 4.3 % |
| 6 | PIL `ImagingEncoder.encode` (second PNG encode of the same image for `png_bytes`) | 1.2 % |
| 7 | `fz_md5_pixmap2` / `fz_get_pixmap_from_image` (image decode) | 1.4 % |
| 8 | `PIL ImagingDecoder.decode` (PNG decode back into PIL) | 0.7 % |

Other costs seen elsewhere: AUTO language probes (`TesseractAdapter.probe`,
3 of 4 Tesseract runs, 68 % of the AUTO call: 6.8 s of 9.95 s);
`extract_document` `JM_make_textpage_dict` 10.7 % on a 1-page scan;
`searchable_pdf._font_file_for_text` 658 uncached lookups and 20 `fc-match`
spawns (0.215 s, 5 % of the bilingual searchable call); the 72 DPI validation
renders (2 per page) add ~4 %.

Memory by phase (peak RSS during the phase): raster/PNG/PIL copies during
`RasterPreparer.prepare` + Tesseract wait reach ~170 MB (baseline 77 MB), i.e.
~93 MB for one 794x1123 pt page at 200 DPI (6.9 MP: pixmap + PNG bytes + PIL
image + re-encoded PNG held in `PreparedRaster`). Largest-single-process
Tesseract child RSS is recorded in `baseline.json` (`child_peak_rss_mb`).

Note on the cProfile output: wait time on Tesseract shows up as
`_thread.lock.acquire` in the main thread (idle waiting for the subprocess);
read it as hotspot 1.

## Hypotheses

1. **Two workers / adapters (confirmed structurally, cost ~0).** `DocumentProcessor.__init__`
   builds 2 workers, 4 adapters (0.00 s). Tesseract has no shared state; for
   PP-OCR each worker owns its own adapter and lazy `PaddleOCR` instance, so
   using both `extract_text` and `extract_document` in one process would load
   the model twice. Not measurable here (no PaddleOCR).
2. **Sequential pages (confirmed).** Max concurrent Tesseract processes = 1;
   3 pages: wall 6.55 s vs 5.27 s Tesseract CPU. A global semaphore
   (`GLOBAL_TESSERACT_CAPACITY`, default 2) exists but is never exercised by one call.
3. **Extra / repeated rasterization (partly confirmed).** Native route: 0
   rasters (rejected for native). OCR pages: exactly 1 raster at 200 DPI per page
   for `extract_text` (rejected for routing/OCR/AUTO: probes reuse the same
   raster). Confirmed for searchable PDF: +2 small 72 DPI renders per page for
   validation (3 total for 1 page); and for two separate calls, the page is
   rasterized again (4 vs 3).
4. **Repeated opens (confirmed).** `extract_text` 1, `extract_document` /
   `to_markdown` 3 `pymupdf.open` + 1 `pdfplumber.open`, `make_searchable_pdf` 5,
   text-then-searchable 6.
5. **Tesseract one subprocess per page (confirmed).** 3 pages -> 3 processes; AUTO
   adds 3 probe processes (4 total) per page; no process reuse.
6. **Duplicate OCR when not passing the result (confirmed).** text then
   `make_searchable_pdf`: 2 Tesseract runs, 3.75 s vs 1.98 s (+89 %); same for
   `apply_markup_regions` (3.64 s vs 1.82 s). `apply_markup` (query-based) has
   no `result=` parameter at all, so it always re-OCRs.
7. **All rasters in memory (rejected).** Peak growth is flat: 92 MB for 1 page,
   94 MB for 3 pages. Page rasters are released per page. Results are held
   (small).

## Proposed optimizations

See the report accompanying this commit; ranking and parity checks are
summarized there. Checks use `profile_baseline.py parity` (exact equality of
all safe-metadata summaries) plus `pytest` (447 passed, 1 skipped on this
machine).

## Addendum (2026-12-03): PP-OCR measurement not possible on this machine

PP-OCR (`ppocrv6_medium_v2`) was **not measured**. Checks, no installs or downloads:

- Free disk on `/`: **1.2 GB of 233 GB** (100 % used); the plan limit was 10 GB free.
- `paddleocr`/`paddlepaddle`/`paddlex` are not installed in `platen-document/.venv`,
  `pdfnest-worker/.venv`, or any other site-packages found on the machine.
- The model files do exist: `~/.paddlex/official_models/PP-OCRv6_medium_det` and
  `..._rec`, 177 MB in total. Only the Python packages are missing.
- Missing and needed: `paddlepaddle` (CPU) plus `paddleocr` and their dependencies.
  Typically ~1 GB or more installed, which does not fit in 1.2 GB free alongside
  the venv. Free about 10 GB on `/` first, then install into a scratch venv.

Therefore the questions on model load time/memory, one vs two model loads per
`DocumentProcessor()`, PP-OCR vs Tesseract per page, and PP-OCR hotspots remain
open. What is known without measuring (from the Tesseract baseline above and
the SDK code): each `OCRV2Worker` owns its own adapter and lazy `PaddleOCR`
instance, so using both `extract_text` and `extract_document` on one processor
would load the model twice; `max_parallel_pages` only parallelizes Tesseract
pages, PP-OCR pages stay serial by design (not re-measured).
