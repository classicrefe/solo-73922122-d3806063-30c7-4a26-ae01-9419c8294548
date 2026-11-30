"""Compositing engine for the photo-patch tracker.

The working image (校片) is always rebuilt from the stored base PNG plus the
surviving (non-revoked) patch strokes of the *current editing round*, replayed
in their original creation order.  Every stroke pastes the exact pixels it
sampled at creation time, so revoking an earlier stroke never changes what a
later stroke pastes.

Provenance is tracked as a 32-bit mask per pixel: bit ``bit`` is set when the
pixel's *currently visible* value carries data that flowed through the stroke
with that ``bit`` — either pasted by it directly, or sampled (transitively)
from a region that stroke had painted.  Bits are assigned per editing round
(0..31); sealing (``POST /seal``) bakes the composite into the base image and
opens a fresh round with 32 fresh bits.

Review marks (复核标记) are tracked as a second, unbounded bitset per pixel:
bit ``stroke_id`` is set when the pixel's visible value is known to be tainted
by the *already revoked* stroke with that id.  Marks are created at seal time
from the then-visible review pixels, ride along with later sampling (转贴),
are covered by clean pastes, and reappear when the covering stroke is revoked
— exactly like provenance, except they survive sealing and reference stroke
ids from any round.
"""

from __future__ import annotations

import struct
from io import BytesIO

from PIL import Image

MAX_DIM = 256
MAX_STROKES = 32  # provenance masks are 32-bit, per editing round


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


def pack_markers(masks: list[int]) -> bytes:
    """Pack per-pixel review-mark masks (unbounded int bitsets of stroke ids).

    Each pixel is stored as one length byte followed by that many
    little-endian bytes (0 length = no marks), so masks stay compact while
    allowing arbitrarily many referenced stroke ids across rounds.
    """
    out = bytearray()
    for m in masks:
        if m:
            n = (m.bit_length() + 7) // 8
            out.append(n)
            out += m.to_bytes(n, "little")
        else:
            out.append(0)
    return bytes(out)


def unpack_markers(blob: bytes | None, n: int) -> list[int]:
    """Inverse of :func:`pack_markers`; ``None``/empty means "no marks"."""
    if not blob:
        return [0] * n
    masks: list[int] = []
    i, size = 0, len(blob)
    while len(masks) < n and i < size:
        ln = blob[i]
        i += 1
        masks.append(int.from_bytes(blob[i : i + ln], "little") if ln else 0)
        i += ln
    if len(masks) != n or i != size:
        raise ValueError("corrupt marker blob")
    return masks


def has_markers(blob: bytes | None) -> bool:
    """True if a packed marker blob marks at least one pixel."""
    return bool(blob) and any(blob)


def composite(
    width: int,
    height: int,
    base: bytearray,
    base_markers: list[int],
    strokes: list[dict],
) -> tuple[bytearray, list[int], list[int]]:
    """Replay active strokes (ordered by seq) over the base pixels.

    Returns the image, the provenance mask per pixel and the review-mark
    mask per pixel — all three travel together through every paste.
    """
    img = bytearray(base)
    prov = [0] * (width * height)
    markers = list(base_markers)
    for st in strokes:
        _paste(img, prov, markers, width, height, st)
    return img, prov, markers


def _paste(
    img: bytearray, prov: list[int], markers: list[int], W: int, H: int, st: dict
) -> None:
    """Paste one stroke's stored sample at its patch box, clipped to the image."""
    px, py, w, h = st["patch_x"], st["patch_y"], st["w"], st["h"]
    sample = st["sample_data"]
    sprov = st["sample_prov"]
    smark = st["sample_marker"]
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
        markers[do : do + n] = smark[so : so + n]


def take_sample(
    img: bytearray,
    prov: list[int],
    markers: list[int],
    W: int,
    H: int,
    sx: int,
    sy: int,
    w: int,
    h: int,
    bit: int,
) -> tuple[bytes, list[int], list[int]]:
    """Copy the w*h region at (sx, sy) out of the current composite.

    The returned provenance already has the new stroke's own bit OR-ed in, so
    the stored sample can later be pasted verbatim.  Review marks are copied
    as-is: marks ride along with the sampled pixels (转贴).
    """
    sample = bytearray(w * h)
    sprov = [0] * (w * h)
    smark = [0] * (w * h)
    for j in range(h):
        so = (sy + j) * W + sx
        do = j * w
        sample[do : do + w] = img[so : so + w]
        sprov[do : do + w] = [p | bit for p in prov[so : so + w]]
        smark[do : do + w] = markers[so : so + w]
    return bytes(sample), sprov, smark


def _ids_from_bits(bits: int) -> list[int]:
    """Set-bit positions of an unbounded mask, as a list of ids."""
    ids = []
    while bits:
        low = bits & -bits
        ids.append(low.bit_length() - 1)
        bits ^= low
    return ids


def review_coordinates(
    prov: list[int],
    markers: list[int],
    W: int,
    H: int,
    revoked_bits: int,
    bit_to_id: dict[int, int],
) -> tuple[list[dict], dict[int, int]]:
    """Visible pixels needing review, plus a per-stroke-id pixel count.

    A pixel needs review when its visible value is tainted by a revoked
    stroke of the current round (provenance bits) or carries a review mark
    from an earlier round (marker bits).  Counts are keyed by the original
    revoked stroke id (笔号), regardless of the round the taint came from.
    """
    coords = []
    per_id: dict[int, int] = {}
    for i in range(W * H):
        hits = prov[i] & revoked_bits
        mark = markers[i]
        if not hits and not mark:
            continue
        coords.append({"x": i % W, "y": i // W})
        ids = {bit_to_id[b] for b in _ids_from_bits(hits)}
        ids.update(_ids_from_bits(mark))
        for sid in ids:
            per_id[sid] = per_id.get(sid, 0) + 1
    return coords, per_id


def bake_markers(
    prov: list[int],
    markers: list[int],
    revoked_bits: int,
    bit_to_id: dict[int, int],
) -> tuple[list[int], dict[int, int]]:
    """Fold the current round's visible revoked-stroke taint into the marks.

    Used at seal time: every pixel whose visible value still depends on a
    revoked stroke keeps a permanent mark keyed by that stroke's id.  Returns
    the new per-pixel mark masks and the per-stroke-id marked-pixel count.
    """
    out = []
    per_id: dict[int, int] = {}
    for pm, mm in zip(prov, markers):
        m = mm
        hits = pm & revoked_bits
        while hits:
            low = hits & -hits
            m |= 1 << bit_to_id[low.bit_length() - 1]
            hits ^= low
        out.append(m)
        for sid in _ids_from_bits(m):
            per_id[sid] = per_id.get(sid, 0) + 1
    return out, per_id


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
