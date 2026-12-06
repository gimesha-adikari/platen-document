# Changelog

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
