"""Small picture work for the desktop tools: whether two frames differ and
where, and a cut of a frame shown larger.

Frames are JPEGs of the whole scope. Comparing them at a quarter of their
size is fast (the decoder scales while it reads) and still sees a button
changing state; a blinking text cursor alone stays under the threshold.
"""

from __future__ import annotations

import io

from PIL import Image, ImageChops

# Frames are compared at 1/REDUCE of their size.
REDUCE = 4
# A pixel counts as changed when its brightness moved by more than this.
PIXEL_DELTA = 28
# Fewer changed pixels than this share of the picture: the same screen
# (a blinking cursor, a clock's digit).
SAME_SHARE = 0.00025
# The smallest cut worth showing, and how far a cut is enlarged.
MIN_REGION = 24
MAX_ZOOM = 3.0
ZOOM_TARGET = 1100  # the long edge an enlarged cut aims for


def _reduced(jpeg: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(jpeg))
    im.draft("L", (max(1, im.width // REDUCE), max(1, im.height // REDUCE)))
    return im.convert("L")


def change(before: bytes | None, after: bytes | None, ignore: list | None = None) -> dict | None:
    """What changed between two frames of one size: None when they show the
    same screen, else `share` (0..1 of the picture) and `box` (x, y, width,
    height in frame pixels) around everything that changed. Frames of
    different sizes changed entirely. `ignore` lists boxes, as fractions of
    the picture (x, y, width, height in 0..1), that are not compared: the
    floating bar is there in one frame and hidden in the next."""
    if before is None or after is None:
        return None
    if before == after:
        return None
    a, b = _reduced(before), _reduced(after)
    full = Image.open(io.BytesIO(after)).size
    if a.size != b.size:
        return dict(share=1.0, box=[0, 0, full[0], full[1]])
    diff = ImageChops.difference(a, b).point(lambda v: 255 if v > PIXEL_DELTA else 0)
    for box in ignore or []:
        try:
            x, y, w, h = (float(v) for v in box)
        except (TypeError, ValueError):
            continue
        diff.paste(
            0,
            (
                max(0, int(x * a.width) - 1),
                max(0, int(y * a.height) - 1),
                min(a.width, int((x + w) * a.width) + 2),
                min(a.height, int((y + h) * a.height) + 2),
            ),
        )
    box = diff.getbbox()
    if box is None:
        return None
    changed = diff.histogram()[255]
    share = changed / (a.width * a.height)
    if share < SAME_SHARE:
        return None
    sx, sy = full[0] / a.width, full[1] / a.height
    return dict(
        share=round(share, 4),
        box=[round(box[0] * sx), round(box[1] * sy), round((box[2] - box[0]) * sx), round((box[3] - box[1]) * sy)],
    )


def clamp_region(region, width: int, height: int) -> list[int]:
    """`region` (x, y, width, height in frame pixels) kept inside the frame
    and at least MIN_REGION on a side. ValueError when it is not four numbers
    or lies outside the frame."""
    try:
        x, y, w, h = (int(round(float(v))) for v in region)
    except (TypeError, ValueError):
        raise ValueError("region is [x, y, width, height] in the picture's pixels") from None
    if w <= 0 or h <= 0:
        raise ValueError("region needs a width and a height above zero")
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    if x1 <= x0 or y1 <= y0:
        raise ValueError(f"region is outside the picture ({width}x{height})")
    if x1 - x0 < MIN_REGION:
        x0 = max(0, min(x0, width - MIN_REGION))
        x1 = min(width, x0 + MIN_REGION)
    if y1 - y0 < MIN_REGION:
        y0 = max(0, min(y0, height - MIN_REGION))
        y1 = min(height, y0 + MIN_REGION)
    return [x0, y0, x1 - x0, y1 - y0]


def cut(jpeg: bytes, region: list[int]) -> tuple[bytes, float]:
    """The region of a frame as its own JPEG, enlarged so small text reads
    easily: (picture, zoom). A point (px, py) in the cut is at
    region.x + px / zoom, region.y + py / zoom in the frame."""
    im = Image.open(io.BytesIO(jpeg)).convert("RGB")
    x, y, w, h = region
    part = im.crop((x, y, x + w, y + h))
    zoom = max(1.0, min(MAX_ZOOM, ZOOM_TARGET / max(w, h)))
    if zoom > 1.01:
        part = part.resize((round(w * zoom), round(h * zoom)), Image.LANCZOS)
    else:
        zoom = 1.0
    out = io.BytesIO()
    part.save(out, "JPEG", quality=88)
    return out.getvalue(), round(part.width / w, 3) if zoom > 1.0 else 1.0
