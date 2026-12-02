import io

import pymupdf
import pytest
from PIL import Image, ImageOps

from platen_document.engine.geometry import RasterDpiMetadataPolicy, RasterPreparer, render_page_pixmap


@pytest.mark.parametrize("policy", list(RasterDpiMetadataPolicy))
def test_direct_pixmap_copy_is_byte_identical_to_png_round_trip(policy):
    with pymupdf.open() as document:
        page = document.new_page(width=200, height=120)
        page.insert_text((20, 60), "Round trip 123", fontsize=18)
        page.draw_rect(pymupdf.Rect(10, 10, 80, 40), color=(1, 0, 0), fill=(0, 0.5, 1))
        prepared = RasterPreparer(150, dpi_metadata_policy=policy).prepare(page)
        pixmap = render_page_pixmap(page, dpi=150)
        with Image.open(io.BytesIO(pixmap.tobytes("png"))) as loaded:
            legacy = ImageOps.exif_transpose(loaded).convert("RGB")
    encoded = io.BytesIO()
    if policy is RasterDpiMetadataPolicy.EMBED_DPI:
        legacy.save(encoded, format="PNG", dpi=(150, 150))
    else:
        legacy.save(encoded, format="PNG")
    assert prepared.image.tobytes() == legacy.tobytes()
    assert prepared.image.size == legacy.size and prepared.image.mode == "RGB"
    assert prepared.png_bytes == encoded.getvalue()
