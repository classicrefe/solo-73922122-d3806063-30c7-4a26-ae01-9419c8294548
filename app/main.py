"""FastAPI surface for the photo-patch tracker.

Workflow: upload one 8-bit grayscale PNG (<= 256x256), apply up to 32 patch
strokes (sample box + same-size patch box, sampling the composite as it was
just before the stroke), revoke any stroke, and query the rebuilt composite
together with the coordinates that need re-review because they directly or
indirectly sampled from a revoked stroke.  All state lives in SQLite, so
queries and revokes keep working across restarts.
"""

from __future__ import annotations

import base64
import os

from fastapi import FastAPI, File, HTTPException, UploadFile, status
from fastapi.responses import RedirectResponse, Response

from . import engine
from .db import Store
from .schemas import (
    ImageInfo,
    Point,
    Rect,
    RevokeResult,
    StateResponse,
    StrokeIn,
    StrokeOut,
)

DEFAULT_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "app.db"
)

DESCRIPTION = """旧照修复贴补追踪。

* `POST /image` 上传底片（≤256×256 的 8 位灰度 PNG；会清空已有贴补）。
* `POST /strokes` 落一笔贴补：取样框 + 同尺寸贴补框，从落笔前的校片取样，两框可重叠。
* `DELETE /strokes/{id}` 撤回任意一笔；剩余贴补按原顺序、用各自落笔时取到的像素重新叠出校片。
* `GET /state` 同时返回当前 PNG（base64）和需复核坐标——只标当前可见且直接或间接取自已撤回贴补的像素。
"""


def create_app(db_path: str | None = None) -> FastAPI:
    store = Store(db_path or os.environ.get("APP_DB_PATH") or DEFAULT_DB_PATH)
    app = FastAPI(title="旧照贴补追踪 API", version="1.0.0", description=DESCRIPTION)

    # ---- helpers --------------------------------------------------------

    def engine_strokes(rows) -> list[dict]:
        return [
            {
                "patch_x": r["patch_x"],
                "patch_y": r["patch_y"],
                "w": r["w"],
                "h": r["h"],
                "sample_data": r["sample_data"],
                "sample_prov": engine.unpack_prov(r["sample_prov"]),
            }
            for r in rows
        ]

    def current_composite():
        """(image_row, W, H, pixels, provenance) or 404 if no base image yet."""
        row = store.get_image()
        if row is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "no base image yet — upload one via POST /image or POST /demo/seed",
            )
        w, h, base = engine.base_pixels(row["png"])
        img, prov = engine.composite(w, h, base, engine_strokes(store.list_strokes(True)))
        return row, w, h, img, prov

    def stroke_out(r) -> StrokeOut:
        return StrokeOut(
            id=r["id"],
            seq=r["seq"],
            sample=Rect(x=r["sample_x"], y=r["sample_y"], w=r["w"], h=r["h"]),
            patch=Point(x=r["patch_x"], y=r["patch_y"]),
            revoked=bool(r["revoked"]),
            created_at=r["created_at"],
        )

    def state_payload() -> StateResponse:
        _, w, h, img, prov = current_composite()
        rows = store.list_strokes()
        revoked_mask = 0
        seq_to_id = {}
        for r in rows:
            seq_to_id[r["seq"]] = r["id"]
            if r["revoked"]:
                revoked_mask |= 1 << r["seq"]
        coords, per_seq = engine.review_coordinates(prov, w, h, revoked_mask)
        return StateResponse(
            width=w,
            height=h,
            png_base64=base64.b64encode(engine.to_png(img, w, h)).decode("ascii"),
            review={
                "count": len(coords),
                "coordinates": coords,
                "by_revoked_stroke": {
                    str(seq_to_id[seq]): n for seq, n in sorted(per_seq.items())
                },
            },
            strokes=[stroke_out(r) for r in rows],
        )

    # ---- routes ---------------------------------------------------------

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    @app.get("/health", include_in_schema=False)
    def health():
        return {"status": "ok"}

    @app.post("/image", response_model=ImageInfo, summary="上传/替换底片（清空已有贴补）")
    def upload_image(file: UploadFile = File(description="8-bit grayscale PNG, <= 256x256")):
        data = file.file.read()
        try:
            w, h = engine.validate_base_png(data)
        except engine.ImageValidationError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        with store.lock:
            cleared = store.replace_image(w, h, data)
        return ImageInfo(
            width=w,
            height=h,
            strokes_cleared=cleared,
            message="base image stored; previous strokes were cleared",
        )

    @app.post(
        "/demo/seed",
        response_model=ImageInfo,
        summary="生成一张演示底片（便于在 /docs 里直接试）",
    )
    def demo_seed():
        png = engine.demo_png()
        w, h = engine.validate_base_png(png)
        with store.lock:
            cleared = store.replace_image(w, h, png)
        return ImageInfo(
            width=w,
            height=h,
            strokes_cleared=cleared,
            message="demo base image stored (128x128 gradient + dark/light blocks)",
        )

    @app.post(
        "/strokes",
        response_model=StrokeOut,
        status_code=status.HTTP_201_CREATED,
        summary="落一笔贴补",
    )
    def add_stroke(body: StrokeIn):
        with store.lock:
            _, W, H, img, prov = current_composite()
            s = body.sample
            if s.x + s.w > W or s.y + s.h > H:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    f"sample box (x={s.x}, y={s.y}, {s.w}x{s.h}) exceeds image bounds {W}x{H}",
                )
            if store.stroke_count() >= engine.MAX_STROKES:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"stroke limit of {engine.MAX_STROKES} reached"
                    " (revoked strokes are kept for provenance and still count)",
                )
            seq = store.next_seq()
            sample, sprov = engine.take_sample(
                img, prov, W, H, s.x, s.y, s.w, s.h, 1 << seq
            )
            stroke_id = store.add_stroke(
                seq, s.x, s.y, body.patch.x, body.patch.y,
                s.w, s.h, sample, engine.pack_prov(sprov),
            )
            return stroke_out(store.get_stroke(stroke_id))

    @app.get("/strokes", response_model=list[StrokeOut], summary="列出全部贴补（含已撤回）")
    def list_strokes():
        return [stroke_out(r) for r in store.list_strokes()]

    @app.delete(
        "/strokes/{stroke_id}",
        response_model=RevokeResult,
        summary="撤回一笔贴补",
    )
    def revoke_stroke(stroke_id: int):
        with store.lock:
            r = store.get_stroke(stroke_id)
            if r is None:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, f"stroke {stroke_id} not found"
                )
            if r["revoked"]:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, f"stroke {stroke_id} is already revoked"
                )
            store.revoke(stroke_id)
            # count flagged pixels directly (no PNG/pydantic round-trip)
            _, w, h, _, prov = current_composite()
            revoked_mask = 0
            for row in store.list_strokes():
                if row["revoked"]:
                    revoked_mask |= 1 << row["seq"]
            review_count = len(engine.review_coordinates(prov, w, h, revoked_mask)[0])
        return RevokeResult(
            revoked_id=stroke_id,
            review_count=review_count,
            message=f"stroke {stroke_id} revoked; composite rebuilt from remaining strokes",
        )

    @app.get(
        "/state",
        response_model=StateResponse,
        summary="查询当前校片 PNG + 需复核坐标",
    )
    def get_state():
        return state_payload()

    @app.get(
        "/composite.png",
        response_class=Response,
        summary="当前校片的原始 PNG（便于直接查看）",
    )
    def composite_png():
        _, w, h, img, _ = current_composite()
        return Response(content=engine.to_png(img, w, h), media_type="image/png")

    return app


app = create_app()
