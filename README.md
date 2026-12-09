![platen-document cover](cover.png)

# platen-document

**A local-first Python SDK for PDF processing, OCR, document extraction, searchable PDFs, Markdown conversion, and PDF markup.**

`platen-document` is a standalone document-processing SDK extracted from
PDFNest's OCR V2 engine.

It runs locally and does not require the PDFNest backend, PostgreSQL, Redis,
Dramatiq, authentication, billing, HTTP services, or application storage.

## Features

- One-line `pd.open` / `pd.convert` API with typed results and errors
- Native PDF text extraction
- Automatic native/scanned-page routing
- Local Tesseract OCR
- Explicit OCR language selection
- Structured document extraction
- Word, line, block, and reading-order results
- Headings, lists, and bounded table extraction
- Markdown rendering
- Searchable PDF generation with invisible OCR text
- Highlight, Underline, and Strikeout markup
- Region-based PDF annotation
- OCR-aware region markup
- Extraction provenance and validation metadata
- Cooperative cancellation and progress callbacks
- Local environment and capability diagnostics

---

## Installation

`platen-document` requires **Python 3.12 or newer**.

Install the SDK from PyPI:

```bash
pip install platen-document
```

### OCR engine

English OCR works out of the box: `pip install platen-document` installs the
[`tesserocr`](https://pypi.org/project/tesserocr/) wheel (which bundles the
Tesseract engine) and the package ships the English and orientation language
data, so no system package and no download is needed.

A system **Tesseract OCR** installation is only needed when

- your platform has no `tesserocr` wheel (for example Windows ARM64 or macOS
  older than 15; the SDK then uses the system Tesseract automatically), or
- you want extra languages through the system packages, or use `AUTO`
  language detection.

On Ubuntu/Debian:

```bash
sudo apt update
sudo apt install tesseract-ocr
```

Additional languages for the bundled engine are supplied through
`PLATEN_DOCUMENT_TESSDATA_DIR` or `TESSDATA_PREFIX`. See
[docs/ocr-engines.md](docs/ocr-engines.md) for engine selection, languages and
the platform support table.

Verify the SDK and your local OCR environment:

```bash
platen-document doctor
```

---

## Quick start

```python
import platen_document as pd

with pd.open("scan.pdf") as doc:          # lazy: nothing runs until you ask
    print(doc.text)                        # OCR only on pages without a text layer
    print(doc.pages[0].text)               # one page
    print(doc.markdown())                  # structured Markdown
    doc.searchable("scan-searchable.pdf")  # invisible OCR text layer
    doc.highlight(["invoice", "total"], "scan-highlighted.pdf")

pd.convert("scan.pdf", "scan.md")          # .md, .txt, .json or .pdf (searchable)
```

Every call takes the same options: `password`, `pages` (`"1-3,5"`, `[1, -1]`),
`languages` (`"en"`, `["eng", "deu"]`), `timeout` (seconds) and `cancel` (a
`threading.Event` or a callable). Results are frozen dataclasses with
`to_dict()` matching a versioned JSON schema shipped in the package
(`pd.schema_path()`), and every error is a `pd.PlatenError` with a stable
`code` and a `hint`:

```python
try:
    text = pd.open("locked.pdf").text
except pd.PasswordRequired as exc:
    print(exc.code, exc.hint)
```

From the shell:

```bash
platen-document convert scan.pdf scan.md --pages 1-3 --languages en
```

More copy-paste examples: [docs/quickstart.md](docs/quickstart.md). The
design and its limits are in [docs/design/0.2-facade.md](docs/design/0.2-facade.md).

### Advanced layer

`DocumentProcessor` and `EngineConfiguration` remain available, unchanged, for
full control over routing, profiles, language detection and canonical results.
The facade is built on them and gives the same text for the same file and
settings.

```python
from platen_document import DocumentProcessor

processor = DocumentProcessor()

# Extract text
text_result = processor.extract_text("document.pdf")
print(processor.render_text(text_result))

# Extract structured document data
document = processor.extract_document("document.pdf")

# Convert structured output to Markdown
markdown = processor.to_markdown(document)
print(markdown)

# Create a searchable PDF from a scanned document
processor.make_searchable_pdf(
  "scanned.pdf",
  "scanned-searchable.pdf",
)
```

---

## Core workflows

### Text extraction

```python
from platen_document import DocumentProcessor

processor = DocumentProcessor()

result = processor.extract_text("document.pdf")

print(result.text)
```

The default routing behavior preserves validated native PDF text when
appropriate and uses OCR when required.

---

### Structured document extraction

```python
from platen_document import DocumentProcessor

processor = DocumentProcessor()

document = processor.extract_document("document.pdf")
```

Structured extraction can include canonical document elements such as:

- words;
- lines;
- blocks;
- reading order;
- headings;
- lists;
- simple tables;
- provenance metadata; and
- validation results.

---

### Markdown conversion

```python
from platen_document import DocumentProcessor

processor = DocumentProcessor()

document = processor.extract_document("document.pdf")
markdown = processor.to_markdown(document)

print(markdown)
```

---

### Searchable PDFs

Scanned PDFs can be converted into searchable PDFs by rendering invisible OCR
text over the original pages.

```python
from platen_document import DocumentProcessor

processor = DocumentProcessor()

processor.make_searchable_pdf(
  "scanned.pdf",
  "scanned-searchable.pdf",
)
```

Applications that need the canonical searchable-PDF profile can extract once
and reuse the result during rendering:

```python
from platen_document import DocumentProcessor, OCRProfile

processor = DocumentProcessor()

result = processor.extract_text(
  "scanned.pdf",
  profile=OCRProfile.SEARCHABLE_PDF_V2,
)

processor.make_searchable_pdf(
  "scanned.pdf",
  "scanned-searchable.pdf",
  result=result,
  job_id="optional-diagnostic-correlation",
)
```

Passing the existing result avoids performing a second OCR pass.

---

## OCR routing and execution controls

`extract_text()` supports the engine's routing policy together with optional
cooperative execution controls such as:

- `cancellation_check`;
- `page_timeout_seconds`;
- `page_progress_callback`; and
- explicit OCR routing.

The default routing policy preserves validated native text when appropriate.

Applications that require OCR-only behavior can explicitly select:

```python
result = processor.extract_text(
  "document.pdf",
  routing_policy="FORCE_OCR",
)
```

`FORCE_OCR` changes the selected route without changing the SDK's default
behavior for other consumers.

The SDK exposes these controls for application adapters but does not own
application jobs, queues, or persistent storage.

---

## Scanned table recognition

For upright scanned pages containing clear ruled tables, bounded table-aware
structured extraction can be enabled explicitly.

```python
from platen_document import (
  DocumentProcessor,
  EngineConfiguration,
)

processor = DocumentProcessor(
  EngineConfiguration(
    enable_scanned_table_recognition=True,
  )
)

structured = processor.extract_document(
  "scanned-table.pdf"
)
```

This path removes detected long ruling lines before the same OCR pass and
reconstructs conservative aligned numeric rows. On scanned (`IMAGE_SCAN`)
pages it also turns tables drawn with ruling lines -- forms, grade tables,
small range tables -- into table elements: the grid is detected once on the
page raster (Pillow only, no extra OCR pass), each OCR word goes to the cell
containing its centre, and the first grid row is the header row. Several
tables per page are supported.

Grids stay text unless their text fills at least two rows and two columns;
boxed paragraphs, single frames, underlines and signature lines are never
tables. An aligned numeric table that overlaps a grid keeps precedence.
Warnings report counts only.

It is designed for bounded, clearly structured scanned tables rather than
arbitrary table recognition.

The feature is disabled by default:

```python
enable_scanned_table_recognition=False
```

This keeps the default OCR and structured-extraction behavior stable for
existing consumers.

---

## Reusing an OCR result for query markup

`DocumentProcessor.apply_markup()` accepts an optional `result=` (a
`DocumentResult` from `extract_text()` for the same PDF). OCR is then skipped;
the result is validated like `apply_markup_regions()` does and must cover
every page. Without `result=` behavior is unchanged.

## Opt-in page parallelism

`EngineConfiguration(max_parallel_pages=N)` (env
`PLATEN_DOCUMENT_MAX_PARALLEL_PAGES`) lets Tesseract OCR of independent pages
overlap. The default is 1 (serial, unchanged). The effective count never
exceeds the global Tesseract limit (`GLOBAL_TESSERACT_CAPACITY`, default 2),
results and progress callbacks stay in page order and equal the serial result,
and AUTO language detection and PP-OCR pages still run serially (the
independent first-round AUTO probes do overlap within the same cap, with an
unchanged decision). The one exception is an AUTO page whose language cannot
be identified (see below): it is recognized after the other pages, so its
progress callback comes last. If Tesseract
itself is multi-threaded, consider `OMP_THREAD_LIMIT=1` to avoid
oversubscribing CPUs.

## Pages AUTO language detection cannot identify

With `language="auto"`, each scanned page is probed to choose its OCR
languages. Some pages give no usable evidence: a blank scanned page, or text
with no detectable script (numbers only, very little text, low confidence).
Such a page is not a failure. It is recognized with the languages AUTO
detected on the document's other pages, most frequent first (at most three),
or English when no page had a detected language.

- A page with no recognized text comes out exactly as it would with an
  explicit language (`BLANK` in the structured result), with no extra warning.
- A page with text keeps it, and the structured result (and the Markdown
  facade's `warnings`) carries `LANGUAGE_DETECTION_UNCERTAIN:<page index>`.

The page's language metadata still says the language was not detected
(`status` `UNDETERMINED`, no detected languages, the detector's `reason`).
Pages with conflicting script evidence (`UNCERTAIN`) still fail with
`LanguageDetectionUncertainError`, as before.

## Dropped low-confidence OCR lines

OCR lines that are noise (mean word confidence under 45 and mostly
non-letters, or at most 3 visible characters) are not part of the structured
result. A page that lost such lines carries the warning
`LOW_CONFIDENCE_OCR_LINES_DROPPED:<count>:<page index>` in the structured
result's page and document warnings. It holds the count only,
never the dropped text, and validation is not affected.

## Ruled-table warnings

With `enable_scanned_table_recognition=True`, a scanned page whose ruled grids
were examined can carry these structured-result warnings. Each holds counts
only, never cell text, and validation is not affected:

- `RULED_TABLES_RECOGNIZED:<count>:<page index>`: ruled grids emitted as
  table elements.
- `RULED_TABLE_CANDIDATES_LEFT_AS_TEXT:<count>:<page index>`: grids that stayed
  text (blank forms, boxed paragraphs, a cell of more than 40 words).
- `RULED_TABLE_DETECTION_LIMITED:<count>:<page index>`: the detector hit
  `<count>` work limits (too many ruling lines, line groups, tables or cells,
  the 2 s per-page time budget, or an internal error) and the page stays text
  with no ruled tables; this is not a page failure. A raster over 12 MP is
  reduced before analysis and also counts as a limit; the page pipeline caps
  rasters at 10 MP, so it only applies to direct `detect_ruled_tables` calls.

## Region-based markup

`DocumentProcessor.apply_markup_regions()` supports typed, one-based page
regions in the existing visible CropBox-relative PDF-point coordinate space.

Supported workflows include:

- manual region annotation;
- OCR-aware region annotation;
- Highlight;
- Underline;
- Strikeout;
- per-region colors;
- cooperative cancellation;
- progress callbacks; and
- reuse of an existing `DocumentResult`.

Manual regions can be annotated without OCR.

OCR-aware regions can reuse an existing public `DocumentResult` to avoid a
second extraction pass. If no result is supplied, the SDK can perform one
public `extract_text()` pass.

See:

[Region markup API guide](docs/region_markup.md)

for the complete coordinate, password, result, overlap, and geometry contract.

### Region geometry

Version `0.1.1` fixed native rotated-page region selection without changing
the public visible-region API or OCR/scanned geometry behavior.

Version `0.1.2` extended the same coordinate contract to manual region
annotation.

Visible input rectangles are mapped exactly once into canonical PDF coordinates
at the PyMuPDF writer boundary.

Native PyMuPDF word boxes remain in unrotated PDF coordinates, while OCR boxes
retain their existing visible-space behavior.

---

## Configuration

Python dependencies are declared in `pyproject.toml`.

The SDK uses the bundled `tesserocr` engine and its packaged English data when
available, and otherwise discovers the local Tesseract executable, tessdata
directory, and installed language packs.

It does **not** install operating-system packages or download OCR models.

Custom paths can be configured explicitly:

```python
from platen_document import (
  DocumentProcessor,
  EngineConfiguration,
)

processor = DocumentProcessor(
  EngineConfiguration(
    tesseract_binary="/usr/bin/tesseract",
    tessdata_dir="/usr/share/tesseract-ocr/5/tessdata",
  )
)
```

The engine also retains its tessdata fallback behavior, including fallback from
a stale `TESSDATA_PREFIX` when a known local system directory is available.

---

## Raster DPI metadata

OCR raster images normally contain the configured DPI in their PNG metadata.

Applications that need to reproduce a historical OCR input contract can use the
public compatibility policy:

```python
from platen_document import (
  DocumentProcessor,
  EngineConfiguration,
  RasterDpiMetadataPolicy,
)

processor = DocumentProcessor(
  EngineConfiguration(
    raster_dpi=144,
    raster_dpi_metadata_policy=(
      RasterDpiMetadataPolicy.OMIT_DPI
    ),
  )
)
```

The default is:

```python
RasterDpiMetadataPolicy.EMBED_DPI
```

`OMIT_DPI` changes only the encoded PNG DPI metadata.

It does not change:

- raster dimensions;
- rendered pixels;
- page geometry;
- OCR language selection; or
- routing policy.

This option is intended for consumer-specific compatibility requirements.

---

## Diagnostics

Inspect the local SDK environment with:

```bash
platen-document doctor
```

The command reports safe local capability metadata such as OCR and runtime
availability.

It does not know about PDFNest:

- users;
- guests;
- quotas;
- jobs;
- queues;
- storage providers;
- authentication;
- billing; or
- application secrets.

Capabilities can also be inspected programmatically:

```python
from platen_document import DocumentProcessor

processor = DocumentProcessor()

capabilities = processor.capabilities()

print(capabilities)
```

---

## Local-first architecture

`platen-document` is intentionally independent of the PDFNest application
runtime.

The SDK can process local documents without:

```text
PDFNest backend
PostgreSQL
Redis
Dramatiq
Frontend services
HTTP APIs
Authentication
Billing
Cloud storage
Application job orchestration
```

Applications remain responsible for concerns such as:

- authentication;
- authorization;
- quotas;
- rate limits;
- durable job orchestration;
- storage;
- cleanup;
- API routes; and
- user interfaces.

This keeps the SDK usable as a standalone document-processing library.

---

## PDFNest integration

PDFNest uses independent execution boundaries that allow document-processing
consumers to select between its internal implementation and this SDK.

Current integration boundaries include:

- OCR Text V2 — `OCR_TEXT_ENGINE`
- Searchable PDF V2 — `SEARCHABLE_PDF_ENGINE`
- Document Extraction V2 — `DOCUMENT_EXTRACTION_ENGINE`
- PDF-to-Markdown V2 — `PDF_TO_MARKDOWN_ENGINE`
- OCR-aware Highlight / Underline / Strikeout — `OCR_MARKUP_ENGINE`
- General Editor OCR — `EDITOR_OCR_ENGINE`

Each selector keeps its own application-level execution boundary.

The SDK itself does not contain PDFNest application routing, authentication,
quota, billing, or storage logic.

---

## Project status

`platen-document` is currently in the `0.1.x` release series.

These releases prioritize compatibility and parity with the validated OCR V2
engine from which the SDK was extracted.

The default detector, rendering behavior, routing policy, and validation
contracts are intentionally kept conservative.

New capabilities that can materially change extraction behavior are introduced
as explicit opt-in features where appropriate.

---

## Development

Clone the repository:

```bash
git clone https://github.com/gimesha-adikari/platen-document.git
cd platen-document
```

Create a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Install the project with development dependencies:

```bash
pip install -e ".[dev]"
```

Run the test suite:

```bash
pytest
```

Build distributions:

```bash
python -m build
```

The generated wheel and source distribution will be placed in:

```text
dist/
```

---

## Requirements

See the [raster security contract](docs/raster-security.md) for mandatory raster
limits, typed rejection behavior and remaining native isolation requirements.

- Python 3.12+
- tesserocr (installed automatically; system Tesseract OCR is optional, see above)
- PyMuPDF
- Pillow
- pdfplumber
- pypdfium2

---

## License

platen-document is licensed under the **GNU Affero General Public License,
version 3 or later** (`AGPL-3.0-or-later`). See [LICENSE](LICENSE).

A commercial licence is available from the author for organisations that
cannot comply with the AGPL. See [COMMERCIAL.md](COMMERCIAL.md); the author
contact is the one listed in `pyproject.toml`.

Releases up to and including 0.1.11 were published under the **Apache License
2.0** and remain available under that licence
([LICENSE-APACHE-2.0](LICENSE-APACHE-2.0)). See [NOTICE](NOTICE).
