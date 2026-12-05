# PyMuPDF touchpoint inventory and migration map

Status: inventory only. No code was changed to produce this document.
Context: PyMuPDF is dual-licensed (AGPL-3.0 or a commercial Artifex licence).
The direction is to avoid deepening that dependency and to migrate existing use
to permissive libraries later. See `pymupdf_boundary_policy.md`.

Snapshot: `platen-document` at `7ec280f` (version 0.1.11). Line numbers refer
to that snapshot.

## How the inventory was produced

```bash
git grep -nIE '\b(fitz|pymupdf|PyMuPDF)\b' -- . ':!uv.lock'          # 233 lines, 39 files
git grep -cIE '\b(fitz|pymupdf|PyMuPDF)\b' -- . ':!uv.lock'          # per-file counts
git grep -nE '\.(get_text|get_pixmap|add_(highlight|underline|strikeout)_annot|insert_(text|image)|new_page|save|needs_pass|authenticate|get_images)\b' -- src
python3 <ast walk of every tracked *.py: imports of fitz/pymupdf and attribute use per function>
```

The SDK has no `scripts/` directory. `benchmarks/` and `test/word-level-editing/`
are included. Page and document objects also flow into modules that never
import PyMuPDF (`engine/native.py`, `engine/validation.py`); those are listed
because they call PyMuPDF methods on objects they receive.

Not touched by PyMuPDF today: `pdfplumber` (already permissive; used for native
table detection in `engine/native_tables.py`), Pillow, and the Tesseract binary.

## Runtime code (`src/platen_document`)

All modules use `import pymupdf as fitz`. PyMuPDF is a hard dependency
(`pyproject.toml` `dependencies`). The public API (`api/engine.py`) never
exposes PyMuPDF types.

| File | Function / class | What it does | Centrality | Replacement candidate | Risk |
|---|---|---|---|---|---|
| `engine/orchestration.py:15,219-221` | `OCRV2Worker.process_document` | Opens the source PDF, handles password (`needs_pass`, `authenticate`), hands pages to extraction and OCR | Core: single entry for every OCR job | pypdfium2 (`PdfDocument`, password arg), pikepdf for encrypted-file handling | M: password semantics and error mapping must match |
| `engine/orchestration.py:87,460-470` | provenance label, `validate_document_placeholder`, `_language_detection_sample` | Provenance string `pymupdf_native_extractor`; reopen for validation/language sample | Supporting | pypdfium2 or pdfminer.six text extraction | S: label rename changes output provenance, check parity baseline |
| `engine/native.py:43,50,70-71` | native page extraction | `page.get_text("words")`, `get_text("text")`, `get_images(full=True)`; clamps glyph boxes | Core: native text/word geometry feeds every result | pdfminer.six / pdfplumber words (`extract_words`), pypdfium2 text page; pikepdf or pypdf for image counting | L: word segmentation, ordering and box edges differ between engines; the frozen parity baseline depends on exact output |
| `engine/structured.py:21,280-282,1256,1263-1299` | `_native_elements`, `StructuredDocumentProcessor.process_document` | `page.get_text("dict")` blocks/lines/spans with fonts and sizes; opens document twice | Core for structured/markdown output | pdfminer.six layout objects (`LTTextBox`, chars with fontname/size), pdfplumber chars | L: block/line grouping and font flags (bold/italic) are PyMuPDF-specific; hard to reproduce exactly |
| `engine/markdown_support.py:9,16-19` | `calculate_document_base_font_size` | Median font size from `get_text("dict")` | Supporting | pdfminer.six / pdfplumber chars | M: depends on same span model as above |
| `engine/geometry.py:21,140-175` | `estimate_raster`, `render_page_pixmap` | Rect/Matrix for DPI scaling and clip; `page.get_pixmap(matrix, clip, alpha=False)`; the single native raster sink with admission limits | Core: all OCR rasterisation | pypdfium2 `page.render(scale, crop)` | M: pixel-exact output differs (anti-aliasing, rounding of clip); admission checks and rotation handling must be redone; the `tobytes("png")` and direct-pixmap path (lines 332-342) change too |
| `engine/adapters/tesseract.py:16,61-86` | `_recover_minority_words` | `fitz.Rect` used as plain geometry (intersection tests) | Peripheral | own `Rect` dataclass (the SDK already has `Rect`) | S: pure geometry |
| `engine/image_pages.py:16,115-119` | `build_image_source_pdf` | New PDF from images: `new_page`, `insert_image`, `save(garbage=3, deflate=True)` | Medium: image-input path | reportlab/img2pdf-style writer, pikepdf, or pypdf + Pillow | M: page size and image placement must match; compression flags differ |
| `engine/markup.py:17,426-727` | `_validate_result_for_pdf`, `_annotate_rect`, `_annotation_rects_for_selection`, `_annotate`, `apply_region_markup`, `apply_ocr_markup` | Opens PDF (password), page geometry/derotation, writes highlight/underline/strikeout annotations with quads/colours, `save(garbage=4, deflate=True)` | Core for the markup feature | pikepdf (build annotation dictionaries by hand) or pypdf annotation API | L: rotation/cropbox derotation maths and appearance streams are currently provided by PyMuPDF; tests assert annotation geometry |
| `engine/renderers/searchable_pdf.py:10,95-186` | `SearchablePdfRenderer._render_staged`, `_log_output_metadata`, `_font_file_for_text` | Opens source; inserts invisible OCR text (`insert_text`, render_mode 3, custom font files for Sinhala/Tamil/non-ASCII via fontconfig); saves; counts images and words | Core for searchable-PDF output | pikepdf + hand-written content stream with embedded TrueType (fontTools) or reportlab overlay merged with pypdf | L: text layer with correct font embedding and reading-order separators is the hardest piece |
| `engine/renderers/validation.py:8,53-109` | `validate_searchable_pdf_artifact` | Reopens source and output, compares image counts, extracts words from output | Core to output validation | pypdfium2 text extraction + pikepdf image listing | M: validation asserts on PyMuPDF word extraction of the text layer; replacement extractor must read the new text layer identically enough |
| `diagnostics/doctor.py:75` | `doctor` | Reports installed PyMuPDF version | Peripheral | none needed (report whichever libs are used) | S |
| `api/engine.py:59,379` | comments only | Mentions PyMuPDF thread affinity and derotation | None | n/a | S |
| `pyproject.toml:13` | dependency | `pymupdf>=1.28.0` | Core | n/a | n/a |

Note on "true text redaction": the shipped package (`src`) does **not** use
PyMuPDF redaction (`add_redact_annot` / `apply_redactions` do not appear in
`src`). They appear only in the unshipped prototype
`test/word-level-editing/prototype.py`, and in `pdfnest-worker` (outside this
repository). Any future redaction feature should follow the boundary policy.

## Tests (`tests/`)

Tests build their fixture PDFs with PyMuPDF and inspect outputs with it.
"Replacement" for fixtures means a permissive writer (reportlab, pikepdf or
pypdf) so tests stop depending on PyMuPDF; "inspection" means reading
annotations, text or pixels with pypdf, pikepdf or pypdfium2.

| File | Uses | Replacement | Risk |
|---|---|---|---|
| `tests/test_raster_admission.py` (18 refs) | `monkeypatch.setattr(<module>.fitz, "open", ...)` at lines 76, 90, 235, 278, 293, 320, 345, 376, 386, 431; `FakeDocument` stand-ins; `Rect`/`Matrix` | Fakes must target the future adapter instead of `module.fitz` | M: tests depend on the module attribute name `fitz` (PyMuPDF internals via monkeypatching) |
| `tests/test_native_rotated_region_markup.py` (19) | build rotated native PDFs, `Rect`, annotation read-back | reportlab/pikepdf for fixtures; pikepdf for reading annotations | M |
| `tests/test_manual_rotated_region_markup.py` (13) | rotated pages, `Rect`, `Matrix`, rendered bbox via pixmap | pypdfium2 render for pixels | M |
| `tests/test_region_markup.py` (12) | fixtures, annotation types/colours, password (`PDF_ENCRYPT_AES_256`, `FileDataError`) | pikepdf (encryption, annotations) | M: error class names are PyMuPDF-specific |
| `tests/test_raster_metadata.py` (5) | `Document`, `Page`, pixel/geometry checks | pypdfium2 | M |
| `tests/test_scanned_table_recognition.py` (4) | build scanned/table PDFs; background pixel check | reportlab + Pillow | S |
| `tests/test_structured_reconstruction.py` (4) | scanned and native-table PDFs, annotation read-back | reportlab/pikepdf | S |
| `tests/test_parallel_pages.py` (3), `tests/test_parallel_probes.py` (3) | `pymupdf.open` to build/inspect PDFs | reportlab/pikepdf | S |
| `tests/test_raster_direct_pixmap.py` (3) | direct pixmap copy equals PNG round trip (`Rect`, `get_pixmap`) | tied to the raster sink; migrate with `geometry.py` | M |
| `tests/test_structured_single_open.py` (3) | `monkeypatch.setattr(pymupdf, "open", tracking)` to count opens | retarget to adapter `open` | M: depends on PyMuPDF `open` identity |
| `tests/test_apply_markup_result_reuse.py` (2) | canonicalise PDF through `pymupdf.open` | pikepdf | S |
| `tests/test_renderers_and_doctor.py` (2) | reads output text layer | pypdfium2 / pdfminer.six | M |

Also relevant: `tests/fixtures/normal_text.pdf` (1,706 bytes) is a binary fixture;
see the authorship section of the report for its provenance (not recorded in
the repository).

## Benchmarks and development scripts

| File | Uses | Replacement | Risk |
|---|---|---|---|
| `benchmarks/profile_baseline.py:65-71,171-185,240-249,424` | builds fixture PDFs; wraps `pymupdf.open` and **monkey-patches `pymupdf.Page.get_pixmap`** to count/size rasters | re-instrument the adapter, not the library | M: instruments PyMuPDF internals |
| `benchmarks/run_parity.py:214-216,359-394` | reads artefact summary, builds image/mixed PDFs, fixture metadata | pikepdf/reportlab | S |
| `test/word-level-editing/prototype.py` (31 refs) | prototype: words, rects, pixel diff, image hashes, `add_redact_annot`/`apply_redactions`, `insert_text`, `insert_image`, `extract_image`, `get_pixmap` | **not** shipped (outside `tests/` `testpaths`, outside the package). Decide whether to keep it, port it, or retire it | L if kept: true text redaction plus text/image insertion; the hardest class to replace (pikepdf content-stream rewriting) |
| `test/word-level-editing/compare_pdf.py` (8), `generate_synthetic_artifacts.py` (4), `test_word_level_editing.py` (5) | rendering and fixture generation for the prototype | same as above | S/M |

## Documentation that names PyMuPDF (no code)

`README.md` (3), `docs/architecture.md` (1), `docs/extraction_dependency_map.md`
(8), `docs/performance-baseline.md` (5), `docs/region_markup.md` (5),
`docs/releases/0.1.11.md` (1), `test/word-level-editing/README.md` (1) and two
results notes under `test/word-level-editing/results/`. These must be
reworded when the migration lands.

## Summary by area

| Area | Files | Replacement candidate | Difficulty |
|---|---|---|---|
| Open, password, page iteration | `orchestration.py`, `markup.py`, `structured.py`, `validation.py` | pypdfium2 / pikepdf | M |
| Native words and text | `native.py` | pdfminer.six / pdfplumber, pypdfium2 text | L |
| Structured text (blocks, fonts) | `structured.py`, `markdown_support.py` | pdfminer.six layout, pdfplumber chars | L |
| Rendering to raster | `geometry.py` | pypdfium2 | M |
| Geometry types only | `adapters/tesseract.py`, `geometry.py` | own `Rect`/`Matrix` | S |
| Image-to-PDF | `image_pages.py` | reportlab / pikepdf / pypdf | M |
| Annotation writing | `markup.py` | pikepdf / pypdf | L |
| Searchable-PDF text layer | `renderers/searchable_pdf.py` | pikepdf + fontTools, or reportlab overlay + pypdf merge | L |
| Output validation | `renderers/validation.py` | pypdfium2 + pikepdf | M |
| Test fixtures and read-back | 13 test files | reportlab / pikepdf / pypdfium2 | S to M |
| Benchmarks, prototype | `benchmarks/`, `test/word-level-editing/` | adapter-level instrumentation | S to L |

## Suggested migration order

The goal is to keep the parity tests meaningful: at each step only one
capability changes, and the frozen parity baseline
(`docs/pdfnest_frozen_baseline.md`, `benchmarks/run_parity.py`) is rerun.

1. **Introduce the adapter package** (single place that imports PyMuPDF) with
   no behaviour change. Retarget the tests that monkeypatch `module.fitz`
   (`test_raster_admission.py`, `test_structured_single_open.py`,
   `benchmarks/profile_baseline.py`) at the adapter so they stop depending on
   a module attribute named `fitz`.
2. **Own geometry types** (`Rect`, `Matrix`) in the SDK: removes PyMuPDF from
   `adapters/tesseract.py` and the geometry half of `geometry.py`.
3. **Move test fixture generation and read-back** to reportlab / pikepdf /
   pypdfium2. Do this early so later steps are checked by tests that no longer
   share PyMuPDF with the code under test.
4. **Rendering** (`geometry.render_page_pixmap`) to pypdfium2. Compare OCR
   output, not pixels, against the baseline; expect small raster differences
   and re-baseline deliberately.
5. **Image-to-PDF** (`image_pages.py`), which is small and self-contained.
6. **Open/password/validation plumbing** (`orchestration.py`, `validation.py`).
7. **Native words and structured text** (`native.py`, `structured.py`,
   `markdown_support.py`). Highest parity risk; run both engines side by side
   on the corpus and record differences before switching.
8. **Annotation writing** (`markup.py`).
9. **Searchable-PDF text layer** (`renderers/searchable_pdf.py`) last: it is the
   hardest piece and its validator (step 6) should already be engine-neutral.
10. Remove `pymupdf` from `dependencies`, update docs, and decide the fate of
    `test/word-level-editing/`.

Unverified: replacement candidates were not trialled in this repository; the
risk ratings are judgement from reading the call sites.
