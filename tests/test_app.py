"""Self-tests for the photo-patch tracker (run: python -m pytest tests/ -v)."""

from __future__ import annotations

import base64
import io
import os
import sys

import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402


# ---- helpers -------------------------------------------------------------


def make_png(w: int, h: int, mode: str = "L", fmt: str = "PNG") -> bytes:
    """Grayscale test image where pixel(x, y) == (x + w*y) % 256."""
    img = Image.new(mode, (w, h))
    if mode == "L":
        img.putdata([(x + w * y) % 256 for y in range(h) for x in range(w)])
    else:
        img.putdata([(x % 256, y % 256, 128) for y in range(h) for x in range(w)])
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def upload(client: TestClient, w: int = 16, h: int = 16):
    r = client.post("/image", files={"file": ("base.png", make_png(w, h), "image/png")})
    assert r.status_code == 200, r.text
    return r


def add_stroke(client, sx, sy, w, h, px, py, expect=201):
    r = client.post(
        "/strokes",
        json={"sample": {"x": sx, "y": sy, "w": w, "h": h}, "patch": {"x": px, "y": py}},
    )
    assert r.status_code == expect, r.text
    return r


def state(client):
    r = client.get("/state")
    assert r.status_code == 200, r.text
    body = r.json()
    img = Image.open(io.BytesIO(base64.b64decode(body["png_base64"])))
    img.load()
    return body, img


def px(img, x, y):
    return img.getpixel((x, y))


def base_val(x, y, w=16):
    return (x + w * y) % 256


# ---- image upload ----------------------------------------------------------


def test_state_requires_image(client):
    assert client.get("/state").status_code == 404


def test_upload_validation(client):
    # not a PNG at all
    r = client.post("/image", files={"file": ("x.png", b"not a png", "image/png")})
    assert r.status_code == 400
    # JPEG bytes are rejected (must be PNG)
    r = client.post(
        "/image",
        files={"file": ("x.png", make_png(8, 8, fmt="JPEG"), "image/png")},
    )
    assert r.status_code == 400
    # RGB PNG rejected (must be 8-bit grayscale)
    r = client.post(
        "/image", files={"file": ("x.png", make_png(8, 8, mode="RGB"), "image/png")}
    )
    assert r.status_code == 400
    # too large
    r = client.post(
        "/image", files={"file": ("x.png", make_png(257, 4), "image/png")}
    )
    assert r.status_code == 400
    # 256x256 exactly is fine
    r = client.post(
        "/image", files={"file": ("x.png", make_png(256, 256), "image/png")}
    )
    assert r.status_code == 200
    assert r.json()["width"] == 256


def test_upload_replaces_and_clears_strokes(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 8, 8)
    r = upload(client, 8, 8)
    assert r.json()["strokes_cleared"] == 1
    body, img = state(client)
    assert (body["width"], body["height"]) == (8, 8)
    assert body["strokes"] == []
    assert body["review"]["count"] == 0


# ---- stroke semantics ------------------------------------------------------


def test_basic_patch(client):
    upload(client)
    r = add_stroke(client, 0, 0, 4, 4, 8, 0)
    assert r.json()["id"] == 1
    body, img = state(client)
    for y in range(4):
        for x in range(4):
            assert px(img, 8 + x, y) == base_val(x, y)  # pasted copy
    assert px(img, 7, 0) == base_val(7, 0)  # untouched surroundings
    assert px(img, 12, 0) == base_val(12, 0)
    assert body["review"]["count"] == 0


def test_overlapping_boxes_sample_pre_stroke(client):
    """Sample and patch boxes may overlap; sampling sees the pre-stroke image."""
    upload(client)
    add_stroke(client, 0, 0, 8, 8, 4, 0)  # boxes overlap by 4x8
    _, img = state(client)
    for y in range(8):
        for x in range(8):
            # pixel (4+x, y) must equal the ORIGINAL base(x, y), no smearing
            assert px(img, 4 + x, y) == base_val(x, y)
    assert px(img, 8, 0) == base_val(4, 0)  # would be base_val(8,0) if smeared


def test_patch_box_clipped_to_image(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, -2, -2)  # only the bottom-right 2x2 lands
    _, img = state(client)
    for y in range(2):
        for x in range(2):
            assert px(img, x, y) == base_val(x + 2, y + 2)
    assert px(img, 2, 0) == base_val(2, 0)


def test_patch_fully_off_image_is_noop(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 100, 100)
    _, img = state(client)
    assert px(img, 0, 0) == base_val(0, 0)
    assert px(img, 15, 15) == base_val(15, 15)


def test_stroke_validation(client):
    upload(client)
    add_stroke(client, 13, 0, 4, 4, 0, 0, expect=422)  # sample box out of bounds
    add_stroke(client, 0, 14, 4, 4, 0, 0, expect=422)
    add_stroke(client, -1, 0, 4, 4, 0, 0, expect=422)  # negative sample origin
    r = client.post(
        "/strokes",
        json={"sample": {"x": 0, "y": 0, "w": 0, "h": 4}, "patch": {"x": 0, "y": 0}},
    )
    assert r.status_code == 422  # zero-size box


def test_stroke_cap_32(client):
    upload(client)
    for i in range(32):
        add_stroke(client, 0, 0, 1, 1, i % 16, i // 16)
    add_stroke(client, 0, 0, 1, 1, 0, 0, expect=409)
    # revoking does not free a slot (history is kept for provenance)
    assert client.delete("/strokes/1").status_code == 200
    add_stroke(client, 0, 0, 1, 1, 0, 0, expect=409)


# ---- revoke + review semantics --------------------------------------------


def test_revoke_rebuilds_from_stored_samples(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 8, 0)   # id 1: base(0..3,0..3) -> (8,0)
    add_stroke(client, 8, 0, 4, 4, 0, 8)   # id 2: samples stroke 1's paste -> (0,8)

    r = client.delete("/strokes/1")
    assert r.status_code == 200
    assert r.json()["review_count"] == 16

    body, img = state(client)
    # stroke 1's paste is gone, base shows through again
    for y in range(4):
        for x in range(4):
            assert px(img, 8 + x, y) == base_val(8 + x, y)
    # stroke 2 still pastes the pixels it sampled at stroke time
    for y in range(4):
        for x in range(4):
            assert px(img, x, 8 + y) == base_val(x, y)
    # review flags exactly stroke 2's visible paste (direct taint from stroke 1)
    review = body["review"]
    assert review["count"] == 16
    assert review["by_revoked_stroke"] == {"1": 16}
    got = {(c["x"], c["y"]) for c in review["coordinates"]}
    assert got == {(x, 8 + y) for x in range(4) for y in range(4)}


def test_indirect_taint(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 8, 0)   # id 1
    add_stroke(client, 8, 0, 4, 4, 0, 8)   # id 2: direct taint from 1
    add_stroke(client, 0, 8, 4, 4, 8, 8)   # id 3: samples stroke 2 -> indirect taint

    client.delete("/strokes/1")
    body, img = state(client)
    review = body["review"]
    assert review["count"] == 32
    assert review["by_revoked_stroke"] == {"1": 32}
    got = {(c["x"], c["y"]) for c in review["coordinates"]}
    expected = {(x, 8 + y) for x in range(4) for y in range(4)} | {
        (8 + x, 8 + y) for x in range(4) for y in range(4)
    }
    assert got == expected
    # indirect copy still shows the originally sampled values
    assert px(img, 8, 8) == base_val(0, 0)


def test_partial_taint(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 8, 0)   # id 1 pastes at x=8..11
    add_stroke(client, 6, 0, 4, 4, 0, 8)   # id 2 samples x=6..9: only 2 columns tainted
    client.delete("/strokes/1")
    body, _ = state(client)
    review = body["review"]
    assert review["count"] == 8
    got = {(c["x"], c["y"]) for c in review["coordinates"]}
    assert got == {(2 + x, 8 + y) for x in range(2) for y in range(4)}


def test_hidden_taint_not_flagged(client):
    """Tainted pixels covered later by a clean stroke are no longer visible."""
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 8, 0)   # id 1
    add_stroke(client, 8, 0, 4, 4, 0, 8)   # id 2: tainted paste at (0..3, 8..11)
    add_stroke(client, 4, 4, 4, 4, 0, 8)   # id 3: clean stroke covers stroke 2's paste
    client.delete("/strokes/1")
    body, _ = state(client)
    assert body["review"]["count"] == 0


def test_revoke_errors(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 8, 0)
    assert client.delete("/strokes/999").status_code == 404
    assert client.delete("/strokes/1").status_code == 200
    assert client.delete("/strokes/1").status_code == 409


def test_revoke_all_clears_review(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 8, 0)
    add_stroke(client, 8, 0, 4, 4, 0, 8)
    client.delete("/strokes/1")
    client.delete("/strokes/2")
    body, img = state(client)
    assert body["review"]["count"] == 0
    assert px(img, 0, 8) == base_val(0, 8)  # back to plain base image


# ---- misc endpoints ---------------------------------------------------------


def test_composite_png_endpoint(client):
    upload(client)
    add_stroke(client, 0, 0, 4, 4, 8, 0)
    r = client.get("/composite.png")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    img = Image.open(io.BytesIO(r.content))
    assert img.mode == "L" and img.size == (16, 16)
    assert img.getpixel((8, 0)) == base_val(0, 0)


def test_demo_seed(client):
    r = client.post("/demo/seed")
    assert r.status_code == 200
    assert (r.json()["width"], r.json()["height"]) == (128, 128)
    body, img = state(client)
    assert img.getpixel((20, 20)) == 32   # dark block
    assert img.getpixel((80, 80)) == 224  # light block


def test_root_and_health(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/docs"
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200


# ---- persistence ------------------------------------------------------------


def test_persistence_across_restart(tmp_path):
    db = str(tmp_path / "persist.db")
    with TestClient(create_app(db)) as c1:
        upload(c1)
        add_stroke(c1, 0, 0, 4, 4, 8, 0)   # id 1
        add_stroke(c1, 8, 0, 4, 4, 0, 8)   # id 2 (tainted by 1)
        c1.delete("/strokes/1")
        before, _ = state(c1)

    # "restart": brand-new app object over the same SQLite file
    with TestClient(create_app(db)) as c2:
        after, img = state(c2)
        assert after["png_base64"] == before["png_base64"]
        assert after["review"] == before["review"]
        assert [s["id"] for s in after["strokes"]] == [1, 2]
        assert after["strokes"][0]["revoked"] is True
        # undo still works after restart
        r = c2.delete("/strokes/2")
        assert r.status_code == 200
        body, img = state(c2)
        assert body["review"]["count"] == 0
        assert px(img, 0, 8) == base_val(0, 8)
