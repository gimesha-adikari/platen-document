"""System-Tesseract TSV parsing keeps double quotes literal (no real Tesseract needed)."""

import csv
import io

from platen_document.engine.adapters.tesseract import _tsv_words

HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"


def _row(word_num, text, line=1, conf=90):
    return f"5\t1\t1\t1\t{line}\t{word_num}\t{10 * word_num}\t10\t20\t12\t{conf}\t{text}"


def _tsv(*rows):
    return "\n".join([HEADER, "1\t1\t0\t0\t0\t0\t0\t0\t100\t100\t-1\t", *rows]) + "\n"


TEXTS = ['"quoted', 'say"hi', "it's", 'plain', '"', 'end"', '""x']


def _sample():
    rows = [_row(i, text, line=1 + i // 3) for i, text in enumerate(TEXTS, 1)]
    return _tsv(*rows)


def test_quotes_and_apostrophes_are_literal_and_rows_stay_intact():
    grouped = _tsv_words(_sample())
    words = [word["text"] for line in grouped.values() for word in line]
    assert words == TEXTS
    assert sum(len(line) for line in grouped.values()) == len(TEXTS)


def test_default_csv_quoting_would_have_merged_rows():
    # Demonstrates the old behaviour on the same input: the leading quote
    # swallows the following rows into one field.
    old = list(csv.DictReader(io.StringIO(_sample()), delimiter="\t"))
    old_words = [r["text"] for r in old if r.get("text", "").strip() and r["level"] == "5"]
    assert old_words != TEXTS and len(old_words) < len(TEXTS)
