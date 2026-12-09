# OCR engines

`platen-document` runs OCR through interchangeable engine adapters. This page
describes which engine is used, how to add languages, what data ships in the
wheel, and which platforms are covered.

Library choice (per the [PyMuPDF boundary policy](pymupdf_boundary_policy.md)):
the bundled engine uses **`tesserocr`** (MIT, a binding whose wheels bundle
Tesseract and Leptonica) and the **Pillow** image of the prepared raster. It does
not import PyMuPDF. The measurements behind the choice are in
[ocr-spike-2026-12.md](ocr-spike-2026-12.md) (synthetic corpus).

## Engines and selection order

| Engine id | What it is | Needs |
|---|---|---|
| `ppocrv6_medium_v2` | Optional PaddleOCR PP-OCRv6 (unchanged) | Paddle packages and local models |
| `tesserocr_v2` | Bundled libtesseract through `tesserocr` | Nothing for English: the data ships in the wheel |
| `tesseract_v2` | The system `tesseract` executable (unchanged) | A system Tesseract installation |

Per page that needs OCR, the router takes the first **available** engine. With
the default `ocr_engine="auto"` (see [Choosing the engine](#choosing-the-engine)):

* `AUTO`, `QUALITY`, `GEOMETRY`: `ppocrv6_medium_v2` (only when installed), then
  `tesserocr_v2`, then `tesseract_v2`.
* `FAST`, `LANGUAGE_FALLBACK`, `FORCE_OCR`: `tesserocr_v2`, then `tesseract_v2`.

`tesserocr_v2` is skipped (not an error) when `tesserocr` cannot be imported
(no wheel for the platform, broken native library) or when a requested language
has no data. If no engine is available the error lists each engine's reason.

Known limits of the selection:

* `language="auto"` (AUTO language detection) still probes with the **system**
  Tesseract, so it needs a system installation. A page AUTO cannot identify is
  recognized with the system Tesseract and the other pages' languages (see the
  README, "Pages AUTO language detection cannot identify").
* `tesserocr_v2` takes part in the opt-in page parallelism
  (`max_parallel_pages`, still capped by `GLOBAL_TESSERACT_CAPACITY`).
* The structured-document fallback adapter and AUTO language catalogue still use
  the system Tesseract.

`platen-document doctor` reports the result: `ocr_engine.active`,
`ocr_engine.reason`, and a `tesserocr` section with the package version, the
bundled Tesseract version, the tessdata directory in use, whether it is the
packaged data (`tessdata_source`: `packaged`, `override` or `mixed`), the
installed languages and whether orientation data is present.

## Choosing the engine

`EngineConfiguration.ocr_engine` decides which Tesseract engine serves the
routes above. It does not change whether PP-OCR is tried first.

| `ocr_engine` | Tesseract routes use | When the engine is missing |
|---|---|---|
| `"auto"` (default) | `tesserocr_v2`, then `tesseract_v2` (the 0.2.0 order above) | the next engine is tried; the error lists every engine's reason |
| `"system"` | `tesseract_v2` only. `tesserocr` is never constructed or imported | `EngineUnavailable` with a hint to install `tesseract` or set `TESSERACT_BINARY` |
| `"bundled"` | `tesserocr_v2` only. The system binary is never run | `EngineUnavailable` with a hint to choose `"system"` or `"auto"` |

```python
import platen_document as pd
from platen_document import DocumentProcessor, EngineConfiguration

config = EngineConfiguration(ocr_engine="system")
with pd.open("scan.pdf", config=config) as document:
    print(document.text)

DocumentProcessor(config).extract_text("scan.pdf")
```

Or set the environment variable:

```bash
PLATEN_DOCUMENT_OCR_ENGINE=system platen-document doctor
```

**Precedence.** An `EngineConfiguration` that you construct and pass is used as
given, and its `ocr_engine` (default `"auto"`) wins. `PLATEN_DOCUMENT_OCR_ENGINE`
is read only by `EngineConfiguration.from_env()`, which runs when no
configuration is passed (`DocumentProcessor()`, `pd.open(path)`) and in the CLI.
The other `PLATEN_DOCUMENT_*` settings work the same way. To combine the
variable with your own settings, start from `EngineConfiguration.from_env()` and
`dataclasses.replace` it. Values are case-insensitive. Anything other than
`auto`, `bundled` or `system` raises `ConfigurationError` (a `ValueError`), whether
it comes from the argument or from the variable. An empty variable means `auto`.

When to use which:

* **`system`**: you need your installed Tesseract languages or version, or
  `tesseract_v2` provenance (for example to match results from 0.1.11), or a
  process-isolated, hardened OCR subprocess. The selection and the special cases
  are those of 0.1.11.
* **`bundled`**: you want to be sure the system binary is never run. `language="auto"`
  is refused in this mode because AUTO language detection probes with the system
  binary. Pass explicit languages instead.
* **`auto`**: everything else.

`doctor` / `capabilities()` report `ocr_engine.mode`, `ocr_engine.active` (the
engine Tesseract routes will use, or `null`), and `ocr_engine.preference_order`
for the selected mode. In `system` mode the `tesserocr` section is reported as
not probed, so `doctor` itself does not import `tesserocr`.

## Page segmentation and rotation

The default page segmentation mode is **`AUTO_OSD`**: automatic layout analysis
with orientation and script detection. Scanned pages that were scanned sideways
or upside down are read upright, and multi-column and table pages keep their
reading order. (PSM 6, "single block", breaks column and table pages; it is used
only for pages where the optional table-aware path found a ruled grid.)

Word boxes are always returned in the **original image's pixel coordinates**,
even when the page was read rotated. The detected orientation is reported in the
page output metadata:

* `detected_rotation_ccw_degrees`: 0, 90, 180 or 270, how far the page content
  is rotated counter-clockwise (rotate the image clockwise by that much to make
  it upright); `None` when different blocks disagree (for example a vertical
  label on an upright page), with all values in
  `detected_rotation_ccw_degrees_seen`.
* `orientation_detection`: `false` when orientation data is missing or the PSM
  does not detect orientation.

Override the mode with `TesserocrAdapter(..., psm=...)` or the environment
variable `PLATEN_DOCUMENT_TESSEROCR_PSM` (a name such as `AUTO` or `SINGLE_BLOCK`,
or a number 1 to 13). The explicit argument wins over the environment.

Orientation detection adds roughly 0.25 s per page and needs
`osd.traineddata`. Without it the engine silently uses `AUTO` instead.

## Languages

English (`eng`) and orientation (`osd`) data are packaged. To add a language,
download its `<lang>.traineddata` (for example from
<https://github.com/tesseract-ocr/tessdata_fast>) into a directory of your own and
point one of these at it:

1. `EngineConfiguration(tessdata_dir=...)` / `--tessdata-dir`
2. `PLATEN_DOCUMENT_TESSDATA_DIR`
3. `TESSDATA_PREFIX` (the directory itself, or its parent that holds `tessdata/`)

Directories are searched in that order, then the packaged data. A file found in
your directory wins over the packaged one; `eng` and `osd` are still taken from
the wheel if your directory lacks them. Then request the language as usual
(`language="eng+sin"`).

When requested data cannot be found, `TesserocrAdapter` raises
`TessdataMissingError` (a subclass of `EngineUnavailableError`) naming the
missing language, the directories searched and how to supply it; through
`DocumentProcessor` the page or document error carries the same text.

`TESSDATA_PREFIX` is also used by the system-Tesseract adapter. If it points at
a system tessdata directory, the bundled engine reads `eng` from there instead
of from the wheel (on the Ubuntu 26.04 machine used for this work the system
`eng.traineddata` has the same MD5 as the packaged tessdata_fast file; other
distributions were not checked).

## Threads and resources

One `TessBaseAPI` is created per calling thread and reused across pages; the
adapter keeps no other mutable per-page state and starts no threads of its own.
`shutdown()` releases every API. The adapter sets `OMP_THREAD_LIMIT=1` before
its first import of `tesserocr` unless you have set it yourself (it only takes
effect if the OpenMP runtime has not initialised yet). Page timeouts are
advisory: libtesseract cannot be interrupted mid-page.

Never call `PyTessBaseAPI.DetectOrientationScript` after `Recognize`: with the
bundled Tesseract 5.5.4 it aborts the whole Python process. The adapter reads
orientation from the layout iterator instead.

## Licence of the bundled data

`eng.traineddata` and `osd.traineddata` are unmodified files from
<https://github.com/tesseract-ocr/tessdata_fast> at revision
`87416418657359cb625c412a48b6e1d6d41c29bd`, licensed **Apache-2.0**. Source, SHA-256
values and the licence text are in `NOTICE` and
`src/platen_document/_data/tessdata/README` (installed as
`platen_document/_data/tessdata/`). The data stays Apache-2.0; it is not covered
by the AGPL that applies to the SDK code.

## Platform support

`tesserocr` is a hard dependency with the marker
`sys_platform != 'win32' or platform_machine != 'ARM64'`, so pip does not try to
build it from source on Windows ARM64, where no wheel exists. The marker does not
look at the OS version (`platform_release` is a kernel string on Linux that
`packaging` cannot compare as a version), so macOS before 15 is not excluded:
there pip tries to build `tesserocr` from source, which needs Tesseract
development files. Wheel tags are those of `tesserocr` 2.13.0 on PyPI.

| Platform | `tesserocr` wheel | Behaviour |
|---|---|---|
| Linux x86_64, glibc (manylinux 2.27/2.28) | yes | bundled engine |
| Linux aarch64, glibc | yes | bundled engine |
| Linux x86_64, musl (Alpine) | yes (musllinux 1.2) | bundled engine |
| Linux aarch64, musl | **no** | `pip install` tries a source build and fails unless libtesseract headers are present; install system Tesseract and its development headers, or use another image |
| macOS 15+, arm64 and x86_64 | yes (`macosx_15_0`) | bundled engine |
| macOS before 15 | **no** (wheels are tagged `macosx_15_0`) | `pip install` tries a source build of `tesserocr`, which needs Tesseract development files (e.g. Homebrew `tesseract`); the bundled engine needs macOS 15+ |
| Windows x64 | yes | bundled engine |
| Windows ARM64 | **no** (marker skips it) | uses system Tesseract (adapter) |

Python versions: the 2.13.0 wheels on PyPI cover CPython 3.12 to 3.15 (including
free-threaded builds). The bundled engine has been run in this repository on
Linux x86_64 with CPython 3.12 only; every other row above is taken from the
wheel metadata and the marker logic and is **unverified** on real machines.
