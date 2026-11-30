#!/usr/bin/env bash
# Demo flow, same steps as the /docs walkthrough in README.md:
# seed a photo, paste three strokes (one direct + one indirect copy),
# revoke the earliest stroke, then SEAL the sheet and show how review
# marks transfer with sampling and reappear when a cover stroke is revoked.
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
curl -s "$BASE/state" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("round:", d["round"], "| review:", d["review"]["count"], "| strokes:", [(s["id"], s["revoked"]) for s in d["strokes"]])'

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

echo "== 8. seal: current sheet becomes the next round's base =="
curl -s -X POST "$BASE/seal" | python3 -m json.tool

echo "== 9. after seal: old strokes are sealed, marks kept under stroke 1 =="
curl -s "$BASE/state" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("round:", d["round"], "| review:", d["review"]["count"], "| by stroke:", d["review"]["by_revoked_stroke"])
print("strokes:", [(s["id"], s["round"], s["sealed"], s["revoked"]) for s in d["strokes"]])
'

echo "== 10. old stroke can no longer be revoked (expect 409) =="
curl -s -o /dev/null -w "DELETE /strokes/1 -> HTTP %{http_code}\n" -X DELETE "$BASE/strokes/1"

echo "== 11. stroke 4 (round 1): sample a MARKED region (64,56,16x16) -> (8,96); marks transfer =="
curl -s -X POST "$BASE/strokes" -H 'Content-Type: application/json' -d \
  '{"sample": {"x": 64, "y": 56, "w": 16, "h": 16}, "patch": {"x": 8, "y": 96}}' | python3 -m json.tool
curl -s "$BASE/state" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("review:", d["review"]["count"], "| by stroke:", d["review"]["by_revoked_stroke"], "(1280 sealed marks + 256 transferred)")
'

echo "== 12. stroke 5 (round 1): CLEAN sample (0,0,16x16) pasted over marks at (64,56); marks temporarily uncounted =="
curl -s -X POST "$BASE/strokes" -H 'Content-Type: application/json' -d \
  '{"sample": {"x": 0, "y": 0, "w": 16, "h": 16}, "patch": {"x": 64, "y": 56}}' | python3 -m json.tool
curl -s "$BASE/state" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("review:", d["review"]["count"], "| by stroke:", d["review"]["by_revoked_stroke"], "(covered 256 marks not counted)")
'

echo "== 13. revoke the covering stroke 5: covered marks are counted again =="
curl -s -X DELETE "$BASE/strokes/5" | python3 -m json.tool
curl -s "$BASE/state" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("review:", d["review"]["count"], "| by stroke:", d["review"]["by_revoked_stroke"], "(back to 1536)")
'
