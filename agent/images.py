"""Pictures the model looks at itself: encode a file, render a PDF page.

There is no OCR step and no separate vision endpoint in the harness. A
multimodal model sees images natively — it just needs the pixels in the
conversation, as an `image_url` content part, the same way a chat attachment
already travels. So a tool that reads a picture returns its bytes here and
`run_turn` attaches them to the turn as image parts.

Bounded on purpose: one "show me every slide" must not turn into a hundred
megapixel parts. Renders are capped in page count, longest side and bytes, and
the base64 rides in the stored wire record so a replay stays byte-identical.
"""
from __future__ import annotations

import base64
import io
from pathlib import Path

IMAGE_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# Longest side of an attached picture, in pixels. Providers downscale anything
# larger themselves; doing it here keeps the base64 (and the turn's stored wire
# record) from carrying pixels nothing looks at.
MAX_SIDE = 1568
# Raw bytes above this are re-encoded (PNG -> JPEG when still big).
MAX_BYTES = 1_500_000
# PDF pages rendered to pictures by one content_read_file call.
MAX_PAGES = 4
PDF_DPI = 110


def image_mime(path: Path | str) -> str | None:
    """The MIME type when `path` names a picture, else None."""
    return IMAGE_MIMES.get(Path(str(path)).suffix.lower())


def encode_image(raw: bytes, mime: str, max_side: int = MAX_SIDE) -> tuple[str, str]:
    """(mime, base64) for one picture, downscaled/re-encoded when oversized.

    Pillow is optional — it ships in the deployment image and not always in a
    dev checkout, and a picture whose bytes cannot be decoded is still worth
    attaching as-is. Any decode failure falls back to the raw bytes.
    """
    small = len(raw) <= MAX_BYTES
    if small:
        try:
            from PIL import Image
        except Exception:
            return mime, base64.b64encode(raw).decode("ascii")
        try:
            with Image.open(io.BytesIO(raw)) as im:
                if max(im.size) <= max_side:
                    return mime, base64.b64encode(raw).decode("ascii")
        except Exception:
            return mime, base64.b64encode(raw).decode("ascii")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            w, h = im.size
            scale = min(1.0, max_side / max(w, h)) if max_side > 0 else 1.0
            size = (max(1, int(w * scale)), max(1, int(h * scale)))
            out = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
            if size != (w, h):
                out = out.resize(size, Image.LANCZOS)
            buf = io.BytesIO()
            if mime == "image/png":
                out.save(buf, format="PNG", optimize=True)
                if buf.tell() <= MAX_BYTES:
                    return "image/png", base64.b64encode(buf.getvalue()).decode("ascii")
                buf = io.BytesIO()
            out.convert("RGB").save(buf, format="JPEG", quality=85)
            return "image/jpeg", base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return mime, base64.b64encode(raw).decode("ascii")


def page_count(pdf: Path) -> int:
    """Pages in a PDF. Raises ImportError when PyMuPDF is unavailable."""
    import pymupdf

    doc = pymupdf.open(str(pdf))
    try:
        return int(doc.page_count)
    finally:
        doc.close()


def render_pdf_pages(pdf: Path, pages: list[int], dpi: int = PDF_DPI) -> list[tuple[int, bytes]]:
    """[(page_no, png bytes)] for the 1-based `pages` that exist in `pdf`.

    Raises ImportError when PyMuPDF is unavailable (a dev checkout without its
    native libs); the caller turns that into a plain tool error.
    """
    import pymupdf

    out: list[tuple[int, bytes]] = []
    doc = pymupdf.open(str(pdf))
    try:
        for pno in pages:
            if 1 <= pno <= doc.page_count:
                pix = doc.load_page(pno - 1).get_pixmap(dpi=dpi)
                out.append((pno, pix.tobytes("png")))
    finally:
        doc.close()
    return out
