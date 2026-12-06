"""Safe local capability reporting for the standalone SDK."""

from __future__ import annotations

import importlib.metadata
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..engine.adapters import TesseractAdapter, TesserocrAdapter
from ..engine.adapters.tesserocr import resolve_tessdata, tesserocr_status
from ..engine.language_catalog import get_installed_tesseract_languages


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _resolved_binary(config: Any) -> str | None:
    configured = getattr(config, "tesseract_binary", None)
    if configured:
        path = Path(configured)
        if path.is_file():
            return str(path)
    return shutil.which(configured or "tesseract")


def _tesseract_version(binary: str | None) -> str | None:
    if not binary:
        return None
    try:
        completed = subprocess.run(
            [binary, "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first_line = (completed.stdout or completed.stderr).splitlines()
    return first_line[0].strip() if first_line else None


def build_doctor_report(config: Any) -> dict[str, object]:
    """Return non-secret package, system, and engine capability metadata."""
    binary = _resolved_binary(config)
    adapter = TesseractAdapter(
        "eng",
        timeout=float(getattr(config, "tesseract_timeout", 300.0)),
        tessdata_dir=getattr(config, "tessdata_dir", None),
        tesseract_binary=getattr(config, "tesseract_binary", None),
    )
    availability = adapter.availability()
    data_dir = adapter._data_dir()
    bundled = TesserocrAdapter("eng", tessdata_dir=getattr(config, "tessdata_dir", None))
    bundled_availability = bundled.availability()
    bundled_status = tesserocr_status()
    bundled_data = resolve_tessdata(("eng",), getattr(config, "tessdata_dir", None))
    bundled_dir = bundled_data.single_dir
    system_ready = bool(binary and availability.available)
    if bundled_availability.available:
        active, active_reason = "tesserocr_v2", "bundled libtesseract (tesserocr) is importable and eng data is present"
    elif system_ready:
        active, active_reason = "tesseract_v2", f"tesserocr unavailable ({bundled_availability.reason}); using system Tesseract"
    else:
        active = None
        active_reason = f"tesserocr: {bundled_availability.reason}; system tesseract: {availability.reason or 'binary not found'}"
    return {
        "package": {
            "name": "platen-document",
            "version": _package_version("platen-document") or "0.1.0",
            "python": __import__("sys").version.split()[0],
        },
        "ocr_engine": {
            "active": active,
            "preference_order": ["tesserocr_v2", "tesseract_v2"],
            "reason": active_reason,
        },
        "tesserocr": {
            "available": bundled_availability.available,
            "package_version": bundled_status.version,
            "tesseract_version": bundled_status.tesseract_version,
            "tessdata_dir": str(bundled_dir) if bundled_dir else None,
            "tessdata_source": bundled_data.source,
            "packaged_tessdata_dir": bundled_status.packaged_tessdata_dir,
            "packaged_languages": list(bundled_status.packaged_languages),
            "orientation_data_present": bundled_data.orientation_present,
            "eng_ready": bundled_availability.available,
            "availability_reason": bundled_availability.reason,
        },
        "tesseract": {
            "available": system_ready,
            "binary": binary,
            "version": _tesseract_version(binary),
            "tessdata_dir": str(data_dir) if data_dir else None,
            "installed_languages": list(get_installed_tesseract_languages()),
            "eng_ready": availability.available,
            "availability_reason": availability.reason,
        },
        "python_dependencies": {
            "PyMuPDF": _package_version("PyMuPDF"),
            "Pillow": _package_version("Pillow"),
            "tesserocr": _package_version("tesserocr"),
            "pdfplumber": _package_version("pdfplumber"),
        },
        "capabilities": {
            "native_pdf_extraction": True,
            "text_ocr": active is not None,
            "searchable_pdf": active is not None,
            "structured_document": active is not None,
            "markdown": True,
        },
    }
