"""FastAPI surface for the photo-patch tracker.

Workflow: upload one 8-bit grayscale PNG (<= 256x256), apply up to 32 patch
strokes per editing round (sample box + same-size patch box, sampling the
composite as it was just before the stroke), revoke any stroke of the current
round, and query the rebuilt composite together with the coordinates that
need re-review because they directly or indirectly sampled from a revoked
stroke.  Sealing (POST /seal) bakes the current composite into the base image
as the next round's starting point: old strokes can no longer be revoked,
stroke numbers keep increasing, a fresh 32-stroke quota opens, and the
currently visible review pixels are kept as marks that ride along with later
sampling.  All state lives in SQLite, so queries, revokes and seals keep
working across restarts, and databases from the previous schema version are
migrated on open.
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
    SealResult,
    StateResponse,
    StrokeIn,
    StrokeOut,
)

DEFAULT_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "app.db"
)

DESCRIPTION = """旧照修复贴补追踪。

* `POST /image` 上传底片（≤256×256 的 8 位灰度 PNG；会清空已有贴补和复核标记）。
* `POST /strokes` 落一笔贴补：取样框 + 同尺寸贴补框，从落笔前的校片取样，两框可重叠。
* `DELETE /strokes/{id}` 撤回任意一笔**本轮**贴补；剩余贴补按原顺序、用各自落笔时取到的像素重新叠出校片。
* `POST /seal` 封存：把当前校片作为下一轮底稿——旧笔不可再撤回、笔号接着排、新一轮可再落 32 笔；
  当前可见的待复核像素作为复核标记留在底稿里，之后从这些像素取样时标记随像素转贴。
* `GET /state` 同时返回当前 PNG（base64）和需复核坐标——只标当前可见且直接或间接取自已撤回贴补的像素
  （含历次封存留下的标记），并按原撤回笔号计数。
"""


def create_app(db_path: str | None = None) -> FastAPI:
    store = Store(db_path or os.environ.get("APP_DB_PATH") or DEFAULT_DB_PATH)
    app = FastAPI(title="旧照贴补追踪 API", version="1.1.0", description=DESCRIPTION)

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
                "sample_marker": engine.unpack_markers(
                    r["sample_marker"], r["w"] * r["h"]
                ),
            }
            for r in rows
        ]

    def current_composite():
        """(image_row, W, H, pixels, provenance, marks) or 404 if no base image."""
        row = store.get_image()
        if row is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "no base image yet — upload one via POST /image or POST /demo/seed",
            )
        w, h, base = engine.base_pixels(row["png"])
        base_marks = engine.unpack_markers(row["markers"], w * h)
        active = store.list_strokes(only_active=True, only_round=row["round"])
        img, prov, marks = engine.composite(
            w, h, base, base_marks, engine_strokes(active)
        )
        return row, w, h, img, prov, marks

    def review_bits(round_no: int) -> tuple[int, dict[int, int]]:
        """(revoked provenance bits, bit -> stroke id) for one editing round."""
        revoked_bits = 0
        bit_to_id: dict[int, int] = {}
        for r in store.list_strokes(only_round=round_no):
            bit_to_id[r["bit"]] = r["id"]
            if r["revoked"]:
                revoked_bits |= 1 << r["bit"]
        return revoked_bits, bit_to_id

    def review_state(prov, marks, w: int, h: int, round_no: int):
        revoked_bits, bit_to_id = review_bits(round_no)
        return engine.review_coordinates(prov, marks, w, h, revoked_bits, bit_to_id)

    def current_round_no() -> int:
        row = store.get_image()
        return row["round"] if row is not None else 0

    def stroke_out(r, current_round: int) -> StrokeOut:
        return StrokeOut(
            id=r["id"],
            seq=r["seq"],
            bit=r["bit"],
            round=r["round"],
            sealed=r["round"] < current_round,
            sample=Rect(x=r["sample_x"], y=r["sample_y"], w=r["w"], h=r["h"]),
            patch=Point(x=r["patch_x"], y=r["patch_y"]),
            revoked=bool(r["revoked"]),
            created_at=r["created_at"],
        )

    def state_payload() -> StateResponse:
        row, w, h, img, prov, marks = current_composite()
        rnd = row["round"]
        coords, per_id = review_state(prov, marks, w, h, rnd)
        return StateResponse(
            width=w,
            height=h,
            round=rnd,
            png_base64=base64.b64encode(engine.to_png(img, w, h)).decode("ascii"),
            review={
                "count": len(coords),
                "coordinates": coords,
                "by_revoked_stroke": {
                    str(sid): n for sid, n in sorted(per_id.items())
                },
            },
            strokes=[stroke_out(r, rnd) for r in store.list_strokes()],
        )

    # ---- routes ---------------------------------------------------------

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    @app.get("/health", include_in_schema=False)
    def health():
        return {"status": "ok"}

    @app.post("/image", response_model=ImageInfo, summary="上传/替换底片（清空已有贴补和复核标记）")
    def upload_image(file: UploadFile = File(description="8-bit grayscale PNG, <= 256x256")):
        data = file.file.read()
        try:
            w, h = engine.validate_base_png(data)
        except engine.ImageValidationError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        with store.lock:
            cleared, had_marks = store.replace_image(w, h, data)
        return ImageInfo(
            width=w,
            height=h,
            strokes_cleared=cleared,
            markers_cleared=had_marks,
            message="base image stored; previous strokes and review marks were cleared",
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
            cleared, had_marks = store.replace_image(w, h, png)
        return ImageInfo(
            width=w,
            height=h,
            strokes_cleared=cleared,
            markers_cleared=had_marks,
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
            row, W, H, img, prov, marks = current_composite()
            rnd = row["round"]
            s = body.sample
            if s.x + s.w > W or s.y + s.h > H:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                    f"sample box (x={s.x}, y={s.y}, {s.w}x{s.h}) exceeds image bounds {W}x{H}",
                )
            used = store.round_stroke_count(rnd)
            if used >= engine.MAX_STROKES:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"stroke limit of {engine.MAX_STROKES} reached for round {rnd}"
                    " (revoked strokes are kept for provenance and still count);"
                    " seal the sheet via POST /seal to open a fresh round",
                )
            seq = store.next_seq()
            sample, sprov, smark = engine.take_sample(
                img, prov, marks, W, H, s.x, s.y, s.w, s.h, 1 << used
            )
            stroke_id = store.add_stroke(
                seq, used, rnd, s.x, s.y, body.patch.x, body.patch.y,
                s.w, s.h, sample, engine.pack_prov(sprov), engine.pack_markers(smark),
            )
            return stroke_out(store.get_stroke(stroke_id), rnd)

    @app.get("/strokes", response_model=list[StrokeOut], summary="列出全部贴补（含已撤回、已封存）")
    def list_strokes():
        rnd = current_round_no()
        return [stroke_out(r, rnd) for r in store.list_strokes()]

    @app.delete(
        "/strokes/{stroke_id}",
        response_model=RevokeResult,
        summary="撤回一笔本轮贴补",
    )
    def revoke_stroke(stroke_id: int):
        with store.lock:
            r = store.get_stroke(stroke_id)
            if r is None:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, f"stroke {stroke_id} not found"
                )
            rnd = current_round_no()
            if r["round"] < rnd:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"stroke {stroke_id} was sealed into the base image"
                    " and can no longer be revoked",
                )
            if r["revoked"]:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, f"stroke {stroke_id} is already revoked"
                )
            store.revoke(stroke_id)
            # count flagged pixels directly (no PNG/pydantic round-trip)
            _, w, h, _, prov, marks = current_composite()
            review_count = len(review_state(prov, marks, w, h, rnd)[0])
        return RevokeResult(
            revoked_id=stroke_id,
            review_count=review_count,
            message=f"stroke {stroke_id} revoked; composite rebuilt from remaining strokes",
        )

    @app.post(
        "/seal",
        response_model=SealResult,
        summary="封存：当前校片作为下一轮底稿（复核标记随之保留）",
    )
    def seal_round():
        with store.lock:
            row, w, h, img, prov, marks = current_composite()
            rnd = row["round"]
            revoked_bits, bit_to_id = review_bits(rnd)
            sealed_count = store.round_stroke_count(rnd)
            # Bake the visible review pixels into permanent marks keyed by the
            # original revoked stroke ids, then commit base + marks + the new
            # round's quota in one atomic UPDATE (see Store.seal).
            new_marks, per_id = engine.bake_markers(prov, marks, revoked_bits, bit_to_id)
            png = engine.to_png(img, w, h)
            store.seal(png, engine.pack_markers(new_marks))
        return SealResult(
            round=rnd + 1,
            sealed_strokes=sealed_count,
            marked_pixels=sum(1 for m in new_marks if m),
            by_revoked_stroke={str(sid): n for sid, n in sorted(per_id.items())},
            message=(
                f"round {rnd} sealed into the base image; round {rnd + 1} open"
                f" with {engine.MAX_STROKES} strokes available"
            ),
        )

    @app.get(
        "/state",
        response_model=StateResponse,
        summary="查询当前校片 PNG + 需复核坐标（按原撤回笔号计数）",
    )
    def get_state():
        return state_payload()

    @app.get(
        "/composite.png",
        response_class=Response,
        summary="当前校片的原始 PNG（便于直接查看）",
    )
    def composite_png():
        _, w, h, img, _, _ = current_composite()
        return Response(content=engine.to_png(img, w, h), media_type="image/png")

    return app


app = create_app()
