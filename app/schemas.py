from __future__ import annotations

from pydantic import BaseModel, Field


class Rect(BaseModel):
    """A rectangle; for strokes this is the sample box (fully inside the image)."""

    x: int = Field(ge=0, description="left edge, px")
    y: int = Field(ge=0, description="top edge, px")
    w: int = Field(ge=1, le=256, description="width, px")
    h: int = Field(ge=1, le=256, description="height, px")


class Point(BaseModel):
    """Top-left corner of the patch box (may be negative / off-image; pasted clipped)."""

    x: int
    y: int


class StrokeIn(BaseModel):
    sample: Rect = Field(description="sample box, must lie fully inside the image")
    patch: Point = Field(description="patch box top-left corner; same size as the sample box")


class StrokeOut(BaseModel):
    id: int = Field(description="stroke number (笔号); keeps increasing across rounds")
    seq: int = Field(description="global creation ordinal")
    bit: int = Field(description="provenance bit index within its editing round (0..31)")
    round: int = Field(description="editing round the stroke was placed in")
    sealed: bool = Field(description="true once a later seal froze this stroke into the base")
    sample: Rect
    patch: Point
    revoked: bool
    created_at: str


class Coordinate(BaseModel):
    x: int
    y: int


class ReviewInfo(BaseModel):
    count: int = Field(description="number of visible pixels needing review")
    coordinates: list[Coordinate]
    by_revoked_stroke: dict[str, int] = Field(
        description="original revoked stroke id (笔号) -> number of currently visible "
        "pixels tainted by it, including marks carried over from sealed rounds"
    )


class StateResponse(BaseModel):
    width: int
    height: int
    round: int = Field(description="current editing round (0 = never sealed)")
    png_base64: str = Field(description="current composite as a base64-encoded 8-bit grayscale PNG")
    review: ReviewInfo
    strokes: list[StrokeOut]


class ImageInfo(BaseModel):
    width: int
    height: int
    strokes_cleared: int
    markers_cleared: bool = Field(description="whether sealed-in review marks were cleared")
    message: str


class RevokeResult(BaseModel):
    revoked_id: int
    review_count: int = Field(description="visible pixels now flagged for review")
    message: str


class SealResult(BaseModel):
    round: int = Field(description="the editing round that just opened")
    sealed_strokes: int = Field(description="strokes frozen into the new base image")
    marked_pixels: int = Field(
        description="visible pixels carrying review marks into the new base"
    )
    by_revoked_stroke: dict[str, int] = Field(
        description="original revoked stroke id (笔号) -> marked pixels attributed to it"
    )
    message: str
