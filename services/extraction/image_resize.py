"""Shrink a slip photo before it goes to Gemini (fewer input tokens on the trial key).

Runs after the dedup hash, which is taken on the original bytes, so hashes of
slips saved earlier still match.
"""
import io
import logging

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

MAX_LONG_EDGE = 1600


def shrink_image(image_bytes: bytes, mime_type: str) -> tuple[bytes, str]:
    """(bytes, mime) with the long edge at most MAX_LONG_EDGE; the original when it already
    fits or can't be opened (e.g. HEIC), so an odd format still reaches Gemini."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            if max(image.size) <= MAX_LONG_EDGE:
                return image_bytes, mime_type
            image = ImageOps.exif_transpose(image)
            image.thumbnail((MAX_LONG_EDGE, MAX_LONG_EDGE))
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=85)
            return out.getvalue(), "image/jpeg"
    except Exception:
        logger.info("Slip photo not resized (unreadable as %s); sending it as-is", mime_type)
        return image_bytes, mime_type
