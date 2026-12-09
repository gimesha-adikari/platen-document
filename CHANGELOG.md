# Changelog

## 0.2.5 - 2026-12-09

Summary:

- Ruled tables on scanned pages: with `enable_scanned_table_recognition=True`,
  tables drawn with ruling lines on `IMAGE_SCAN` pages become table elements.
- New counts-only warnings `RULED_TABLES_RECOGNIZED:<n>:<page>` and
  `RULED_TABLE_CANDIDATES_LEFT_AS_TEXT:<n>:<page>` (and
  `RULED_TABLE_DETECTION_LIMITED:<n>:<page>` when a work cap is hit).
- Hardening for untrusted rasters: the ruled-table detector never fails a
  page and caps its work per page (pixels, line bands, line groups, tables,
  cells, 2 s wall time).

### Added

- **Ruled tables on scanned pages.** With
  `enable_scanned_table_recognition=True`, tables drawn with ruling lines on
  `IMAGE_SCAN` pages -- label/value forms, grade tables, small range tables
  -- become table elements (`data["reconstruction"] ==
  "ruled-grid-ocr-table-v1"`). A new Pillow-only detector
  (`platen_document.engine.ruled_tables`) runs once per page on the raster
  that table-aware OCR already has; it adds no OCR pass and about 0.06 s CPU
  per 200 dpi page. It corrects a skew of up to 2 degrees, bridges scanner
  dropouts, adds a missing outer border when at least three rules share their
  ends and an inner rule crosses them, and detects merged cells from missing
  inner rules. OCR tokens go to the cell containing their centre; the first
  grid row is the header row; several tables per page are allowed; lines
  inside a table are no longer headings or paragraphs. Warnings
  `RULED_TABLES_RECOGNIZED:<count>:<page>` and
  `RULED_TABLE_CANDIDATES_LEFT_AS_TEXT:<count>:<page>` carry counts only.
- `PageResult.ruled_tables`: optional, the detected grids in pixel
  coordinates of the OCR raster (`RuledTableDetection`). It is `None` unless
  scanned-table recognition found a grid or hit a work limit, and is omitted
  from `DocumentResult.to_dict()` when `None`.

### Hardening for untrusted rasters

- `detect_ruled_tables()` never raises: any internal error (including
  `MemoryError`) returns no grids. The structured step that places OCR words
  into grids is guarded the same way, so a ruled-table failure never fails a
  page; the page stays text.
- Work caps per page: rasters above 12 MP are reduced before analysis (the
  page pipeline already caps rasters at 10 MP); more than 400 ruling-line
  bands per orientation, 50,000 raw dark-run bands, 200 line groups,
  40 tables or 2,500 grid cells, or more than 2 s of wall time, end detection
  with no grids. `RuledTableDetection.limits` names the caps that were hit.
- A capped or failed page carries the counts-only warning
  `RULED_TABLE_DETECTION_LIMITED:<count>:<page>` (`count` is the number of
  limits hit).
- Pixel modes: transparent pixels count as white paper (RGBA, LA, palette
  transparency), and modes without a direct grayscale conversion (LAB) are
  read through RGB instead of raising.
- Placing OCR words into cells uses an indexed lookup instead of scanning
  every cell for every word; grids whose edges a stacked-grid merge left out
  of order are rejected (`malformed`).

### Conservative rules

- A grid becomes a table only with at least 2 rows and 2 columns that hold
  text. Single frames, boxed paragraphs, single rows or columns, digit-box
  strips, underlines and signature lines stay text, and so does a grid with a
  cell of more than 40 OCR tokens (a boxed paragraph).
- An aligned-numeric or simple OCR table that overlaps a grid keeps
  precedence and is emitted unchanged.
- `MIXED` and rotated pages are not changed.
- Grid lines are erased before OCR only on pages where the existing
  long-line erase already runs, so OCR input is unchanged elsewhere.

Unchanged behaviour: the Markdown, structured JSON and OCR JSON of the five
structure fixtures are byte-identical under the default and the worker
configuration.

## 0.2.4 - 2026-12-09

Summary:

- Scanner-app watermarks no longer turn scans into `MIXED` pages.
- Repeated scanner-app stamps are removed from structured output.
- Table rows and form lines are no longer OCR headings.
- Low-confidence OCR noise lines are dropped from structured output.

Changed behaviour with the default configuration: in the `scanned` test
fixture, the table rows "Region Staff Sites" and "North 41 6" are no longer
headings and are now joined in one paragraph (an accepted result of the
heading word-gap guard). The worker configuration is unaffected.

### Fixed

- **Scanner-app watermarks no longer turn scans into MIXED pages.** A scan
  whose only native text is a short stamp in a page margin (for example a
  scanner app's name next to its logo) was classified `MIXED`, so its
  structured output used the MIXED path: pdfplumber tables (an empty 1x4
  table on such a scan), no OCR table reconstruction and no OCR heading
  sizes. Such a page is now `IMAGE_SCAN` (reason
  `SCAN_IMAGE_WITH_MARGINAL_NATIVE_TEXT`) when all of these hold: at most 20
  native characters, every native word within 6% of the nearest page edge,
  native words covering under 1% of the page, and one image covering at least
  70% of it. OCR still runs on the rendered page and the native text layer is
  kept. A near-full-page picture whose only text is a short caption in that
  edge band is treated the same way, like the same picture without a caption.
- **Repeated scanner-app stamps are removed from structured output.** When
  the same short native span (at most 20 characters) with a small image next
  to it sits at the same place (within 1% of the page size, measured from the
  nearest corner) on at least 3 pages and at least 60% of a document's pages,
  the OCR tokens inside the span and logo boxes are dropped from that
  document's `IMAGE_SCAN` pages before structuring. Documents under 3 pages,
  repeated text without an image next to it (such as a company name in the
  footer), and page numbers are not affected. The PDF and searchable-PDF
  output are unchanged.

- **Table rows and form lines are no longer OCR headings.** On scanned
  pages, an upper-case or large line such as a grade-table row ("MATHEMATICS",
  then "A" in the next column) could become a Markdown heading. A line whose
  widest gap between two consecutive words is more than 3x its height is now
  read as columns, not as a heading, in both OCR heading rules (case-based and
  font-size-based). Headings with wide, justified spacing up to that gap stay
  headings; a two-word line stretched further becomes ordinary text.

- **Low-confidence OCR noise lines are dropped from structured output.** An
  OCR line with a mean word confidence under 45 that is mostly non-letters or
  has at most 3 visible characters (specks, ruling fragments) no longer
  reaches the structured result and Markdown. Lines of mostly letters (such
  as handwriting; combining marks, like Sinhala and Tamil vowel signs, count
  as letters) are kept whatever their confidence, and short lines recognised
  at 45 or above (a list number, a bullet, a page number) stay. A page that
  lost such lines gets the warning
  `LOW_CONFIDENCE_OCR_LINES_DROPPED:<count>:<page index>`, which carries the
  count only, never the dropped text; validation is not affected.

## 0.2.3 - 2026-12-09

### Fixed

- **AUTO language detection no longer fails pages it cannot identify.** With
  `language="auto"`, a page that gave no usable language evidence (a blank
  scanned page, or text with no detectable script, such as numbers only) raised
  `LanguageDetectionUncertainError`. The page was marked `FAILED`, the
  structured result's validation reported `OCR_PAGE_FAILED`, and consumers that
  require a valid result rejected the whole document. Such a page is now
  recognized with the languages AUTO detected on the document's other pages
  (most frequent first, at most three), or English when no page had a detected
  language:
  - a page with no recognized text settles exactly as with an explicit
    language (`BLANK` in the structured result) and gets no extra warning;
  - a page with text keeps it and gets the warning
    `LANGUAGE_DETECTION_UNCERTAIN:<page index>` in the structured result and
    the Markdown facade's `warnings`.

  The page's language metadata stays honest: status `UNDETERMINED`, no
  detected languages, and the detector's reason, scripts and confidence. These
  pages are recognized after the document's other pages, so in AUTO mode their
  progress callback arrives last; results keep page order. Pages with
  conflicting script evidence (status `UNCERTAIN`) still fail as before.
  Explicit-language results are unchanged.

## 0.2.2

### Added

- **`password=` on the structured and Markdown paths.**
  `DocumentProcessor.extract_document`, `to_markdown` (when given a path) and
  `extract_markdown` accept `password=` with the same meaning as
  `extract_text`: it is ignored for unencrypted files and opens encrypted ones.
  `StructuredDocumentProcessor.process_document` forwards it to OCR and to
  pdfplumber.

### Changed

- **Typed password errors in the advanced API.** A missing password raises
  `PasswordRequired`, a rejected one `WrongPassword`, from `extract_text`,
  `extract_document`, the Markdown methods and `apply_markup_regions`. Both
  classes now also subclass `ValueError` and keep the words "PDF password
  authentication failed" in their message, so existing `except ValueError`
  handlers keep working. The internal error is kept as `__cause__`.
- **Markdown lists.** Blocks whose lines start with list markers (`•`, `▪`,
  `-`, `*`, `1.`, `1)`, `a)`) are split into paragraphs and lists with one item
  per marker. Items merged on one line (`• A • B • C`, `1. A 2. B 3. C`) are
  split, both when the result is built and when it is rendered. Numbers,
  hyphens and references inside prose (`Section 2.`) are not split.
- **Markdown heading levels.** The existing classifier still decides what is a
  heading. Levels now follow the rank of the document's heading styles (font
  size, then weight), starting at the classifier's top level. Documents with a
  single heading style keep their old levels.
- **Pipes in Markdown text.** `|` in paragraphs, headings, list items and
  captions is escaped as `\|`. Tables are written as before.
- **Structure on scanned pages.** OCR'd pages get heading levels from an
  estimate of each line's font size (taking letter shapes into account), used
  only when the OCR confidence is at least 70. Common OCR misreadings of `•`
  (`¢`, `«`, `°`) are accepted as bullets. On pages that mix a text layer with
  images, the size estimate is not used. An OCR line that repeats a heading of
  the text layer takes that heading's level, and other headings keep their
  levels.

### Fixed

- **Searchable PDFs of scanned pages with a `/Rotate` attribute.** The invisible
  text layer is written in the page's displayed orientation, so it lines up
  with the page as shown. The facade no longer raises `NotSupported` for such
  pages, and the advanced layer no longer fails its reading-order check on
  them.
- **Sideways words in searchable PDFs.** Words whose box is much taller than
  wide (a sideways scan, or an upright scan shown sideways by `/Rotate`) are
  written along their box. Before, they were written horizontally and could run
  off the page edge, where they were cut short in the text layer.

### Known limitations

- Searchable PDFs: pages that need OCR but contain no embedded image still
  raise `NotSupported`. In mixed-document outputs, outlines and document
  metadata are not carried over.
- Image regions on pages classified as a suspicious text layer are read by the
  whole-page OCR pass only. A small amount of text in small pictures can be
  missed there (measured on private samples: 31 dictionary words over 12
  pages). See [docs/design/0.2.2.md](docs/design/0.2.2.md).
- The default OCR language is `eng`, which does not cover Sinhala or Tamil
  script. For such documents pass `language="eng+sin+tam"` (or
  `language_mode="auto"`) in the advanced API, or `languages=` in the facade.

## 0.2.1

### Added

- **OCR engine choice.** `EngineConfiguration(ocr_engine=...)` selects which
  Tesseract engine serves routes that use Tesseract:
  - `"auto"` (default): unchanged 0.2.0 behaviour. The bundled `tesserocr`
    engine is tried before the system `tesseract` binary, and PP-OCR still comes
    first for `AUTO`/`QUALITY`/`GEOMETRY` routing when it is installed.
  - `"system"`: only the system `tesseract` binary, through the hardened
    subprocess runner, as in 0.1.11. `tesserocr` is never constructed or
    imported, and results report `tesseract_v2` provenance.
  - `"bundled"`: only `tesserocr`. If it cannot load, OCR fails with a typed
    `EngineUnavailable` error that carries a hint, without falling back to the
    system binary. Automatic language detection (`language="auto"`) is refused
    in this mode because it probes with the system binary.

  Use it from the facade with `pd.open(path, config=EngineConfiguration(ocr_engine="system"))`.
  Invalid values raise `ConfigurationError`.
- **`PLATEN_DOCUMENT_OCR_ENGINE`** environment variable with the same values. It
  is read by `EngineConfiguration.from_env()`, so it applies when no
  configuration is passed (`DocumentProcessor()`, `pd.open(path)`) and in the CLI.
  An explicitly passed `EngineConfiguration` wins, as with the other
  `PLATEN_DOCUMENT_*` settings.
- `doctor` and `DocumentProcessor.capabilities()` report the selected mode
  (`ocr_engine.mode`), the active engine and the preference order for that mode.
  In `system` mode the `tesserocr` section is reported as not probed.

## 0.2.0

> **Licence change.** 0.2.0 is the first release under the **GNU Affero General
> Public License v3.0 or later** (`AGPL-3.0-or-later`), with a commercial licence
> available from the author ([COMMERCIAL.md](COMMERCIAL.md)). Releases up to and
> including 0.1.11 were published under the Apache License 2.0 and remain
> available under it ([LICENSE-APACHE-2.0](LICENSE-APACHE-2.0), [NOTICE](NOTICE)).

### Added

- **`pd.open` / `pd.convert` facade.** `import platen_document as pd`, then
  `pd.open("file.pdf")` returns a lazy `Document` with `.text`, `.pages[i].text`,
  `.markdown()`, `.tables`, `.searchable(out)`, `.highlight(terms, out)` and
  `.to_dict()`. `pd.convert(src, dst)` writes Markdown, text, JSON or a searchable
  PDF, chosen from the output extension. Every call accepts the same options:
  `password`, `pages`, `languages`, `timeout` and `cancel`. OCR runs only on pages
  without a usable text layer, and results report which pages used OCR.
  See [docs/quickstart.md](docs/quickstart.md) and
  [docs/design/0.2-facade.md](docs/design/0.2-facade.md).
- **Typed results and errors.** Results are frozen dataclasses with `to_dict()`,
  matching a versioned JSON schema shipped in the package (`pd.schema_path()`,
  schema version 1.0). Facade errors derive from `pd.PlatenError` and carry a stable
  `code` and a `hint` (`PasswordRequired`, `WrongPassword`, `CorruptDocument`,
  `PageOutOfRange`, `LanguageDataMissing`, `OperationTimeout`,
  `OperationCancelled`, `NotSupported`, and others).
- **CLI `convert` subcommand.** `platen-document convert in.pdf out.md` takes
  `--pages`, `--languages`, `--timeout` and `--password`/`--password-file`.
  Errors print their code and a hint. Existing subcommands are unchanged.
- **Bundled OCR engine.** `pip install platen-document` now installs `tesserocr`,
  which bundles libtesseract, and the package ships English and orientation (OSD)
  language data. English OCR therefore needs no system Tesseract on platforms
  with a `tesserocr` wheel. The system Tesseract adapter remains the fallback.
  See [docs/ocr-engines.md](docs/ocr-engines.md).
- **Searchable PDFs of mixed documents** in the facade. Pages with a usable text
  layer are copied through; scanned pages get an invisible OCR text layer. Page
  order, sizes and rotation are kept.
- `py.typed` marker. `platen_document.__version__` is read from the installed
  package metadata.

### Changed

- `import platen_document` is lazy. Every existing name still imports, but
  importing the package no longer loads the engine or PDF libraries (measured
  about 250 ms down to about 8 ms).
- Dependencies: `pymupdf` is capped at `>=1.28.0,<2`, because PyMuPDF 2.x pulls in
  onnxruntime, numpy and networkx (about 350 MB per environment, and onnxruntime
  has no Intel-Mac wheel) and is untested with this SDK. `pypdfium2` is now a
  declared dependency; it was already installed through pdfplumber.
- The `DocumentProcessor` / `EngineConfiguration` API is unchanged.

### Fixed

- The system Tesseract adapter parses TSV output without CSV quoting. Before
  this fix, a word starting with a double quote swallowed the rows after it, and
  a real page lost most of its words.

### Known limitations

- There is no `tesserocr` wheel for Linux aarch64 with musl (Alpine ARM).
  `pip install` attempts a source build there; use system Tesseract with its
  development headers, or another base image.
- The bundled engine needs macOS 15 or later (the `tesserocr` wheels are tagged
  `macosx_15_0`). On older macOS, pip attempts a source build of `tesserocr`,
  which needs Tesseract development files; otherwise use system Tesseract.
- Windows ARM64 has no `tesserocr` wheel. The dependency marker skips it there
  and the SDK uses the system Tesseract adapter.
- Searchable PDFs: scanned pages that carry a `/Rotate` page attribute, and pages
  that need OCR but contain no embedded image, raise `NotSupported`. The
  advanced layer fails the same way. In mixed-document outputs, outlines and
  document metadata are not carried over.
- `AUTO` language detection still needs the system Tesseract binary, and it is
  not offered by the facade.
- Page timeouts are advisory, because libtesseract cannot be interrupted
  mid-page. Facade `timeout` and `cancel` are checked between pages.
- Facade engine calls are serialised process-wide: PyMuPDF and PDFium are not
  thread-safe.
