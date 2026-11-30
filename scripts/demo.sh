#!/usr/bin/env bash
# Demo flow, same steps as the /docs walkthrough in README.md:
# seed a photo, paste three strokes (one direct + one indirect copy),
# then revoke the earliest stroke and inspect the review coordinates.
set -euo pipefail

BASE="${1:-http://localhost:8000}"

echo "== 1. seed demo photo (128x128) =="
curl -s -X POST "$BASE/demo/seed" | python3 -m json.tool

echo "== 2. stroke 1: copy dark block (16,16,32x32) -> (64,8) =="
curl -s -X POST "$BASE/strokes" -H 'Content-Type: application/json' -d \
  '{"sample": {"x": 16, "y": 16, "w": 32, "h": 32}, "patch": {"x": 64, "y": 8}}' | python3 -m json.tool

echo "== 3. stroke 2: copy stroke 1's paste (64,8,32x32) -> (64,56) =="
curl -s -X POST "$BASE/strokes" -H 'Content-Type: application/json' -d \
  '{"sample": {"x": 64, "y": 8, "w": 32, "h": 32}, "patch": {"x": 64, "y": 56}}' | python3 -m json.tool

echo "== 4. stroke 3: copy part of stroke 2's paste (64,56,16x16) -> (8,80) =="
curl -s -X POST "$BASE/strokes" -H 'Content-Type: application/json' -d \
  '{"sample": {"x": 64, "y": 56, "w": 16, "h": 16}, "patch": {"x": 8, "y": 80}}' | python3 -m json.tool

echo "== 5. state before revoke: review must be empty =="
curl -s "$BASE/state" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("review:", d["review"]["count"], "| strokes:", [(s["id"], s["revoked"]) for s in d["strokes"]])'

echo "== 6. revoke the earliest stroke (id 1) =="
curl -s -X DELETE "$BASE/strokes/1" | python3 -m json.tool

echo "== 7. state after revoke: review flags stroke 2 (direct) and stroke 3 (indirect) =="
curl -s "$BASE/state" | python3 -c '
import json, sys
d = json.load(sys.stdin)
r = d["review"]
print("review count:", r["count"], "| by revoked stroke:", r["by_revoked_stroke"])
xs = [c["x"] for c in r["coordinates"]]; ys = [c["y"] for c in r["coordinates"]]
print("flagged bbox: x", min(xs), "..", max(xs), " y", min(ys), "..", max(ys))
print("expected: 32*32 + 16*16 =", 32*32 + 16*16, "pixels at (64..95, 56..87) and (8..23, 80..95)")
'
