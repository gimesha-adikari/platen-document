import shutil
import subprocess

from platen_document.engine.renderers import searchable_pdf as sp


def test_font_lookup_is_resolved_once_per_cache(monkeypatch, tmp_path):
    font = tmp_path / "f.ttf"
    font.write_bytes(b"x")
    calls = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/fc-match")

    def fake(cmd, **kwargs):
        calls.append(cmd)
        return str(font)

    monkeypatch.setattr(subprocess, "check_output", fake)
    cache: dict = {}
    first = sp._font_file_for_text("කක", cache)
    second = sp._font_file_for_text("ක", cache)
    assert first == second == str(font)
    assert len(calls) == 1
    # Without a cache every lookup still spawns (previous behavior).
    sp._font_file_for_text("ක")
    sp._font_file_for_text("ක")
    assert len(calls) == 3
