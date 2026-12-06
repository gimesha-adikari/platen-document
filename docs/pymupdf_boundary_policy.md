# PyMuPDF boundary policy for new code

Applies to all new code in `platen-document` from the date this file is
committed. Existing PyMuPDF use is listed in `pymupdf_migration_map.md` and is
not changed by this policy.

1. **No new direct PyMuPDF imports.** Do not add `import fitz`,
   `import pymupdf` or `from pymupdf ...` anywhere except a single adapter
   package (to be created; until it exists, extend the existing modules listed
   in the migration map only when unavoidable, and say so in the change).
2. **Prefer permissive libraries.** New features use pypdfium2, pypdf, pikepdf,
   pdfminer.six, pdfplumber, reportlab, Pillow or the standard library where
   feasible.
3. **Declare the library.** Each new feature states in its change description
   and in its docs which library it relies on and why, including why a
   permissive option was not used when PyMuPDF is chosen.
4. **Isolate when PyMuPDF is unavoidable.** Put it behind the adapter with a
   small, library-neutral interface (SDK-owned types for rectangles, pages and
   words), so it can be swapped without touching callers.
5. **Tests must not depend on PyMuPDF internals.** New tests do not import
   PyMuPDF, do not monkeypatch `module.fitz` or `pymupdf.*`, and build and
   inspect PDFs with permissive libraries or the adapter's public interface.
6. **Do not widen the dependency surface.** No new PyMuPDF-only behaviour in
   the public API, output provenance or error classes.

Version cap: the dependency is pinned to `pymupdf>=1.28.0,<2`. PyMuPDF 2.x
pulls in onnxruntime, numpy and networkx (about 350 MB per environment, and
onnxruntime has no Intel-Mac wheel) and is untested with this SDK, including
the `pd.open` facade. Lift the cap only after the full suite passes on 2.x.

This policy is a development rule, not a legal statement.
