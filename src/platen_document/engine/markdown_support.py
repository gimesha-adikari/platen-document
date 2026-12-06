"""Neutral copies of the small native-Markdown helpers used by structured OCR."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

import pymupdf as fitz

BULLET_REGEX = re.compile(r"^([\u2022\u25cf\u25cb\u25a0\u2013\u2014\-*•]|(cid:\d+))\s*")
NUMBERED_LIST_REGEX = re.compile(r"^((\d+|[a-zA-Z]|[ivxIVX]+)[\.\)]|\(\d+\))\s+")
NUMBERED_HEADING_REGEX = re.compile(r"^(\d+(\.\d+)*|SECTION\s+[A-Z0-9]+|CHAPTER\s+[A-Z0-9]+)\.?\s+[A-Z]")

# -- list markers (0.2.2) ---------------------------------------------------------------
# Glyph bullets that never occur inside ordinary prose; only these split an
# inline run such as "• A • B • C". Dashes and asterisks count as markers only
# at the start of a line and only when followed by whitespace.
LIST_BULLET_GLYPHS = "\u2022\u25aa\u25cf\u25cb\u25a0\u25e6\u2023\u25ab\u25a1"
_LINE_DASH_MARKERS = "-*\u2013\u2014"
# Common Tesseract misreadings of a "•" bullet; accepted on OCR lines only.
OCR_BULLET_MISREADS = "\u00a2\u00ab\u00b0"
_GLYPH_MARKER = re.compile(rf"^\s*([{LIST_BULLET_GLYPHS}]|\(cid:\d+\))\s*(?=\S)")
_DASH_MARKER = re.compile(rf"^\s*([{_LINE_DASH_MARKERS}])\s+(?=\S)")
_OCR_MISREAD_MARKER = re.compile(rf"^\s*([{OCR_BULLET_MISREADS}])\s+(?=[^\W\d_])", re.UNICODE)
_ORDERED_MARKER = re.compile(r"^\s*(\d{1,3}[.)]|[a-z][)]|\(\d{1,3}\)|(?:i|ii|iii|iv|v|vi|vii|viii|ix|x)[.)])\s+(?=\S)")
_INLINE_GLYPH = re.compile(rf"(?:^|\s+)[{LIST_BULLET_GLYPHS}]\s*(?=\S)")
_INLINE_NUMBER = re.compile(r"(?:^|(?<=\s))(\d{1,3})([.)])\s+(?=\S)")
_INLINE_LETTER = re.compile(r"(?:^|(?<=\s))([a-z])\)\s+(?=\S)")


def list_marker(text: str, *, ocr: bool = False) -> tuple[bool, str, str] | None:
    """Return ``(ordered, marker, rest)`` when ``text`` starts with a list marker.

    Handles glyph bullets (``•``, ``▪`` ...), ``-``/``*``/en/em dash followed by
    a space, ``1.``, ``1)``, ``a)``, ``(1)`` and small roman numerals. With
    ``ocr=True`` the usual Tesseract misreadings of ``•`` (``¢``, ``«``, ``°``)
    count too when a word follows.
    """
    for pattern, ordered in ((_GLYPH_MARKER, False), (_DASH_MARKER, False), (_ORDERED_MARKER, True)):
        match = pattern.match(text)
        if match:
            return ordered, match.group(1), text[match.end():].strip()
    if ocr:
        match = _OCR_MISREAD_MARKER.match(text)
        if match:
            return False, match.group(1), text[match.end():].strip()
    return None


# A number after one of these words is a reference ("Section 2."), not a marker.
_REFERENCE_WORDS = frozenset({
    "section", "sections", "chapter", "step", "steps", "page", "pages", "no", "fig", "figure",
    "table", "item", "items", "part", "and", "or", "to", "of", "in", "see",
})


def _consecutive_run(text: str, matches: list[re.Match[str]], value) -> list[re.Match[str]]:
    """Markers starting at offset 0 whose values increase by exactly one."""
    if not matches or matches[0].start() != 0:
        return []
    run = [matches[0]]
    for match in matches[1:]:
        previous_word = text[:match.start()].split()[-1:] or [""]
        if previous_word[0].lower().strip(",;:") in _REFERENCE_WORDS:
            continue
        if value(match) == value(run[-1]) + 1:
            run.append(match)
    return run if len(run) >= 2 else []


def split_inline_list_items(text: str) -> list[str]:
    """Split one merged list text into its items; otherwise return ``[text]``.

    ``"• A • B • C"`` splits on the glyph bullets; ``"1. A 2. B 3. C"`` and
    ``"a) A b) B"`` split only on a consecutive sequence that starts the text,
    so numbers, hyphens and pipes inside ordinary prose never split. Returned
    items have their markers removed.
    """
    clean = text.strip()
    if not clean:
        return [text]
    glyphs = list(_INLINE_GLYPH.finditer(clean))
    if glyphs and glyphs[0].start() == 0:
        parts = [part.strip() for part in _INLINE_GLYPH.split(clean)]
        parts = [part for part in parts if part]
        if parts:
            return parts
    for pattern, value in (
        (_INLINE_NUMBER, lambda match: int(match.group(1))),
        (_INLINE_LETTER, lambda match: ord(match.group(1))),
    ):
        run = _consecutive_run(clean, list(pattern.finditer(clean)), value)
        if run:
            bounds = [match.start() for match in run] + [len(clean)]
            items = [clean[run[index].end():bounds[index + 1]].strip() for index in range(len(run))]
            if all(items):
                return items
    return [text]


def calculate_document_base_font_size(doc: fitz.Document) -> float:
    font_counter: Counter[float] = Counter()
    for page in doc:
        text_page = page.get_text("dict")
        for block in text_page.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = str(span.get("text", "")).strip()
                    if text:
                        font_counter[round(float(span.get("size", 10.0)), 1)] += len(text)
    return font_counter.most_common(1)[0][0] if font_counter else 10.0


def is_bold_font(font_flags: int, font_name: str) -> bool:
    return bool(font_flags & 2 or any(value in font_name.lower() for value in ("bold", "black", "heavy")))


def is_italic_font(font_flags: int, font_name: str) -> bool:
    return bool(font_flags & 1 or any(value in font_name.lower() for value in ("italic", "oblique")))


def classify_heading_level(
    span_size: float,
    base_size: float,
    is_bold: bool,
    text: str,
    is_isolated: bool,
) -> int | None:
    clean_text = text.strip()
    if not clean_text or clean_text.endswith((".", ",", ";")):
        return None
    if ":" in clean_text:
        prefix = clean_text.split(":", 1)[0].strip()
        if len(prefix) < 35 and len(clean_text) > len(prefix) + 2:
            return None
    ratio = span_size / base_size if base_size > 0 else 1.0
    is_uppercase = clean_text.isupper() and len(clean_text) >= 3
    is_numbered = bool(NUMBERED_HEADING_REGEX.match(clean_text))
    if ratio >= 1.70 or (ratio >= 1.45 and (is_bold or is_uppercase)):
        return 1
    if ratio >= 1.35 or (ratio >= 1.20 and (is_bold or is_uppercase)):
        return 2
    if ratio >= 1.20 or (ratio >= 1.12 and is_bold and is_uppercase):
        return 3
    if is_uppercase and is_bold and is_isolated and len(clean_text) < 40:
        return 2
    if is_numbered and len(clean_text) < 80:
        return 3
    return None
