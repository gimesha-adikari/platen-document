"""Stage 3 of the 0.2 facade: the ``platen-document convert`` subcommand."""

from __future__ import annotations

import json

import pytest

from facade_fixtures import encrypt_pdf, make_scanned_pdf, make_text_pdf
from platen_document.cli import build_parser, main


@pytest.fixture()
def text_pdf(tmp_path):
    return make_text_pdf(tmp_path / "in.pdf")


@pytest.mark.parametrize("suffix", [".md", ".txt", ".json", ".pdf"])
def test_convert_by_extension(text_pdf, tmp_path, capsys, suffix):
    target = tmp_path / f"out{suffix}"
    assert main(["convert", str(text_pdf), str(target)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["kind"] == "conversion" and report["format"] == suffix[1:] and report["pages"] == [1, 2, 3]
    assert target.is_file() and target.stat().st_size > 0


def test_convert_options(text_pdf, tmp_path, capsys):
    target = tmp_path / "out.data"
    assert main(["convert", str(text_pdf), str(target), "--format", "txt", "--pages", "2-3",
                 "--languages", "en", "--timeout", "60"]) == 0
    body = target.read_text(encoding="utf-8")
    assert "Invoice" not in body and body.startswith("Second page heading")
    assert json.loads(capsys.readouterr().out)["pages"] == [2, 3]


def test_convert_scan_to_markdown(tmp_path, capsys):
    scan = make_scanned_pdf(tmp_path / "scan.pdf")
    assert main(["convert", str(scan), str(tmp_path / "scan.md")]) == 0
    assert json.loads(capsys.readouterr().out)["ocr_pages"] == [1]
    assert "committee" in (tmp_path / "scan.md").read_text(encoding="utf-8")


def test_convert_password(text_pdf, tmp_path, capsys):
    locked = encrypt_pdf(text_pdf, tmp_path / "locked.pdf", "pw")
    assert main(["convert", str(locked), str(tmp_path / "a.txt")]) == 1
    error = capsys.readouterr().err
    assert "password_required" in error and "hint:" in error
    secret = tmp_path / "secret.txt"
    secret.write_text("pw\n", encoding="utf-8")
    assert main(["convert", str(locked), str(tmp_path / "a.txt"), "--password-file", str(secret)]) == 0
    assert main(["convert", str(locked), str(tmp_path / "b.txt"), "--password", "wrong"]) == 1
    assert "wrong_password" in capsys.readouterr().err


def test_convert_errors_are_coded(text_pdf, tmp_path, capsys):
    assert main(["convert", str(text_pdf), str(tmp_path / "out.xyz")]) == 1
    assert "unsupported_format" in capsys.readouterr().err
    assert main(["convert", str(text_pdf), str(tmp_path / "out.md"), "--pages", "9"]) == 1
    assert "page_out_of_range" in capsys.readouterr().err
    assert main(["convert", str(tmp_path / "missing.pdf"), str(tmp_path / "out.md")]) == 1
    assert "document_not_found" in capsys.readouterr().err


def test_existing_subcommands_are_still_registered():
    parser = build_parser()
    choices = parser._subparsers._group_actions[0].choices  # noqa: SLF001
    for name in ("doctor", "capabilities", "text", "ocr", "document", "structured", "markdown",
                 "searchable-pdf", "markup", "regions", "convert"):
        assert name in choices
