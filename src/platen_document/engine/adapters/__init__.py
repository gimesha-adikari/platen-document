from .base import EngineAdapter, EngineAvailability
from .ppocrv6_medium import PPOCRv6MediumAdapter
from .structured_slot import StructuredDocumentAdapterSlot
from .tesseract import TesseractAdapter
from .tesserocr import TesserocrAdapter

__all__ = [
    "EngineAdapter", "EngineAvailability", "PPOCRv6MediumAdapter",
    "StructuredDocumentAdapterSlot", "TesseractAdapter", "TesserocrAdapter",
]
