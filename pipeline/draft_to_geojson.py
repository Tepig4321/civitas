"""Turns an autosaved draft (or a saved map) into a GeoJSON file of its districts. Read-only: it changes no map data.

    python draft_to_geojson.py                       (the default: saved-maps\\civitas-draft-262.json)
    python draft_to_geojson.py civitas-draft-262     (any file name in the saved-maps folder, with or without .json)

The result is written next to the Civitas folder's other files as district-map-<name>.geojson: one feature per district with
properties {"id": n, "district": n}, made by joining that district's block groups. Block-level exceptions (blocks that were
moved separately from their block group) are not part of a draft's block-group assignments and are not included.
"""
import json
import os
import sys

state = "florida"
sys.argv = [sys.argv[0], "--state=" + state] + sys.argv[1:]
args = sys.argv[2:]
name = args[0] if args else "civitas-draft-262"
if name.endswith(".json"):
    name = name[:-5]

import numpy as np
import shapely
import build_all as B

path = os.path.join(B.CIVITAS_DIR, "saved-maps", name + ".json")
with open(path, encoding="utf-8") as f:
    draft = json.load(f)
assign = draft.get("assignments") or {}
if not assign and isinstance(draft, dict):   # a saved-maps file of several maps: take the first one
    first = next(iter(draft.values()), {})
    assign = first.get("assignments") or {}
    print("(file holds several maps; using", next(iter(draft)), ")")
print("%d units assigned, %d districts" % (len(assign), len(set(assign.values()))))
if draft.get("blockOverrides"):
    print("note: %d split units with block exceptions are not included (their whole block group follows its assignment)" % len(draft["blockOverrides"]))

data_dir = os.path.join(B.CIVITAS_DIR, "data", B.STATE_KEY_BG)
with open(os.path.join(data_dir, "geometry", "manifest.json"), encoding="utf-8") as f:
    inv = B._preset_inverse(json.load(f)["projection"])


def to_lonlat(geom):
    return shapely.transform(geom, lambda c: np.column_stack(inv(c[:, 0], c[:, 1])))


by_district = {}
import glob
for fn in sorted(glob.glob(os.path.join(data_dir, "geometry", "precincts-*.json"))):
    with open(fn, encoding="utf-8") as f:
        records = json.load(f)["records"]
    for r in records:
        d = assign.get("%s|%s" % (r["county"], r["precinct"]))
        if d is None:
            continue
        g = B._block_path_to_geom(r.get("d", ""))
        if g.is_empty:
            continue
        by_district.setdefault(int(d), []).append(shapely.make_valid(g))

CLOSE = 0.03        # map units (the map is 1600 wide): gaps this thin between neighbouring block groups are closed
MIN_HOLE = 0.5      # map units squared: holes smaller than this (about 0.15 km2) are slivers, not real enclaves


def tidy(geom):
    """Joins the pieces across hairline gaps and drops tiny holes, so the district is one clean outline."""
    geom = geom.buffer(CLOSE, join_style=2).buffer(-CLOSE, join_style=2)
    polys = []
    for p in ([geom] if geom.geom_type == "Polygon" else list(geom.geoms)):
        if p.geom_type != "Polygon" or p.is_empty:
            continue
        polys.append(shapely.Polygon(p.exterior, [r for r in p.interiors if shapely.Polygon(r).area >= MIN_HOLE]))
    return shapely.union_all(polys) if polys else geom


features = []
for d in sorted(by_district):
    merged = tidy(shapely.union_all(by_district[d]))
    features.append({"type": "Feature", "properties": {"id": d, "district": d},
                     "geometry": shapely.geometry.mapping(to_lonlat(merged))})
    print("district %d: %d block groups" % (d, len(by_district[d])))

out = os.path.join(B.CIVITAS_DIR, "district-map-%s.geojson" % name)
with open(out, "w", encoding="utf-8") as f:
    json.dump({"type": "FeatureCollection", "features": features}, f)
print("wrote", out)
