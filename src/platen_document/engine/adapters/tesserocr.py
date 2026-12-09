"""Bundled-libtesseract OCR V2 adapter (``tesserocr``).

The ``tesserocr`` wheels ship libtesseract and Leptonica but no language data.
This SDK ships ``eng.traineddata`` and ``osd.traineddata`` (tessdata_fast) in
``platen_document/_data/tessdata`` so English OCR works with nothing else
installed and nothing downloaded. Extra languages are supplied by pointing
``PLATEN_DOCUMENT_TESSDATA_DIR`` or ``TESSDATA_PREFIX`` at a directory that
holds more ``*.traineddata`` files; see ``docs/ocr-engines.md``.

Only the PIL image of the prepared raster is used (no PyMuPDF import here).
``tesserocr`` itself is imported lazily, so importing this module never fails
on a platform without a wheel.

Never call ``PyTessBaseAPI.DetectOrientationScript`` from here: with the
bundled Tesseract 5.5.4 it aborts the whole process (native
``std::out_of_range``) after ``Recognize``. Orientation comes from the layout
iterator instead.
"""

from __future__ import annotations

import os
import shutil
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from ..contracts import UnnormalizedPageOutput
from ..errors import ConfigurationError, EngineUnavailableError, TessdataMissingError
from ..geometry import PreparedRaster
from ..language_policy import LanguagePolicyError, OCRLanguagePolicy
from ..table_ocr import prepare_table_ocr
from .base import EngineAdapter, EngineAvailability, provenance_from_description

ENGINE_ID = "tesserocr_v2"
OSD_LANGUAGE = "osd"
#: Highest-priority first. The first existing directory that holds a file wins.
TESSDATA_ENV_VARS = ("PLATEN_DOCUMENT_TESSDATA_DIR", "TESSDATA_PREFIX")
PSM_ENV_VAR = "PLATEN_DOCUMENT_TESSEROCR_PSM"
DATA_HINT = (
    "Put <lang>.traineddata (for example from https://github.com/tesseract-ocr/tessdata_fast) in a "
    "directory and set PLATEN_DOCUMENT_TESSDATA_DIR or TESSDATA_PREFIX to it. English (eng) and "
    "orientation data (osd) are bundled."
)

_PSM_NAMES = {
    "OSD_ONLY": 0, "AUTO_OSD": 1, "AUTO_ONLY": 2, "AUTO": 3, "SINGLE_COLUMN": 4,
    "SINGLE_BLOCK_VERT_TEXT": 5, "SINGLE_BLOCK": 6, "SINGLE_LINE": 7, "SINGLE_WORD": 8,
    "CIRCLE_WORD": 9, "SINGLE_CHAR": 10, "SPARSE_TEXT": 11, "SPARSE_TEXT_OSD": 12, "RAW_LINE": 13,
}
_PSM_AUTO_OSD = 1
_PSM_SINGLE_BLOCK = 6
_PSM_WITH_ORIENTATION = {1, 12}
#: Orientation-enabled modes degrade to these when osd.traineddata is absent
#: (Tesseract would otherwise warn on every page and run without orientation anyway).
_PSM_WITHOUT_ORIENTATION = {1: 3, 12: 11}
#: tesserocr ``Orientation`` value -> degrees the page content is rotated
#: counter-clockwise relative to upright (rotate clockwise by the same amount to
#: fix it). PAGE_UP=0, PAGE_RIGHT=1, PAGE_DOWN=2, PAGE_LEFT=3; verified by
#: rotating a synthetic page by 90/180/270 degrees counter-clockwise.
_ORIENTATION_CCW_DEGREES = {0: 0, 3: 90, 2: 180, 1: 270}

_import_lock = threading.Lock()
_init_lock = threading.Lock()
_import_state: dict[str, Any] = {}


def packaged_tessdata_dir() -> Path:
    """Directory holding the language data shipped inside the wheel."""
    return Path(__file__).resolve().parents[2] / "_data" / "tessdata"


def _load_tesserocr() -> Any:
    """Import ``tesserocr`` once; raise ``EngineUnavailableError`` with the reason."""
    with _import_lock:
        if "module" in _import_state:
            return _import_state["module"]
        if "error" in _import_state:
            raise EngineUnavailableError(_import_state["error"])
        # Tesseract recommends one OpenMP thread when several OCR jobs run
        # side by side. Respect an explicit user value. Effective only if set
        # before the OpenMP runtime initialises, i.e. before this first import.
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")
        try:
            import tesserocr  # type: ignore[import-not-found]
        except Exception as exc:  # ImportError, or a broken native library
            message = (
                f"tesserocr is not importable ({type(exc).__name__}: {exc}). "
                "No tesserocr wheel may exist for this platform; install the system Tesseract "
                "instead (the SDK then uses it automatically)."
            )
            _import_state["error"] = message
            raise EngineUnavailableError(message) from exc
        _import_state["module"] = tesserocr
        return tesserocr


def _parse_psm(value: int | str | None) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        value = os.environ.get(PSM_ENV_VAR, "").strip() or "AUTO_OSD"
    if isinstance(value, bool):
        raise ConfigurationError("psm must be a page segmentation mode name or number")
    if isinstance(value, int):
        number = value
    else:
        text = str(value).strip().upper()
        if text in _PSM_NAMES:
            number = _PSM_NAMES[text]
        else:
            try:
                number = int(text)
            except ValueError as exc:
                raise ConfigurationError(f"unknown page segmentation mode: {value!r}") from exc
    if number == _PSM_NAMES["OSD_ONLY"] or number not in _PSM_NAMES.values():
        raise ConfigurationError(f"unsupported page segmentation mode for text recognition: {value!r}")
    return number


@dataclass(frozen=True)
class TessdataResolution:
    """Where each requested traineddata file would be read from."""

    search_dirs: tuple[Path, ...]
    found: dict[str, Path]
    missing: tuple[str, ...]
    orientation_present: bool

    @property
    def single_dir(self) -> Path | None:
        """The one directory that holds every found file, or ``None`` if they are spread out."""
        dirs = {path.parent for path in self.found.values()}
        return next(iter(dirs)) if len(dirs) == 1 else None

    @property
    def source(self) -> str:
        packaged = packaged_tessdata_dir()
        kinds = {"packaged" if path.parent == packaged else "override" for path in self.found.values()}
        return "mixed" if len(kinds) > 1 else (next(iter(kinds)) if kinds else "none")


def tessdata_search_dirs(override: str | os.PathLike[str] | None = None) -> tuple[Path, ...]:
    """User override directories (existing ones only), then the packaged directory."""
    candidates: list[str | os.PathLike[str]] = []
    if override:
        candidates.append(override)
    candidates.extend(value for value in (os.environ.get(name, "").strip() for name in TESSDATA_ENV_VARS) if value)
    dirs: list[Path] = []
    for candidate in candidates:
        path = Path(candidate).expanduser()
        # TESSDATA_PREFIX is documented both as the tessdata directory itself
        # and (Tesseract 4 style) as its parent.
        for option in (path, path / "tessdata"):
            if option.is_dir() and option not in dirs:
                dirs.append(option)
    packaged = packaged_tessdata_dir()
    if packaged not in dirs:
        dirs.append(packaged)
    return tuple(dirs)


def resolve_tessdata(languages: tuple[str, ...], override: str | os.PathLike[str] | None = None) -> TessdataResolution:
    dirs = tessdata_search_dirs(override)
    found: dict[str, Path] = {}
    missing: list[str] = []
    for name in (*languages, OSD_LANGUAGE):
        match = next((directory / f"{name}.traineddata" for directory in dirs if (directory / f"{name}.traineddata").is_file()), None)
        if match is not None:
            found[name] = match
        elif name != OSD_LANGUAGE:
            missing.append(name)
    return TessdataResolution(dirs, found, tuple(missing), OSD_LANGUAGE in found)


@dataclass(frozen=True)
class TesserocrStatus:
    importable: bool
    version: str | None
    tesseract_version: str | None
    reason: str
    packaged_tessdata_dir: str
    packaged_languages: tuple[str, ...]


def tesserocr_status() -> TesserocrStatus:
    """Cheap, non-raising capability probe used by doctor and tests."""
    packaged = packaged_tessdata_dir()
    languages = tuple(sorted(path.stem for path in packaged.glob("*.traineddata"))) if packaged.is_dir() else ()
    try:
        module = _load_tesserocr()
    except EngineUnavailableError as exc:
        return TesserocrStatus(False, None, None, str(exc), str(packaged), languages)
    version = getattr(module, "__version__", None)
    try:
        tesseract_version = str(module.tesseract_version()).splitlines()[0].strip()
    except Exception:
        tesseract_version = None
    return TesserocrStatus(True, version, tesseract_version, "", str(packaged), languages)


class _ApiHandle:
    """One ``PyTessBaseAPI`` owned by one thread; weak-referenceable for shutdown."""

    __slots__ = ("api", "generation", "__weakref__")

    def __init__(self, api: Any, generation: int) -> None:
        self.api = api
        self.generation = generation

    def close(self) -> None:
        api, self.api = self.api, None
        if api is not None:
            try:
                api.End()
            except Exception:
                pass


class TesserocrAdapter(EngineAdapter):
    """OCR with the libtesseract bundled in the ``tesserocr`` wheel.

    Thread model: one ``PyTessBaseAPI`` per calling thread (created lazily,
    reused across pages). The adapter holds no other mutable per-page state, so
    any number of threads may call :meth:`recognize_page` concurrently. Pages
    are processed on the calling thread; this adapter starts no threads.
    """

    def __init__(
        self,
        languages: str,
        *,
        timeout: float = 300.0,
        tessdata_dir: str | os.PathLike[str] | None = None,
        table_aware_ocr: bool = False,
        psm: int | str | None = None,
    ) -> None:
        if not languages or not languages.strip() or languages.strip().lower() in {"auto", "automatic", "detect"}:
            raise ConfigurationError("TesserocrAdapter requires a resolved explicit language policy")
        try:
            self.policy = OCRLanguagePolicy.from_request(languages)
        except LanguagePolicyError as exc:
            raise ConfigurationError(str(exc)) from exc
        self.languages = self.policy.engine_expression
        self.timeout = timeout  # advisory: libtesseract offers no mid-page interrupt
        self.tessdata_dir = Path(tessdata_dir) if tessdata_dir else None
        self.table_aware_ocr = table_aware_ocr
        self.psm = _parse_psm(psm)
        self._psm_override = psm
        self._lock = threading.Lock()
        self._local = threading.local()
        self._handles: "weakref.WeakSet[_ApiHandle]" = weakref.WeakSet()
        self._generation = 0
        self._ready = False
        self._overlay: Path | None = None
        self._data_path: Path | None = None
        self._resolution: TessdataResolution | None = None

    def with_languages(self, languages: str) -> "TesserocrAdapter":
        """A fresh adapter with the same settings for another language expression."""
        return TesserocrAdapter(
            languages, timeout=self.timeout, tessdata_dir=self.tessdata_dir,
            table_aware_ocr=self.table_aware_ocr, psm=self._psm_override,
        )

    # -- description / availability -------------------------------------------------

    def _resolve(self) -> TessdataResolution:
        return resolve_tessdata(self.policy.languages, self.tessdata_dir)

    def describe(self) -> dict[str, Any]:
        status = tesserocr_status()
        resolution = self._resolution or self._resolve()
        return {
            "id": ENGINE_ID,
            "version": status.version or "tesserocr (unavailable)",
            "source": "tesserocr-iterator",
            "model_identity": ",".join(f"{name}.traineddata" for name in resolution.found) or None,
            "configuration": {
                "languages": list(self.policy.languages),
                "language_expression": self.languages,
                "psm": self.psm,
                "timeout_seconds": self.timeout,
                "table_aware_ocr": self.table_aware_ocr,
                "tesseract_version": status.tesseract_version,
                "tessdata_source": resolution.source,
                "orientation_data_present": resolution.orientation_present,
            },
            "capabilities": ["TEXT", "WORD_GEOMETRY", "LINE_GEOMETRY", "BLOCK_GEOMETRY", "CONFIDENCE", "LANGUAGE_METADATA", "READING_ORDER", "PAGE_INDEPENDENT"],
        }

    def availability(self) -> EngineAvailability:
        status = tesserocr_status()
        if not status.importable:
            return EngineAvailability(False, status.reason)
        resolution = self._resolve()
        if resolution.missing:
            return EngineAvailability(
                False,
                f"missing Tesseract language data: {', '.join(resolution.missing)} ({DATA_HINT})",
            )
        return EngineAvailability(True)

    # -- lifecycle --------------------------------------------------------------------

    def initialize(self) -> None:
        with self._lock:
            if self._ready:
                return
            _load_tesserocr()
            resolution = self._resolve()
            if resolution.missing:
                raise TessdataMissingError(
                    resolution.missing, tuple(str(path) for path in resolution.search_dirs), DATA_HINT,
                )
            directory = resolution.single_dir
            if directory is None:
                directory = self._build_overlay(resolution)
            self._resolution = resolution
            self._data_path = directory
            self._generation += 1
            self._ready = True

    def _build_overlay(self, resolution: TessdataResolution) -> Path:
        """One directory with every needed file (Tesseract reads all from a single path)."""
        import tempfile

        overlay = Path(tempfile.mkdtemp(prefix="platen-tessdata-"))
        for name, source in resolution.found.items():
            target = overlay / f"{name}.traineddata"
            try:
                os.symlink(source, target)
            except OSError:
                shutil.copyfile(source, target)
        self._overlay = overlay
        weakref.finalize(self, shutil.rmtree, str(overlay), True)
        return overlay

    def readiness(self) -> bool:
        return self._ready

    def shutdown(self) -> None:
        with self._lock:
            self._ready = False
            self._generation += 1
            for handle in list(self._handles):
                handle.close()
            self._handles.clear()
            self._local = threading.local()
            if self._overlay is not None:
                shutil.rmtree(self._overlay, ignore_errors=True)
                self._overlay = None
            self._data_path = None

    def _handle(self) -> _ApiHandle:
        handle: _ApiHandle | None = getattr(self._local, "handle", None)
        if handle is not None and handle.api is not None and handle.generation == self._generation:
            return handle
        tesserocr = _load_tesserocr()
        with _init_lock:  # serialise native initialisation; the pages themselves run unlocked
            data_path, generation = self._data_path, self._generation
            if data_path is None or not self._ready:
                raise EngineUnavailableError("tesserocr adapter is not initialised")
            try:
                api = tesserocr.PyTessBaseAPI(path=str(data_path), lang=self.languages, psm=self.psm)
            except RuntimeError as exc:
                raise EngineUnavailableError(f"tesserocr could not initialise languages {self.languages}: {exc}") from exc
            api.SetVariable("debug_file", os.devnull)
        handle = _ApiHandle(api, generation)
        self._handles.add(handle)
        self._local.handle = handle
        return handle

    # -- recognition ------------------------------------------------------------------

    @staticmethod
    def _prepare_image(image: Image.Image) -> Image.Image:
        return image if image.mode in {"1", "L", "RGB"} else image.convert("RGB")

    def recognize_page(self, page_id: str, raster: PreparedRaster) -> UnnormalizedPageOutput:
        if not self.readiness():
            self.initialize()
        tesserocr = _load_tesserocr()
        ocr_image = raster.image
        psm = self.psm
        ruled_tables = None
        # Same upright-only contract as the system-Tesseract adapter.
        if self.table_aware_ocr and raster.geometry.rotation == 0:
            preparation = prepare_table_ocr(raster.image)
            ocr_image = preparation.image
            ruled_tables = preparation.ruled_tables if preparation.ruled_tables.grids or preparation.ruled_tables.limits else None
            if preparation.single_block:
                psm = _PSM_SINGLE_BLOCK
        if psm in _PSM_WITH_ORIENTATION and not (self._resolution and self._resolution.orientation_present):
            psm = _PSM_WITHOUT_ORIENTATION[psm]
        api = self._handle().api
        try:
            api.SetPageSegMode(psm)
            api.SetImage(self._prepare_image(ocr_image))
            if raster.dpi:
                api.SetSourceResolution(int(raster.dpi))
            if not api.Recognize():
                raise EngineUnavailableError("tesserocr recognition failed")
            grouped, orientations, deskew = self._collect(api, tesserocr)
        finally:
            api.Clear()
        items: list[dict[str, Any]] = []
        for key, words in grouped.items():
            for word in words:
                word.update(id=f"{page_id}-token-{len(items)}", confidence_scale="0_100", block_id=key[0], line_id=":".join(key))
                items.append(word)
        lines = []
        for key, words in grouped.items():
            lines.append({
                "id": f"{page_id}-line-{'-'.join(key)}",
                "text": " ".join(item["text"] for item in words),
                "bbox": [min(item["bbox"][0] for item in words), min(item["bbox"][1] for item in words), max(item["bbox"][2] for item in words), max(item["bbox"][3] for item in words)],
                "token_ids": [item["id"] for item in words],
            })
        items.extend({"kind": "line", **line} for line in lines)
        degrees = sorted({_ORIENTATION_CCW_DEGREES.get(value, 0) for value in orientations})
        orientation_enabled = psm in _PSM_WITH_ORIENTATION
        return UnnormalizedPageOutput(
            page_id=page_id,
            text="\n".join(line["text"] for line in lines),
            items=tuple(items),
            # Word boxes are always in the ORIGINAL image's pixel frame, even
            # when orientation detection read the page rotated.
            coordinate_space="pixel_top_left",
            provenance=provenance_from_description(self.describe()),
            raw_output={"engine": "tesserocr", "psm": psm, "words": sum(len(words) for words in grouped.values())},
            metadata={
                "pixel_width": raster.image.width,
                "pixel_height": raster.image.height,
                "requested_languages": self.languages,
                "psm": psm,
                "orientation_detection": orientation_enabled,
                # Counter-clockwise rotation of the page content relative to upright (0/90/180/270);
                # rotating the image clockwise by this amount makes it upright.
                "detected_rotation_ccw_degrees": degrees[0] if len(degrees) == 1 else (None if degrees else 0),
                "detected_rotation_ccw_degrees_seen": degrees,
                "deskew_angle_radians": deskew,
                **({"ruled_tables": ruled_tables} if ruled_tables is not None else {}),
            },
        )

    def recognize_page_interruptible(
        self, page_id: str, raster: PreparedRaster, cancellation_check: Callable[[], None],
    ) -> UnnormalizedPageOutput:
        """Same output as :meth:`recognize_page`; used by the opt-in parallel page path.

        ``cancellation_check`` is honoured before and after the page. libtesseract
        cannot be interrupted mid-page, so a running page finishes first.
        """
        cancellation_check()
        output = self.recognize_page(page_id, raster)
        cancellation_check()
        return output

    @staticmethod
    def _collect(api: Any, tesserocr: Any) -> tuple[dict[tuple[str, str, str], list[dict[str, Any]]], set[int], float]:
        """Walk the layout iterator exactly like Tesseract's own TSV renderer does."""
        grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        orientations: set[int] = set()
        deskew = 0.0
        iterator = api.GetIterator()
        if iterator is None:
            return grouped, orientations, deskew
        word_level = tesserocr.RIL.WORD
        block = paragraph = line = 0
        while True:
            if not iterator.Empty(word_level):
                if iterator.IsAtBeginningOf(tesserocr.RIL.BLOCK):
                    block, paragraph, line = block + 1, 0, 0
                if iterator.IsAtBeginningOf(tesserocr.RIL.PARA):
                    paragraph, line = paragraph + 1, 0
                if iterator.IsAtBeginningOf(tesserocr.RIL.TEXTLINE):
                    line += 1
                text = (iterator.GetUTF8Text(word_level) or "").strip()
                box = iterator.BoundingBox(word_level)
                confidence = iterator.Confidence(word_level)
                if text and box is not None and confidence >= 0 and box[2] > box[0] and box[3] > box[1]:
                    orientation, _direction, _order, angle = iterator.Orientation()
                    orientations.add(int(orientation))
                    deskew = float(angle)
                    key = (str(block), str(paragraph), str(line))
                    grouped.setdefault(key, []).append({
                        "text": text,
                        "bbox": [float(box[0]), float(box[1]), float(box[2]), float(box[3])],
                        "confidence": float(confidence),
                    })
            if not iterator.Next(word_level):
                break
        return grouped, orientations, deskew
