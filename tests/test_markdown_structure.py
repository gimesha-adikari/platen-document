"""0.2.2 Markdown structure: list splitting, ranked heading levels, pipe escaping,
and scanned-page structure from OCR geometry.

No PyMuPDF: unit tests use synthetic elements/OCR pages; integration tests use
the generated fixtures in ``structure_fixtures``.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from platen_document import DocumentProcessor, EngineConfiguration
from platen_document.engine.contracts import (
    Confidence,
    OCRLine,
    OCRToken,
    PageContentClassification,
    PageGeometry,
    PageProcessingSource,
    PageResult,
    PageStatus,
    Rect,
)
from platen_document.engine.markdown_support import list_marker, split_inline_list_items
from platen_document.engine.structured import (
    StructuredElement,
    StructuredElementType,
    _native_elements,
    _ocr_structured_elements,
    _rank_native_heading_levels,
    render_structured_markdown,
)

from structure_fixtures import (
    MIXED_IMAGE_LINES,
    MIXED_NATIVE_LINES,
    STRUCTURED_TRUTH,
    make_mixed_pdf,
    make_scanned_structured_pdf,
    make_structured_pdf,
)


def _result(*elements: StructuredElement) -> object:
    page = SimpleNamespace(
        page_index=0,
        geometry={"width": 600.0, "height": 800.0},
        elements=elements,
        reading_order=tuple(element.element_id for element in elements),
    )
    return SimpleNamespace(pages=(page,), elements=elements)


def _element(element_id: str, element_type: StructuredElementType, **kwargs: object) -> StructuredElement:
    return StructuredElement(element_id=element_id, type=element_type, page_index=0, **kwargs)


def _headings(markdown: str) -> list[tuple[int, str]]:
    return [(len(match.group(1)), match.group(2)) for line in markdown.splitlines() if (match := re.match(r"^(#{1,6}) (.+)$", line))]


def _items(markdown: str) -> list[str]:
    return [line for line in markdown.splitlines() if re.match(r"^\s*(?:-|\d+\.) ", line)]


# -- list markers -----------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("• A • B • C", ["A", "B", "C"]),
        ("▪ first ▪ second", ["first", "second"]),
        ("1. Approve the budget 2. Sign the lease 3. Start", ["Approve the budget", "Sign the lease", "Start"]),
        ("1) one 2) two", ["one", "two"]),
        ("a) alpha b) beta c) gamma", ["alpha", "beta", "gamma"]),
    ],
)
def test_merged_list_items_split(text: str, expected: list[str]) -> None:
    assert split_inline_list_items(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "The result is 1.5 percent. 2. Next",  # does not start with a marker
        "Use the a | b form when listing options.",
        "- First item",  # one item (marker stripped later by the renderer)
        "Prices rose - then fell - again",
        "1. Read Section 2. Results first",  # reference, not a second item
        "Intro • A • B",  # a glyph run must start the text
        "1. only one item",
    ],
)
def test_prose_and_single_items_are_not_split(text: str) -> None:
    assert split_inline_list_items(text) == [text]


@pytest.mark.parametrize(
    ("text", "ordered"),
    [("• x", False), ("▪ x", False), ("- x", False), ("* x", False), ("1. x", True), ("1) x", True), ("a) x", True)],
)
def test_list_markers(text: str, ordered: bool) -> None:
    marker = list_marker(text)
    assert marker is not None and marker[0] is ordered and marker[2] == "x"


def test_dash_and_star_need_a_space_and_ocr_misreads_are_ocr_only() -> None:
    assert list_marker("-5 degrees") is None
    assert list_marker("*emphasis*") is None
    assert list_marker("¢ Replace the vans") is None
    assert list_marker("¢ Replace the vans", ocr=True) == (False, "¢", "Replace the vans")


# -- rendering --------------------------------------------------------------------------------

def test_render_splits_merged_list_items_from_any_source() -> None:
    bullets = _element("l0", StructuredElementType.LIST, ordered=False, data={"items": [{"text": "• A • B • C"}]})
    numbers = _element("l1", StructuredElementType.LIST, ordered=True, data={"items": [{"text": "1. A 2. B 3. C"}]})
    markdown = render_structured_markdown(_result(bullets, numbers))
    assert markdown == "- A\n- B\n- C\n\n1. A\n2. B\n3. C\n"


def test_render_turns_a_glyph_bullet_paragraph_into_a_list() -> None:
    paragraph = _element("p0", StructuredElementType.PARAGRAPH, text="• Hire staff • Buy vans")
    assert render_structured_markdown(_result(paragraph)) == "- Hire staff\n- Buy vans\n"


def test_pipes_in_prose_are_escaped_but_tables_still_render() -> None:
    elements = (
        _element("h0", StructuredElementType.HEADING, text="Options | flags", level=2),
        _element("p0", StructuredElementType.PARAGRAPH, text="| starts with a pipe"),
        _element("p1", StructuredElementType.PARAGRAPH, text="already escaped \\| pipe"),
        _element("i0", StructuredElementType.LIST, ordered=False, data={"items": [{"text": "a | b"}]}),
        _element(
            "t0",
            StructuredElementType.TABLE,
            data={"headers": [{"text": "A"}, {"text": "B"}], "rows": [[{"text": "1"}, {"text": "x | y"}]]},
        ),
    )
    markdown = render_structured_markdown(_result(*elements))
    assert markdown == (
        "## Options \\| flags\n\n"
        "\\| starts with a pipe\n\n"
        "already escaped \\| pipe\n\n"
        "- a \\| b\n\n"
        "| A | B |\n| --- | --- |\n| 1 | x \\| y |\n"
    )


# -- native blocks ----------------------------------------------------------------------------

class _FakePage:
    def __init__(self, lines: list[tuple[float, float, str, float, bool]]) -> None:
        self._lines = lines

    def get_text(self, mode: str) -> dict[str, object]:
        assert mode == "dict"
        raw_lines = []
        for x, y, text, size, bold in self._lines:
            box = (x, y, x + len(text) * size * 0.5, y + size)
            raw_lines.append({
                "bbox": box,
                "spans": [{"text": text, "size": size, "font": "Helvetica-Bold" if bold else "Helvetica", "flags": 16 if bold else 0, "bbox": box}],
            })
        x0 = min(line["bbox"][0] for line in raw_lines)
        y0 = min(line["bbox"][1] for line in raw_lines)
        x1 = max(line["bbox"][2] for line in raw_lines)
        y1 = max(line["bbox"][3] for line in raw_lines)
        return {"blocks": [{"type": 0, "bbox": (x0, y0, x1, y1), "lines": raw_lines}]}


def test_native_block_splits_into_paragraph_and_list_items() -> None:
    page = _FakePage([
        (72, 100, "Three priorities were agreed:", 10, False),
        (84, 114, "• Hire two engineers", 10, False),
        (84, 128, "• Replace the vans and the", 10, False),
        (94, 142, "older delivery bikes", 10, False),  # indented continuation
        (84, 156, "• Open a warehouse", 10, False),
        (72, 170, "The board approved them.", 10, False),  # back at the margin
    ])
    elements = _native_elements(page, 0, 10.0)
    assert [element.type for element in elements] == [
        StructuredElementType.PARAGRAPH, StructuredElementType.LIST, StructuredElementType.PARAGRAPH,
    ]
    assert [element.element_id for element in elements] == ["native-0-0", "native-0-0-1", "native-0-0-2"]
    assert [item["text"] for item in elements[1].data["items"]] == [
        "Hire two engineers", "Replace the vans and the older delivery bikes", "Open a warehouse",
    ]
    markdown = render_structured_markdown(_result(*elements))
    assert markdown == (
        "Three priorities were agreed:\n\n"
        "- Hire two engineers\n- Replace the vans and the older delivery bikes\n- Open a warehouse\n\n"
        "The board approved them.\n"
    )


def _native_heading(element_id: str, text: str, size: float, bold: bool, level: int) -> StructuredElement:
    return _element(
        element_id, StructuredElementType.HEADING, text=text, level=level,
        data={"spans": [{"text": text, "font_size": size, "bold": bold}]},
    )


def test_heading_levels_follow_the_document_style_ranks() -> None:
    page_one = [_native_heading("a", "Title", 24, True, 1), _native_heading("b", "Section", 17, True, 1)]
    page_two = [_native_heading("c", "Subsection", 13.5, True, 2), _native_heading("d", "Section two", 17.2, True, 1)]
    ranked = _rank_native_heading_levels([page_one, page_two])
    assert [element.level for element in ranked[0] + ranked[1]] == [1, 2, 3, 2]


def test_single_heading_style_keeps_its_levels() -> None:
    page = [_native_heading("a", "One", 14, True, 2), _native_heading("b", "Two", 14, True, 2)]
    assert [element.level for element in _rank_native_heading_levels([page])[0]] == [2, 2]


def test_heading_ranks_start_at_the_classifiers_top_level() -> None:
    page = [_native_heading("a", "Big", 14, True, 2), _native_heading("b", "Small", 12, True, 3)]
    assert [element.level for element in _rank_native_heading_levels([page])[0]] == [2, 3]


# -- OCR pages --------------------------------------------------------------------------------

def _ink_height(word: str, size: float) -> float:
    """Box height a real OCR engine reports for ``word`` set at ``size`` (Helvetica-like)."""
    ascender = any(character.isupper() or character.isdigit() or character in "bdfhijklt" for character in word)
    descender = any(character in "gjpqy" for character in word)
    return size * (0.93 if ascender and descender else 0.72 if ascender else 0.73 if descender else 0.52)


def _ocr_page(lines: list[tuple[str, float, float]]) -> PageResult:
    """Synthetic OCR lines whose word boxes have realistic ink heights."""
    tokens: list[OCRToken] = []
    ocr_lines: list[OCRLine] = []
    for index, (text, y, size) in enumerate(lines):
        x = 60.0
        ids = []
        for token_index, word in enumerate(text.split()):
            width = len(word) * size * 0.5
            token_id = f"t-{index}-{token_index}"
            tokens.append(OCRToken(token_id, word, Rect(x, y, width, _ink_height(word, size))))
            ids.append(token_id)
            x += width + size * 0.3
        ocr_lines.append(OCRLine(f"line-{index}", text, Rect(60.0, y, x - 60.0, size * 0.72), tuple(ids)))
    return PageResult(
        page_index=0, page_id="page-0", geometry=PageGeometry(612.0, 792.0),
        content_classification=PageContentClassification.IMAGE_SCAN,
        processing_source=PageProcessingSource.OCR_RECOGNITION, status=PageStatus.SUCCESS,
        text="\n".join(line[0] for line in lines), tokens=tuple(tokens), lines=tuple(ocr_lines),
    )


def test_scanned_heading_levels_come_from_ocr_box_heights() -> None:
    page = _ocr_page([
        ("Annual Health Report", 60, 24),
        ("Third little batch tells the whole kit list held", 110, 10.5),
        ("Lots that held their old label still felt light", 124, 10.5),
        ("Regional Results", 160, 17),
        ("The tall hill clubs dealt with the full kit", 190, 10.5),
        ("Northern Office", 220, 13.5),
        ("All the old tidal flats hold little bits", 245, 10.5),
        ("Planned Holiday Shifts", 280, 17.2),
        ("This last list holds the final bits that", 310, 10.5),
    ])
    elements = _ocr_structured_elements(page)
    headings = [(element.level, element.text) for element in elements if element.type is StructuredElementType.HEADING]
    assert headings == [(1, "Annual Health Report"), (2, "Regional Results"), (3, "Northern Office"), (2, "Planned Holiday Shifts")]


def test_low_confidence_large_ocr_lines_are_not_headings() -> None:
    from dataclasses import replace

    page = _ocr_page([
        ("Annual Health Report", 60, 24),
        ("Third little batch tells the whole kit list held", 110, 10.5),
        ("Lots that held their old label still felt light", 124, 10.5),
        ("All the old tidal flats hold little bits", 145, 10.5),
    ])
    shaky = tuple(
        replace(token, confidence=Confidence(raw_value=30.0, scale="0_100", source="test")) if token.id.startswith("t-0-") else token
        for token in page.tokens
    )
    elements = _ocr_structured_elements(replace(page, tokens=shaky))
    assert not any(element.type is StructuredElementType.HEADING for element in elements)
    assert any(element.type is StructuredElementType.HEADING for element in _ocr_structured_elements(page))


def test_ocr_bullet_misreads_and_merged_items_become_list_items() -> None:
    page = _ocr_page([
        ("The list follows here today", 60, 10.5),
        ("¢ Hire two field hands", 80, 10.5),
        ("¢ Replace the old bikes ¢ Build the shed", 95, 10.5),
        ("That ends the little list held", 130, 10.5),
    ])
    lists = [element for element in _ocr_structured_elements(page) if element.type is StructuredElementType.LIST]
    assert len(lists) == 1
    assert [item["text"] for item in lists[0].data["items"]] == ["Hire two field hands", "Replace the old bikes", "Build the shed"]


def test_mixed_page_ocr_headings_only_repeat_native_headings() -> None:
    page = _ocr_page([
        ("Quarterly Highlights", 60, 20),
        ("The little text that this tidy list held back", 100, 11),
        ("All that the third held still felt light", 115, 11),
        ("Kits that held the old label felt light too", 130, 11),
        ("Big Picture Label", 170, 17),  # large text inside an embedded picture
    ])
    elements = _ocr_structured_elements(page, native_heading_levels={"quarterly highlights": 1})
    headings = [(element.level, element.text) for element in elements if element.type is StructuredElementType.HEADING]
    assert headings == [(1, "Quarterly Highlights")]


def test_mixed_page_keeps_other_heading_levels_when_one_native_heading_matches() -> None:
    # One OCR line repeating a native heading must not push the page's other
    # headings below it (found on a private sample: the document lost its H1s).
    page = _ocr_page([
        ("REVIEW SUMMARY", 60, 14),
        ("The little text that this tidy list held back", 100, 11),
        ("All that the third held still felt light", 115, 11),
        ("Quarterly Highlights", 150, 11),
        ("Kits that held the old label felt light too", 170, 11),
        ("NEXT STEPS", 210, 14),
        ("The final bits that this last list holds", 230, 11),
    ])

    def headings(levels):
        elements = _ocr_structured_elements(page, native_heading_levels=levels)
        return [(element.level, element.text) for element in elements if element.type is StructuredElementType.HEADING]

    assert headings({}) == [(2, "REVIEW SUMMARY"), (2, "NEXT STEPS")]
    assert headings({"quarterly highlights": 2}) == [(2, "REVIEW SUMMARY"), (2, "Quarterly Highlights"), (2, "NEXT STEPS")]


# -- generated fixtures through the public API ------------------------------------------------

@pytest.fixture(scope="module")
def processor() -> DocumentProcessor:
    return DocumentProcessor(EngineConfiguration(enable_scanned_table_recognition=True))


def _check_structure(markdown: str) -> None:
    assert _headings(markdown) == [(level, text) for level, text in STRUCTURED_TRUTH["headings"]]
    expected_items = (
        [f"- {item}" for item in STRUCTURED_TRUTH["bullets"]]
        + [f"{index}. {item}" for index, item in enumerate(STRUCTURED_TRUTH["numbered"], start=1)]
        + [f"- {item}" for item in STRUCTURED_TRUTH["dashes"]]
    )
    assert _items(markdown) == expected_items
    for row in STRUCTURED_TRUTH["table"]:
        assert "| " + " | ".join(row) + " |" in markdown
    assert "Use the a \\| b form" in markdown
    assert not any(line.startswith("|") and "sentence" in line for line in markdown.splitlines())


def test_native_structured_fixture(processor: DocumentProcessor, tmp_path: Path) -> None:
    _check_structure(processor.to_markdown(make_structured_pdf(tmp_path / "structured.pdf")))


def test_scanned_structured_fixture_gets_the_same_structure(processor: DocumentProcessor, tmp_path: Path) -> None:
    result = processor.extract_document(make_scanned_structured_pdf(tmp_path / "scanned.pdf"))
    assert result.pages[0].processing_source == "OCR_RECOGNITION"
    _check_structure(processor.to_markdown(result))


def test_mixed_fixture_keeps_picture_text_once_without_fake_headings(processor: DocumentProcessor, tmp_path: Path) -> None:
    result = processor.extract_document(make_mixed_pdf(tmp_path / "mixed.pdf"))
    markdown = processor.to_markdown(result)
    flat = " ".join(re.findall(r"[^\W_]+", markdown.lower()))
    for line in MIXED_IMAGE_LINES:
        assert flat.count(" ".join(re.findall(r"[^\W_]+", line.lower()))) == 1
    for line in MIXED_NATIVE_LINES[1:]:
        assert flat.count(" ".join(re.findall(r"[^\W_]+", line.lower()))) == 1
    assert _headings(markdown) == [(1, MIXED_NATIVE_LINES[0])]
