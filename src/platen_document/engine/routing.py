"""Profile-driven native/OCR routing with finite, observable fallbacks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .adapters.base import EngineAdapter
from .contracts import PageContentClassification
from .errors import ConfigurationError, EngineUnavailableError, NativeTextUndecidedError
from .native import NativeDecision, NativeValidationResult
from .validation import OCRProfile

BUNDLED_OCR_ENGINE = "tesserocr_v2"
SYSTEM_OCR_ENGINE = "tesseract_v2"

#: ``EngineConfiguration.ocr_engine`` values. ``auto`` is the 0.2.0 behaviour
#: (bundled tesserocr first, system Tesseract second, wherever a route names
#: ``tesseract_v2``); ``bundled`` registers only tesserocr for Tesseract routes;
#: ``system`` never constructs or routes to tesserocr (the 0.1.11 path).
OCR_ENGINE_AUTO = "auto"
OCR_ENGINE_BUNDLED = "bundled"
OCR_ENGINE_SYSTEM = "system"
OCR_ENGINE_MODES = (OCR_ENGINE_AUTO, OCR_ENGINE_BUNDLED, OCR_ENGINE_SYSTEM)
OCR_ENGINE_ENV_VAR = "PLATEN_DOCUMENT_OCR_ENGINE"

_MODE_HINTS = {
    OCR_ENGINE_BUNDLED: (
        "ocr_engine='bundled' uses only the bundled tesserocr engine for Tesseract routes. Install a "
        "platform with a tesserocr wheel, or choose ocr_engine='system' (needs the tesseract binary on "
        f"PATH or TESSERACT_BINARY) or 'auto' (EngineConfiguration(ocr_engine=...) or {OCR_ENGINE_ENV_VAR})."
    ),
    OCR_ENGINE_SYSTEM: (
        "ocr_engine='system' uses only the system Tesseract binary. Install tesseract (for example "
        "'apt install tesseract-ocr' or 'brew install tesseract') or set TESSERACT_BINARY, or choose "
        f"ocr_engine='auto' to allow the bundled engine (EngineConfiguration(ocr_engine=...) or {OCR_ENGINE_ENV_VAR})."
    ),
}


def normalize_ocr_engine(value: object, *, source: str = "ocr_engine") -> str:
    """Return the canonical OCR engine mode or raise ``ConfigurationError``."""
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in OCR_ENGINE_MODES:
            return normalized
    raise ConfigurationError(
        f"{source} must be one of {', '.join(repr(mode) for mode in OCR_ENGINE_MODES)}; got {value!r}"
    )


def ocr_engine_hint(mode: str) -> str:
    """Advice appended to engine-unavailable errors in an explicit (non-auto) mode."""
    return _MODE_HINTS.get(mode, "")


@dataclass(frozen=True)
class RoutePlan:
    action: str
    engine_id: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class RoutePolicy:
    preferred_engine: str = "ppocrv6_medium_v2"
    fallback_engine: str = "tesseract_v2"
    allow_native: bool = True


class OCRRouter:
    def __init__(
        self,
        adapters: Mapping[str, EngineAdapter],
        policy: RoutePolicy | None = None,
        *,
        ocr_engine: str = OCR_ENGINE_AUTO,
    ) -> None:
        self.adapters = adapters
        self.policy = policy or RoutePolicy()
        self.ocr_engine = normalize_ocr_engine(ocr_engine)

    def _available(self, engine_id: str) -> bool:
        adapter = self.adapters.get(engine_id)
        availability = getattr(adapter, "availability", None)
        return adapter is not None and (availability is None or bool(availability().available))

    def plan(self, decision: NativeValidationResult, profile: OCRProfile) -> RoutePlan:
        if self.policy.allow_native and decision.decision == NativeDecision.TRUST_NATIVE:
            return RoutePlan("NATIVE", reason="validated native text layer")
        if self.policy.allow_native and decision.classification is PageContentClassification.BLANK:
            return RoutePlan("NATIVE", reason="blank page has no OCR content")
        if decision.decision == NativeDecision.UNDECIDED:
            raise NativeTextUndecidedError("native validator could not safely select native text or visual OCR")
        for engine_id in self._candidates():
            if self._available(engine_id):
                return RoutePlan("OCR", engine_id=engine_id, reason=f"{decision.decision}:{decision.classification.value}")
        hint = ocr_engine_hint(self.ocr_engine)
        raise EngineUnavailableError(
            "no configured OCR adapter is available for the requested profile"
            + self._unavailable_detail()
            + (f". {hint}" if hint else "")
        )

    def _candidates(self) -> list[str]:
        """Policy order, with the bundled tesserocr engine tried before system Tesseract.

        Every policy that names ``tesseract_v2`` therefore prefers the zero-install
        engine when it is registered, and falls back to the system binary otherwise.
        Which of the two is registered is decided by ``ocr_engine`` (see
        ``OCRV2Worker``/``DocumentProcessor``), not here.
        """
        ordered: list[str] = []
        for engine_id in (self.policy.preferred_engine, self.policy.fallback_engine):
            expanded = [BUNDLED_OCR_ENGINE, engine_id] if engine_id == SYSTEM_OCR_ENGINE and BUNDLED_OCR_ENGINE in self.adapters else [engine_id]
            ordered.extend(item for item in expanded if item not in ordered)
        return ordered

    def _unavailable_detail(self) -> str:
        reasons = []
        for engine_id in self._candidates():
            availability = getattr(self.adapters.get(engine_id), "availability", None)
            if availability is not None:
                detail = availability()
                if not detail.available and detail.reason:
                    reasons.append(f"{engine_id}: {detail.reason}")
        return " (" + "; ".join(reasons) + ")" if reasons else ""
