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
    id: int
    seq: int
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
        description="revoked stroke id -> number of currently visible pixels tainted by it"
    )


class StateResponse(BaseModel):
    width: int
    height: int
    png_base64: str = Field(description="current composite as a base64-encoded 8-bit grayscale PNG")
    review: ReviewInfo
    strokes: list[StrokeOut]


class ImageInfo(BaseModel):
    width: int
    height: int
    strokes_cleared: int
    message: str


class RevokeResult(BaseModel):
    revoked_id: int
    review_count: int = Field(description="visible pixels now flagged for review")
    message: str
