"""Profile-driven native/OCR routing with finite, observable fallbacks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .adapters.base import EngineAdapter
from .contracts import PageContentClassification
from .errors import EngineUnavailableError, NativeTextUndecidedError
from .native import NativeDecision, NativeValidationResult
from .validation import OCRProfile

BUNDLED_OCR_ENGINE = "tesserocr_v2"
SYSTEM_OCR_ENGINE = "tesseract_v2"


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
    def __init__(self, adapters: Mapping[str, EngineAdapter], policy: RoutePolicy | None = None) -> None:
        self.adapters = adapters
        self.policy = policy or RoutePolicy()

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
        raise EngineUnavailableError(
            "no configured OCR adapter is available for the requested profile"
            + self._unavailable_detail()
        )

    def _candidates(self) -> list[str]:
        """Policy order, with the bundled tesserocr engine tried before system Tesseract.

        Every policy that names ``tesseract_v2`` therefore prefers the zero-install
        engine when it is registered, and falls back to the system binary otherwise.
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
