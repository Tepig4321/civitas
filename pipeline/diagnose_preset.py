"""Finds census blocks whose district in a built preset disagrees with where the block lies on the district map.

Read-only: it changes nothing. Run from the Python folder after a build:

    python diagnose_preset.py house-2027              (whole state, a few minutes)
    python diagnose_preset.py house-2027 12105        (only blocks whose id starts with 12105, i.e. Polk County: much faster)
    python diagnose_preset.py house-2027 12105 121050161001180     (also explain that one block in detail)

For every block it compares the district the preset gave the block (its block-group district, or the exception stored for it)
with the district that holds most of the block's area on the source district map. A mismatch is listed with how much of the
block lies in each district, whether the preset stored an exception for it, and its population / votes. The summary says
which of these two causes you are looking at:
  * "block-group default": the block has no exception, so it just took its block group's district (the block group's
    majority). Those are blocks the preset never examined, or ones that were skipped.
  * "exception disagrees": the preset did store an exception but it is not the district the block mostly lies in.
"""
import gzip
import glob
import json
import os
import sys

sys.argv = [sys.argv[0], "--state=florida"] + sys.argv[1:]   # build_all reads --state= from the command line
args = [a for a in sys.argv[2:]]
preset_id = args[0] if args else "house-2027"
prefix = args[1] if len(args) > 1 else ""
explain = set(args[2:])

import numpy as np
import shapely
from shapely import STRtree
import build_all as B

entry = next((p for p in B.PRESETS if p[0] == preset_id), None)
if entry is None:
    raise SystemExit("no preset %r; choices: %s" % (preset_id, ", ".join(p[0] for p in B.PRESETS)))
ids, geoms = B._preset_districts(entry[1])
ids = np.array(ids)
data_dir = os.path.join(B.CIVITAS_DIR, "data", B.STATE_KEY_BG)
with open(os.path.join(data_dir, "geometry", "manifest.json"), encoding="utf-8") as f:
    fwd = B._preset_forward(json.load(f)["projection"])
mgeoms = [B._preset_to_map(g, fwd) for g in geoms]
mtree = STRtree(mgeoms)
with open(os.path.join(data_dir, "presets", preset_id + ".json"), encoding="utf-8") as f:
    payload = json.load(f)["payload"]
assign, over = payload["assignments"], payload["blockOverrides"]
print("preset %s: %d districts, %d units, %d split units" % (preset_id, len(ids), len(assign), len(over)))


def block_geom(rec):
    return shapely.make_valid(shapely.MultiPolygon([shapely.Polygon(p[0], p[1:]) for p in rec["p"] if len(p[0]) >= 4]))


bad, total, kinds = [], 0, {"block-group default": 0, "exception disagrees": 0}
for fn in sorted(glob.glob(os.path.join(data_dir, B.BLOCK_DIR_NAME, "atoms-*.json.gz"))):
    with gzip.open(fn, "rt", encoding="utf-8") as f:
        parents = json.load(f)["parents"]
    for key, recs in parents.items():
        if key not in assign:
            continue
        for r in recs:
            if prefix and not str(r["id"]).startswith(prefix):
                continue
            total += 1
            given = over.get(key, {}).get(r["id"], assign[key])
            blk = block_geom(r)
            if blk.is_empty:
                continue
            areas = {}
            for g in mtree.query(blk, predicate="intersects"):
                a = blk.intersection(mgeoms[g]).area
                if a > 0:
                    areas[int(ids[g])] = areas.get(int(ids[g]), 0.0) + a
            if not areas:
                continue
            best = max(areas, key=areas.get)
            share = areas.get(given, 0.0) / blk.area if blk.area else 1.0
            if r["id"] in explain:
                print("\nBLOCK %s in %s: given district %s (%s), block-group district %s, people %s, votes %s, area shares %s" % (
                    r["id"], key, given, "exception" if r["id"] in over.get(key, {}) else "default", assign[key], r["w"], r["v"],
                    {d: round(a / blk.area, 3) for d, a in sorted(areas.items())}))
            if given != best and share < 0.5:
                kind = "exception disagrees" if r["id"] in over.get(key, {}) else "block-group default"
                kinds[kind] += 1
                bad.append((blk.area, r["id"], key, given, best, share, r["w"], r["v"], kind))
print("\n%d blocks checked, %d sit mostly outside the district they were given: %s" % (total, len(bad), kinds))
bad.sort(reverse=True)
print("largest 40 (block id, unit, given -> district it mostly lies in, share of the block inside the given district, people, votes, kind):")
for area, bid, key, given, best, share, w, v, kind in bad[:40]:
    print("  %s  %s  %s -> %s  %.0f%%  people %s votes %s  [%s]" % (bid, key, given, best, share * 100, w, v, kind))
