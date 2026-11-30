"""Compositing engine for the photo-patch tracker.

The working image (校片) is always rebuilt from the stored base PNG plus the
surviving (non-revoked) patch strokes, replayed in their original creation
order.  Every stroke pastes the exact pixels it sampled at creation time, so
revoking an earlier stroke never changes what a later stroke pastes.

Provenance is tracked as a 32-bit mask per pixel: bit ``seq`` is set when the
pixel's *currently visible* value carries data that flowed through the stroke
with that ``seq`` — either pasted by it directly, or sampled (transitively)
from a region that stroke had painted.  A stroke's stored sample provenance
already has its own bit OR-ed in, so pasting is a plain copy.
"""

from __future__ import annotations

import struct
from collections import Counter
from io import BytesIO

from PIL import Image

MAX_DIM = 256
MAX_STROKES = 32  # provenance masks are 32-bit


class ImageValidationError(ValueError):
    """Raised when an uploaded base image does not meet the requirements."""


def validate_base_png(png_bytes: bytes) -> tuple[int, int]:
    """Check the upload is an 8-bit grayscale PNG within 1..256 px per side."""
    if not png_bytes:
        raise ImageValidationError("empty file")
    try:
        img = Image.open(BytesIO(png_bytes))
        fmt, mode, size = img.format, img.mode, img.size
        img.load()
    except Exception as exc:  # noqa: BLE001 - any decoder failure means "not a valid PNG"
        raise ImageValidationError(f"not a readable PNG: {exc}") from exc
    if fmt != "PNG":
        raise ImageValidationError(f"expected a PNG file, got {fmt or 'unknown format'}")
    if mode != "L":
        raise ImageValidationError(
            f"expected 8-bit grayscale (Pillow mode 'L'), got mode {mode!r}"
        )
    w, h = size
    if not (1 <= w <= MAX_DIM and 1 <= h <= MAX_DIM):
        raise ImageValidationError(
            f"dimensions must be within 1..{MAX_DIM} px per side, got {w}x{h}"
        )
    return w, h


def base_pixels(png_bytes: bytes) -> tuple[int, int, bytearray]:
    """Decode a validated base PNG into raw row-major pixels."""
    img = Image.open(BytesIO(png_bytes))
    img.load()
    w, h = img.size
    return w, h, bytearray(img.tobytes())


def pack_prov(values: list[int]) -> bytes:
    return struct.pack("<%dI" % len(values), *values)


def unpack_prov(blob: bytes) -> list[int]:
    return list(struct.unpack("<%dI" % (len(blob) // 4), blob))


def composite(
    width: int, height: int, base: bytearray, strokes: list[dict]
) -> tuple[bytearray, list[int]]:
    """Replay active strokes (ordered by seq) over the base pixels."""
    img = bytearray(base)
    prov = [0] * (width * height)
    for st in strokes:
        _paste(img, prov, width, height, st)
    return img, prov


def _paste(img: bytearray, prov: list[int], W: int, H: int, st: dict) -> None:
    """Paste one stroke's stored sample at its patch box, clipped to the image."""
    px, py, w, h = st["patch_x"], st["patch_y"], st["w"], st["h"]
    sample = st["sample_data"]
    sprov = st["sample_prov"]
    for j in range(h):
        y = py + j
        if y < 0 or y >= H:
            continue
        x0 = px if px > 0 else 0
        x1 = px + w
        if x1 > W:
            x1 = W
        if x0 >= x1:
            continue
        so = j * w + (x0 - px)
        do = y * W + x0
        n = x1 - x0
        img[do : do + n] = sample[so : so + n]
        prov[do : do + n] = sprov[so : so + n]


def take_sample(
    img: bytearray, prov: list[int], W: int, H: int,
    sx: int, sy: int, w: int, h: int, bit: int,
) -> tuple[bytes, list[int]]:
    """Copy the w*h region at (sx, sy) out of the current composite.

    The returned provenance already has the new stroke's own bit OR-ed in, so
    the stored sample can later be pasted verbatim.
    """
    sample = bytearray(w * h)
    sprov = [0] * (w * h)
    for j in range(h):
        so = (sy + j) * W + sx
        do = j * w
        sample[do : do + w] = img[so : so + w]
        sprov[do : do + w] = [p | bit for p in prov[so : so + w]]
    return bytes(sample), sprov


def review_coordinates(
    prov: list[int], W: int, H: int, revoked_mask: int
) -> tuple[list[dict], dict[int, int]]:
    """Visible pixels whose provenance touches any revoked stroke.

    Returns the coordinate list plus a per-seq pixel count.
    """
    coords = [
        {"x": i % W, "y": i // W}
        for i, mask in enumerate(prov)
        if mask & revoked_mask
    ]
    # per-seq counts via distinct-mask histogram (few distinct masks in practice)
    per_seq: dict[int, int] = {}
    for mask, n in Counter(prov).items():
        hits = mask & revoked_mask
        if not hits:
            continue
        b = hits
        while b:
            low = b & -b
            seq = low.bit_length() - 1
            per_seq[seq] = per_seq.get(seq, 0) + n
            b ^= low
    return coords, per_seq


def to_png(img: bytearray, W: int, H: int) -> bytes:
    out = Image.frombytes("L", (W, H), bytes(img))
    buf = BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def demo_png() -> bytes:
    """Deterministic 128x128 8-bit grayscale demo photo (gradient + 2 blocks)."""
    W = H = 128
    img = Image.new("L", (W, H))
    px = img.load()
    for y in range(H):
        for x in range(W):
            px[x, y] = (x * 2 + y * 3) % 256
    for y in range(16, 48):  # dark block
        for x in range(16, 48):
            px[x, y] = 32
    for y in range(72, 104):  # light block
        for x in range(72, 104):
            px[x, y] = 224
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
