# Quick start: five copy-paste examples

`pip install platen-document` is all you need for English text, OCR of
scanned pages, Markdown, searchable PDFs and highlighting. Other OCR languages
need their Tesseract language data (see [ocr-engines.md](ocr-engines.md)).

## 1. Get the text of any PDF

```python
import platen_document as pd

with pd.open("report.pdf") as doc:
    print(doc.page_count, "pages")
    print(doc.text)                       # text layer where usable, OCR elsewhere
    result = doc.extract()
    print("OCR used on pages:", result.ocr_pages)
```

## 2. Convert in one line

```python
import platen_document as pd

pd.convert("scan.pdf", "scan.md")             # structured Markdown
pd.convert("scan.pdf", "scan.txt", pages="1-3")
pd.convert("scan.pdf", "scan.json")           # text plus per-page detail
pd.convert("scan.pdf", "scan-searchable.pdf") # invisible OCR text layer
```

Shell equivalent:

```bash
platen-document convert scan.pdf scan.md --pages 1-3
```

## 3. Password-protected PDFs and errors

```python
import platen_document as pd

try:
    with pd.open("statement.pdf", password="s3cret") as doc:
        print(doc.pages[0].text)
except pd.WrongPassword as exc:
    print(exc.code, "-", exc.hint)
except pd.PlatenError as exc:              # every facade error
    print(exc.code, exc, exc.hint)
```

## 4. Highlight words and pull tables

```python
import platen_document as pd

with pd.open("invoice.pdf") as doc:
    marked = doc.highlight(["invoice", "total due"], "invoice-marked.pdf")
    print([(m.term, m.page) for m in marked.matches], "missing:", marked.not_found)
    for table in doc.tables:              # tables found in the PDF's text layer
        print(table.page, table.headers, table.rows[:2])
```

## 5. Long jobs: pages, languages, timeout, cancel

```python
import threading
import platen_document as pd

stop = threading.Event()                  # call stop.set() from another thread
doc = pd.open("archive.pdf", languages=["en", "de"], timeout=300, cancel=stop)
try:
    first_pages = doc.extract(pages="1-10")
except (pd.OperationTimeout, pd.OperationCancelled):
    first_pages = None                     # finished pages stay cached on doc
print(doc.pages[0].text)                   # served from the cache if already done
doc.close()
```

Timeout and cancel are checked between pages; a page already being recognised
finishes first. Results are immutable and `result.to_dict()` matches the JSON
schema at `pd.schema_path()`.
