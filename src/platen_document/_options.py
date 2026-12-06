"""The single option model shared by every facade operation."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, fields, replace
from typing import Any, Callable, Iterable, Protocol, Union, runtime_checkable

from .errors import InvalidOptions, PageOutOfRange

__all__ = ["Options", "OPTION_NAMES", "ISO_639_1_TO_TESSERACT"]


@runtime_checkable
class _EventLike(Protocol):
    def is_set(self) -> bool: ...


CancelSignal = Union[_EventLike, Callable[[], object]]
PageRange = tuple[int, int]

OPTION_NAMES = ("password", "pages", "languages", "timeout", "cancel")

# Two-letter ISO 639-1 codes for the Tesseract languages people ask for most.
# Anything else must already be a Tesseract id (``deu``, ``chi_sim``).
ISO_639_1_TO_TESSERACT: dict[str, str] = {
    "ar": "ara", "bg": "bul", "bn": "ben", "cs": "ces", "da": "dan", "de": "deu",
    "el": "ell", "en": "eng", "es": "spa", "et": "est", "fa": "fas", "fi": "fin",
    "fr": "fra", "he": "heb", "hi": "hin", "hr": "hrv", "hu": "hun", "id": "ind",
    "it": "ita", "ja": "jpn", "ko": "kor", "lt": "lit", "lv": "lav", "ml": "mal",
    "nl": "nld", "no": "nor", "pl": "pol", "pt": "por", "ro": "ron", "ru": "rus",
    "si": "sin", "sk": "slk", "sl": "slv", "sr": "srp", "sv": "swe", "ta": "tam",
    "te": "tel", "th": "tha", "tr": "tur", "uk": "ukr", "ur": "urd", "vi": "vie",
    "zh": "chi_sim",
}
_TESSERACT_ID = re.compile(r"^[a-z]{3}(?:_[a-z0-9]+)*$")
_RANGE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+)\s*)?$")
_PAGES_EXAMPLE = "use 1-based pages such as 3, [1, 2, -1] or '1-3,5'"


def _parse_pages(value: object) -> tuple[PageRange, ...] | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise InvalidOptions(f"pages must not be a bool; {_PAGES_EXAMPLE}")
    if isinstance(value, int):
        items: Iterable[object] = (value,)
    elif isinstance(value, str):
        ranges: list[PageRange] = []
        for fragment in value.split(","):
            match = _RANGE.match(fragment)
            if match is None:
                raise InvalidOptions(f"pages={value!r} is not valid; {_PAGES_EXAMPLE}")
            first = int(match.group(1))
            last = int(match.group(2) or first)
            if first < 1 or last < first:
                raise InvalidOptions(f"pages={value!r} needs positive, increasing ranges; {_PAGES_EXAMPLE}")
            ranges.append((first, last))
        return tuple(ranges)
    elif isinstance(value, range):
        if value.step != 1 or len(value) == 0:
            raise InvalidOptions(f"pages range must be non-empty with step 1; {_PAGES_EXAMPLE}")
        if value.start < 1:
            raise InvalidOptions(f"pages range must start at 1 or later; {_PAGES_EXAMPLE}")
        return ((value.start, value.stop - 1),)
    else:
        try:
            items = tuple(value)  # type: ignore[arg-type]
        except TypeError:
            raise InvalidOptions(f"pages has unsupported type {type(value).__name__}; {_PAGES_EXAMPLE}") from None
    ranges = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, int):
            raise InvalidOptions(f"pages must contain integers, got {item!r}; {_PAGES_EXAMPLE}")
        if item == 0:
            raise InvalidOptions(f"pages are 1-based, 0 is not a page; {_PAGES_EXAMPLE}")
        ranges.append((item, item))
    if not ranges:
        raise InvalidOptions(f"pages must not be empty; {_PAGES_EXAMPLE}")
    return tuple(ranges)


def _parse_languages(value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        raw = [part for part in re.split(r"[+,\s]+", value.strip()) if part]
    else:
        try:
            raw = [str(part).strip() for part in value]  # type: ignore[union-attr]
        except TypeError:
            raise InvalidOptions(f"languages has unsupported type {type(value).__name__}; use 'eng' or ['en', 'de']") from None
    codes: list[str] = []
    for part in raw:
        code = part.lower().replace("-", "_")
        if code in {"auto", "automatic", "detect"}:
            raise InvalidOptions(
                "languages='auto' is not available in pd.open; name the languages, e.g. languages=['en', 'de']",
                hint="Automatic language detection needs the system Tesseract binary; use DocumentProcessor for it.",
            )
        code = ISO_639_1_TO_TESSERACT.get(code, code)
        if not _TESSERACT_ID.fullmatch(code):
            raise InvalidOptions(f"languages contains {part!r}; use ISO codes like 'en' or Tesseract ids like 'eng', 'chi_sim'")
        if code not in codes:
            codes.append(code)
    if not codes:
        raise InvalidOptions("languages must not be empty; omit it for English")
    return tuple(codes)


def _parse_timeout(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidOptions(f"timeout must be a number of seconds, got {value!r}")
    if not math.isfinite(value) or value <= 0:
        raise InvalidOptions(f"timeout must be a positive, finite number of seconds, got {value!r}")
    return float(value)


def _check_cancel(value: object) -> None:
    if value is None or isinstance(value, _EventLike) or callable(value):
        return
    raise InvalidOptions(
        f"cancel must be a threading.Event-like object (with is_set()) or a callable, got {type(value).__name__}"
    )


@dataclass(frozen=True)
class Options:
    """Options accepted by every facade call.

    ``pages`` is normalised to inclusive 1-based ``(first, last)`` ranges (a
    negative single page counts from the end); ``languages`` to Tesseract ids.
    """

    password: str | None = field(default=None, repr=False)
    pages: tuple[PageRange, ...] | None = None
    languages: tuple[str, ...] | None = None
    timeout: float | None = None
    cancel: CancelSignal | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.password is not None and not isinstance(self.password, str):
            raise InvalidOptions("password must be a string or None")
        object.__setattr__(self, "pages", self.pages if _is_normalised(self.pages) else _parse_pages(self.pages))
        object.__setattr__(self, "languages", _parse_languages(self.languages))
        object.__setattr__(self, "timeout", _parse_timeout(self.timeout))
        _check_cancel(self.cancel)

    @classmethod
    def build(cls, **values: Any) -> "Options":
        _reject_unknown(values)
        return cls(**values)

    def merged(self, **overrides: Any) -> "Options":
        """Per-call options: a value given and not ``None`` replaces the default."""
        _reject_unknown(overrides)
        given = {key: value for key, value in overrides.items() if value is not None}
        return replace(self, **given) if given else self

    @property
    def engine_languages(self) -> tuple[str, ...]:
        return self.languages or ("eng",)

    def page_indices(self, page_count: int) -> tuple[int, ...] | None:
        """Zero-based, ascending, de-duplicated indexes, or ``None`` for all pages."""
        if self.pages is None:
            return None
        selected: set[int] = set()
        for first, last in self.pages:
            if first < 0:
                if -first > page_count:
                    raise PageOutOfRange(f"page {first} does not exist: the document has {page_count} page(s)")
                selected.add(page_count + first)
                continue
            if last > page_count:
                raise PageOutOfRange(
                    f"page {last if first <= page_count else first} does not exist: the document has {page_count} page(s)"
                )
            selected.update(range(first - 1, last))
        return tuple(sorted(selected))

    def all_indices(self, page_count: int) -> tuple[int, ...]:
        selected = self.page_indices(page_count)
        return tuple(range(page_count)) if selected is None else selected


def _is_normalised(value: object) -> bool:
    return isinstance(value, tuple) and bool(value) and all(
        isinstance(item, tuple) and len(item) == 2 and all(isinstance(bit, int) and not isinstance(bit, bool) for bit in item)
        and (item[0] == item[1] or 1 <= item[0] <= item[1])
        and item[0] != 0
        for item in value
    )


def _reject_unknown(values: dict[str, Any]) -> None:
    unknown = sorted(set(values) - {item.name for item in fields(Options)})
    if unknown:
        raise InvalidOptions(f"unknown option(s): {', '.join(unknown)}; accepted: {', '.join(OPTION_NAMES)}")
