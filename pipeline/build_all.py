import concurrent.futures
import csv
import glob
import gzip
import hashlib
import json
import math
import os
import sys
import time

import numpy as np
import shapely
from shapely import STRtree

from shapely.geometry import mapping, shape
from shapely.geometry.polygon import orient

# The state module to build: california (the default), or alaska / arizona / colorado / florida / georgia / idaho / montana / nevada / new_mexico / oregon / south_carolina / south_dakota / utah / washington / wyoming with `python build_all.py --state=oregon`
# (or the CIVITAS_STATE environment variable). Everything it defines is used as if it were written here.
import importlib
import types
_requested_state = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--state=")),
                        os.environ.get("CIVITAS_STATE", "colorado"))
# `--state=all` (or CIVITAS_STATE=all) builds every state in turn, each in its own run of this script with the other
# arguments (such as --force) passed along; the page written by the last run lists every state whose data exists.
if _requested_state.lower() == "all":
    import subprocess
    _all_states = ["alaska", "arizona", "california", "colorado", "florida", "georgia", "idaho", "montana", "nevada", "new_mexico", "oregon", "south_carolina", "south_dakota", "utah", "washington", "wyoming"]   # keep in step with STATE_MODULES below
    _rest = [a for a in sys.argv[1:] if not a.startswith("--state=")]
    for _name in _all_states:
        print(f"===== building {_name} =====", flush=True)
        _code = subprocess.call([sys.executable, os.path.abspath(__file__), f"--state={_name}"] + _rest)
        if _code:
            raise SystemExit(f"the {_name} build failed (exit code {_code}); stopped before the remaining states")
    raise SystemExit(0)
STATE_FILES = {"alaska": "AlaskaMain", "arizona": "ArizonaMain", "california": "CaliforniaMain", "colorado": "ColoradoMain", "florida": "FloridaMain", "georgia": "GeorgiaMain", "idaho": "IdahoMain", "montana": "MontanaMain", "nevada": "NevadaMain", "new_mexico": "NewMexicoMain", "oregon": "OregonMain", "south_carolina": "SouthCarolinaMain", "south_dakota": "SouthDakotaMain", "utah": "UtahMain", "washington": "WashingtonMain", "wyoming": "WyomingMain"}   # states whose module is written in the new standard-format style: <State>Main.py reads the files <State>Data.py wrote
_state_mod = importlib.import_module(STATE_FILES.get(_requested_state, _requested_state))
globals().update({k: v for k, v in vars(_state_mod).items() if not k.startswith("_")})
from civitas_common import *
add_house_third_columns(RACES, RACE_META)   # a third column in each year's combined U.S. House race that has a main independent or third-party candidate

POP_TOTALS = {}
FORCE_REBUILD = False
HTML_OUT_PATH = os.path.join(CIVITAS_DIR, "ElectionCordCivitas.html")
# Every state in the page. A build rebuilds the data of one state (--state=), the page always lists every state whose data exists.
STATE_MODULES = ["AlaskaMain", "ArizonaMain", "CaliforniaMain", "ColoradoMain", "FloridaMain", "GeorgiaMain", "IdahoMain", "MontanaMain", "NevadaMain", "NewMexicoMain", "OregonMain", "SouthCarolinaMain", "SouthDakotaMain", "UtahMain", "WashingtonMain", "WyomingMain"]
PRESET_SNAP_DEG = 3e-4
PRESET_GAP_DEG = 3e-3   # how far (about 300 m) a block that no district covers may be from the district it is given
PROJECTION = {}

TARGET_W = 1600
TOLERANCE = 0.000001
GRID_UNIT = 0.01
COVERAGE_TOLERANCE = 0.02


# ============================================================================
# Shape helpers
# Turns shapes into paths and snaps, simplifies and projects them.
# ============================================================================
def slugify(name):
    return name.lower().replace(" ", "-")


def ring_to_path(coords, project):
    parts = []
    last = None
    for lon, lat in coords:
        x, y = project(lon, lat)
        p = f"{x:.2f},{y:.2f}"
        if p != last:
            parts.append(p)
            last = p
    if len(parts) > 1 and parts[0] != parts[-1]:
        parts.append(parts[0])
    return "M " + " ".join(parts) + " Z"


SLIVER_RING_AREA = 0.02


def ring_is_sliver(coords, project):
    """True for a degenerate ring (a spike or hairline left by snapping/simplifying). It encloses no visible
    area, but the precinct border stroke draws it as a stray line that belongs to nothing."""
    pts = [project(lon, lat) for lon, lat in coords]
    area = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        area += x0 * y1 - x1 * y0
    return abs(area) / 2 < SLIVER_RING_AREA


def _orient_for_path(geom):
    """Exterior rings one way (negative signed area, as most shapes already are) and holes the other. The page fills a
    shape with the canvas's non-zero rule, which decides what is a hole from the rings' directions alone: a hole that
    happens to run the same way as its outer ring (it comes out of the snap / simplify steps that way for some shapes,
    e.g. block group 040210023001 around its two enclave neighbours) is filled in instead, and the units inside it end up
    covered by it and drawn with a stray outline."""
    try:
        if geom.geom_type == "Polygon":
            return orient(geom, sign=-1.0)
        if geom.geom_type == "MultiPolygon":
            return shapely.MultiPolygon([orient(p, sign=-1.0) for p in geom.geoms])
    except (shapely.errors.GEOSException, ValueError):
        pass
    return geom


def geom_to_path(geom, project):
    geom = _orient_for_path(geom)
    gj = mapping(geom)
    parts = []
    if gj["type"] == "Polygon":
        rings = gj["coordinates"]
        kept = [r for r in rings if not ring_is_sliver(r, project)] or rings
        for ring in kept:
            parts.append(ring_to_path(ring, project))
    elif gj["type"] == "MultiPolygon":
        rings = [ring for poly in gj["coordinates"] for ring in poly]
        kept = [r for r in rings if not ring_is_sliver(r, project)] or rings
        for ring in kept:
            parts.append(ring_to_path(ring, project))
    elif gj["type"] == "GeometryCollection":
        for sub in geom.geoms:
            sub_path = geom_to_path(sub, project)
            if sub_path:
                parts.append(sub_path)
    return " ".join(parts)


def _in_chunks(fn, geoms, chunk=500):
    """fn(chunk of geoms) -> (array of results, extra) for each slice of `geoms`, on a thread pool (GEOS releases the GIL).
    Returns the results joined in order and the list of `extra` values. Only for work that treats every shape on its own."""
    geoms = np.asarray(geoms, dtype=object)
    starts = list(range(0, len(geoms), chunk))
    out = np.empty(len(geoms), dtype=object)
    extras = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(os.cpu_count() or 1, 8))) as pool:
        for lo, (part, extra) in zip(starts, pool.map(lambda lo: fn(geoms[lo:lo + chunk]), starts)):
            out[lo:lo + len(part)] = part
            extras.append(extra)
    return out, extras


def snap_to_grid(geoms):
    """Snap every vertex to the GRID_UNIT grid. Each slice of shapes is tried vectorized first; if GEOS rejects any
    shape in it ("unable to assign free hole to a shell" and similar), that slice is redone shape by shape, retrying a
    failing shape after make_valid and finally with pointwise snapping (no topology repair, so it can't throw)."""
    def snap_slice(part):
        try:
            return shapely.set_precision(part, GRID_UNIT), (0, 0, 0, 0)
        except shapely.errors.GEOSException:
            pass
        out = np.empty(len(part), dtype=object)
        repaired = pointwise = kept = 0
        for i, g in enumerate(part):
            try:
                out[i] = shapely.set_precision(g, GRID_UNIT)
                continue
            except shapely.errors.GEOSException:
                pass
            try:
                out[i] = shapely.set_precision(shapely.make_valid(g), GRID_UNIT)
                repaired += 1
                continue
            except shapely.errors.GEOSException:
                pass
            try:
                out[i] = shapely.set_precision(g, GRID_UNIT, mode="pointwise")
                pointwise += 1
            except (shapely.errors.GEOSException, ValueError):
                out[i] = g
                kept += 1
        return out, (1, repaired, pointwise, kept)

    out, stats = _in_chunks(snap_slice, geoms)
    failed, repaired, pointwise, kept = (sum(s[k] for s in stats) for k in range(4))
    if failed:
        print(f"snap to grid: vectorized snap failed in {failed} slices; {repaired} shapes needed make_valid, "
              f"{pointwise} snapped pointwise, {kept} left unsnapped")
    return out


def simplify_as_coverage(geoms):
    """Simplify projected, grid-snapped polygons so neighbors keep identical shared borders.

    shapely.coverage_simplify treats the shapes as a coverage: an edge two shapes share is simplified once
    and used by both, so simplification can't open gaps or overlaps between them (simplifying each shape
    on its own can). Shapes the coverage check flags (overlapping or non-matching edges) and any
    non-polygon results are simplified individually instead."""
    geoms = np.asarray(geoms, dtype=object)
    out = np.empty(len(geoms), dtype=object)
    try:
        tid = shapely.get_type_id(geoms)
        use = (tid == 3) | (tid == 6)
        bad = np.zeros(len(geoms), dtype=bool)
        if use.any():
            inv = shapely.coverage_invalid_edges(geoms[use])
            bad_sub = np.array([g is not None and not g.is_empty for g in inv], dtype=bool)
            bad[np.flatnonzero(use)[bad_sub]] = True
        good = use & ~bad
        if good.any():
            out[good] = shapely.coverage_simplify(geoms[good], COVERAGE_TOLERANCE)
        rest = ~good
        if rest.any():
            out[rest] = _in_chunks(lambda part: (shapely.simplify(part, COVERAGE_TOLERANCE, preserve_topology=True), None), geoms[rest])[0]
        print(f"coverage simplify: {int(good.sum())} shapes as a coverage, "
              f"{int(bad.sum())} flagged as overlapping/non-matching, {int((~use).sum())} non-polygon")
    except (AttributeError, shapely.errors.GEOSException) as err:
        print(f"coverage simplify unavailable ({err!r}); simplifying each shape on its own")
        out = shapely.simplify(geoms, COVERAGE_TOLERANCE, preserve_topology=True)
    return out


def albers_raw(lon, lat):
    """Spherical Albers equal-area conic on the unit sphere (lon/lat in degrees; numpy arrays or scalars).

    The page re-implements this exact formula in JavaScript (makeProjection), using the parameters written to
    geometry/manifest.json, so the background map lines up with the shapes. Keep the two in step."""
    p = STATE_PROJECTION
    phi1, phi2, phi0 = (np.radians(p[k]) for k in ("lat1", "lat2", "lat0"))
    n = (np.sin(phi1) + np.sin(phi2)) / 2
    c = np.cos(phi1) ** 2 + 2 * n * np.sin(phi1)
    rho0 = np.sqrt(c - 2 * n * np.sin(phi0)) / n
    rho = np.sqrt(c - 2 * n * np.sin(np.radians(lat))) / n
    theta = n * (np.radians(lon) - np.radians(p["lon0"]))
    return rho * np.sin(theta), rho0 - rho * np.cos(theta)


GAP_HOLE_WIDTH_KM = 0.75   # an enclosed gap between units thinner than this on average (2 * area / perimeter) is filled
GAP_EDGE_CLOSE_KM = 0.1    # notches in the map's outer edge narrower than twice this are filled (the county outlines do the same)
OVERLAP_MAX_SHARE = 0.5    # an overlap covering more than this share of the smaller unit is left alone (not a seam)


def _polygonal(g):
    """The polygon part of a geometry (make_valid and set operations can hand back collections with stray lines or
    points), or None when there is none."""
    if g is None or g.is_empty:
        return None
    if g.geom_type in ("Polygon", "MultiPolygon"):
        return g
    polys = [p for p in shapely.get_parts(g) if p.geom_type in ("Polygon", "MultiPolygon") and not p.is_empty]
    if not polys:
        return None
    return shapely.union_all(polys) if len(polys) > 1 else polys[0]


def _mean_width(g):
    length = g.length
    return 2 * g.area / length if length > 0 else 0.0


def heal_coverage(geoms, counties, km):
    """Close the gaps and trim the overlaps between neighbouring units (projected map coordinates; `km` is one
    kilometre in map units), so the units tile the map the way the page needs them to.

    Neighbouring units whose edges come from different sources (one county's own precinct file next to another county's
    RDH or Census shapes, say) rarely trace the same line: the two lines cross back and forth, leaving thin gaps on one
    side and overlaps on the other. Each gap is a hole in the district outline, so the dark map shows through it as a
    dashed line, and the overlapping units fail the coverage check and get simplified on their own, which opens hairline
    gaps of their own. Here:
      * an overlap (less than OVERLAP_MAX_SHARE of the smaller unit) is cut out of one of the two units;
      * a thin gap enclosed by units (mean width up to GAP_HOLE_WIDTH_KM), or a notch in the outer edge narrower than
        2 * GAP_EDGE_CLOSE_KM, is given to the units beside it.
    Across a county line one county keeps its own line wherever the two disagree (the earlier one by name): it keeps the
    overlaps and the other county is given the gaps, so the seam follows a single source instead of zig-zagging between
    two. Within a county an overlap goes to the smaller unit. A gap is split between the units on its side by distance."""
    geoms = np.array(geoms, dtype=object)
    n = len(geoms)
    ok = np.array([g is not None and not g.is_empty and g.geom_type in ("Polygon", "MultiPolygon") for g in geoms], dtype=bool)
    idx = np.flatnonzero(ok)
    if len(idx) < 2:
        return geoms
    for i in idx[~shapely.is_valid(geoms[idx])]:
        try:
            fixed = _polygonal(shapely.make_valid(geoms[i]))
        except shapely.errors.GEOSException:
            fixed = None
        if fixed is not None:
            geoms[i] = fixed
    rank = {c: k for k, c in enumerate(sorted(set(counties)))}
    area = np.zeros(n)
    area[idx] = shapely.area(geoms[idx])
    tiny = GRID_UNIT ** 2

    # Overlaps.
    trimmed = 0
    changed = set()
    tree = STRtree(geoms[idx])
    qa, qb = tree.query(geoms[idx], predicate="overlaps")
    keep = qa < qb
    pa, pb = idx[qa[keep]], idx[qb[keep]]
    if len(pa):
        try:
            inter = shapely.intersection(geoms[pa], geoms[pb])
        except shapely.errors.GEOSException:
            inter = np.empty(len(pa), dtype=object)
            for k, (a, b) in enumerate(zip(pa, pb)):
                try:
                    inter[k] = geoms[a].intersection(geoms[b])
                except shapely.errors.GEOSException:
                    inter[k] = None
        cuts = {}
        for a, b, g in zip(pa, pb, inter):
            g = _polygonal(g)
            if g is None or g.area <= tiny or _mean_width(g) < GRID_UNIT:
                continue   # too fine to see: the grid snap takes care of it
            if g.area > OVERLAP_MAX_SHARE * min(area[a], area[b]):
                continue
            ca, cb = counties[a], counties[b]
            if ca != cb:
                loser = a if rank[ca] > rank[cb] else b
            else:
                loser = a if area[a] >= area[b] else b
            cuts.setdefault(loser, []).append(g)
        for i, parts in cuts.items():
            try:
                g = _polygonal(shapely.difference(geoms[i], shapely.union_all(parts)))
            except shapely.errors.GEOSException:
                g = None
            if g is not None and g.area > 0.5 * area[i]:
                geoms[i] = g
                area[i] = g.area
                trimmed += len(parts)
                changed.add(i)

    # Gaps.
    filled = 0
    try:
        whole = shapely.union_all(geoms[idx])
        solid = shapely.union_all([shapely.Polygon(p.exterior) for p in shapely.get_parts(whole)
                                   if p.geom_type == "Polygon" and not p.is_empty])
        hole_w = GAP_HOLE_WIDTH_KM * km
        gaps = [g for g in shapely.get_parts(shapely.difference(solid, whole))
                if g.geom_type == "Polygon" and g.area > tiny and _mean_width(g) <= hole_w]
        edge = GAP_EDGE_CLOSE_KM * km
        closed = solid.buffer(edge, join_style="mitre").buffer(-edge, join_style="mitre")
        gaps += [g for g in shapely.get_parts(shapely.difference(closed, solid))
                 if g.geom_type == "Polygon" and g.area > tiny]
    except shapely.errors.GEOSException as err:
        print(f"heal coverage: gaps left as they are ({err})")
        gaps = []
    if gaps:
        tree = STRtree(geoms[idx])
        eps = GRID_UNIT * 0.5
        adds = {}
        for gap in gaps:
            try:
                probe = gap.buffer(eps)
                cand = idx[tree.query(probe, predicate="intersects")]
                if not len(cand):
                    continue
                shared = shapely.length(shapely.intersection(shapely.boundary(geoms[cand]), probe))
                if not shared.sum() > 0:
                    shared = np.ones(len(cand))
                by_county = {}
                for i, s in zip(cand, shared):
                    by_county[counties[i]] = by_county.get(counties[i], 0.0) + s
                main = [c for c, s in by_county.items() if s >= 0.1 * shared.sum()] or list(by_county)
                side = max(main, key=lambda c: rank[c])
                mine = sorted(((s, i) for i, s in zip(cand, shared) if counties[i] == side), key=lambda t: (-t[0], t[1]))
                mine = [i for _, i in mine]
                x0, y0, x1, y1 = gap.bounds
                reach = min(max(3 * _mean_width(gap), 4 * eps), 2 * hole_w)
                if len(mine) == 1 or max(x1 - x0, y1 - y0) <= reach:
                    adds.setdefault(mine[0], []).append(gap)
                    filled += 1
                    continue
                rest = gap
                for i in mine:
                    if rest is None:
                        break
                    rx0, ry0, rx1, ry1 = rest.bounds
                    local = shapely.clip_by_rect(geoms[i], rx0 - reach, ry0 - reach, rx1 + reach, ry1 + reach)
                    if local.is_empty:
                        continue
                    part = _polygonal(rest.intersection(local.buffer(reach, quad_segs=4)))
                    if part is None:
                        continue
                    adds.setdefault(i, []).append(part)
                    rest = _polygonal(rest.difference(part))
                if rest is not None:
                    near = geoms[np.array(mine)]
                    for piece in shapely.get_parts(rest):
                        if piece.geom_type == "Polygon" and piece.area > 0:
                            adds.setdefault(mine[int(np.argmin(shapely.distance(near, piece)))], []).append(piece)
                filled += 1
            except shapely.errors.GEOSException:
                continue
        for i, parts in adds.items():
            try:
                g = _polygonal(shapely.union_all([geoms[i]] + parts))
            except shapely.errors.GEOSException:
                g = None
            if g is not None:
                geoms[i] = g
                changed.add(i)
    # A trimmed or filled edge has new corners where the two units' lines crossed; the neighbour on the other side has
    # those points in the middle of a segment. Give the neighbour the same corners, or the coverage check still finds the
    # shared edge non-matching and simplifies the two units apart.
    if changed:
        tree = STRtree(geoms[idx])
        tol = GRID_UNIT * 0.01
        for i in sorted(changed):
            for j in idx[tree.query(geoms[i], predicate="intersects")]:
                if j == i:
                    continue
                try:
                    snapped = shapely.snap(geoms[j], geoms[i], tol)
                except shapely.errors.GEOSException:
                    continue
                if snapped.is_valid and not snapped.is_empty and abs(snapped.area - geoms[j].area) <= 1e-6 * max(geoms[j].area, 1.0):
                    geoms[j] = snapped
    if trimmed or filled:
        print(f"heal coverage: {trimmed} overlaps trimmed, {filled} gaps filled between units")
    return geoms


def merge_county_shapes(by_county, close_by):
    """One outline per county from the shapes of its units ({county: [geometries]}), so county lines follow the map's edges.

    Only a county's outer boundary is kept, never the rings around gaps inside it (land with no precinct, such as a
    military base, or seams between units), so the lines drawn are county borders and nothing else. Gaps narrower than
    2 * close_by are closed first. A piece of a county lying wholly inside another county's outline is dropped as stray."""
    parts = {}
    for county, geoms in by_county.items():
        merged = shapely.union_all(geoms)
        if close_by > 0:
            # Only the gaps themselves are added: the closing (grow, then shrink back) is taken with mitred corners, and just
            # the pieces it fills in are joined to the county. A plain round closing rounded off every inward corner and moved
            # the whole outline by float noise, so county lines strayed from the unit edges (and from the neighbouring county's
            # copy of the same edge) and gained arcs of extra points.
            try:
                closed = merged.buffer(close_by, join_style="mitre").buffer(-close_by, join_style="mitre")
                gaps = [g for g in shapely.get_parts(shapely.difference(closed, merged))
                        if g.geom_type == "Polygon" and g.area > GRID_UNIT ** 2]
                if gaps:
                    merged = shapely.union_all([merged] + gaps)
            except shapely.errors.GEOSException:
                pass
        parts[county] = [shapely.Polygon(p.exterior) for p in shapely.get_parts(merged) if p.geom_type == "Polygon"
                         and not p.is_empty]
    whole = {county: shapely.union_all(polys) for county, polys in parts.items() if polys}
    for geom in whole.values():
        shapely.prepare(geom)
    out = {}
    for county, polys in parts.items():
        keep = [p for p in polys
                if not any(other != county and whole[other].contains(p.representative_point()) for other in whole)]
        out[county] = shapely.union_all(keep or polys)
    return out


def _with_county_enclaves(merge):
    """merge_county_shapes drops a piece of a county that lies wholly inside another county's outline as stray. A real enclave is a county
    border too (Arapahoe County's pieces inside Denver): a state module lists those as COUNTY_ENCLAVES = (("Arapahoe", "Denver"), ...)
    (the county, the county around it) and those pieces are put back, so the line around them is drawn. It is wrapped around the function
    instead of written into it because the build fingerprint hashes merge_county_shapes's source (functools.wraps keeps
    inspect.getsource looking at the original), so no other state's data goes stale. A state without COUNTY_ENCLAVES is unchanged."""
    import functools

    @functools.wraps(merge)
    def wrapper(by_county, close_by):
        out = merge(by_county, close_by)
        for county, host in globals().get("COUNTY_ENCLAVES", ()):
            if county not in out or host not in out or not by_county.get(county):
                continue
            pieces = [shapely.Polygon(p.exterior) for p in shapely.get_parts(shapely.union_all(by_county[county]))
                      if p.geom_type == "Polygon" and not p.is_empty and p.area > GRID_UNIT ** 2]
            inside = [p for p in pieces if out[host].contains(p.representative_point())]
            if inside:
                print(f"county borders: {len(inside)} piece(s) of {county} inside {host} kept as enclaves")
                out[county] = shapely.union_all([out[county], *inside])
        return out
    return wrapper


merge_county_shapes = _with_county_enclaves(merge_county_shapes)


# ============================================================================
# Map geometry and borders
# Builds the unit shapes and the county and city borders.
# ============================================================================
def build_geometry(records):
    source = np.array([r["geom"] for r in records], dtype=object)

    def to_raw(coords):
        x, y = albers_raw(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    raw = shapely.transform(source, to_raw)
    xmin, ymin, xmax, ymax = (float(v) for v in shapely.total_bounds(raw))
    scale = TARGET_W / (xmax - xmin)
    target_h = (ymax - ymin) * scale

    def project(lon, lat):
        x, y = albers_raw(lon, lat)
        return float((x - xmin) * scale), float((ymax - y) * scale)

    PROJECTION["project"] = project
    PROJECTION["params"] = dict({"kind": "albers"}, **STATE_PROJECTION, xmin=xmin, ymax=ymax, scale=scale)

    def to_xy(coords):
        xy = np.empty_like(coords, dtype=float)
        xy[:, 0] = (coords[:, 0] - xmin) * scale
        xy[:, 1] = (ymax - coords[:, 1]) * scale
        return xy

    projected = shapely.transform(raw, to_xy)
    # Units from different sources rarely share an edge exactly: close the gaps (each one showed the dark map through the
    # district fill as a stray dashed line) and trim the overlaps before snapping, so the coverage simplify can treat them
    # all as one coverage.
    projected = heal_coverage(projected, [r["county"] for r in records], scale / 6371.0088)
    snapped = snap_to_grid(projected)
    snapped = np.where(shapely.is_empty(snapped), projected, snapped)
    final = simplify_as_coverage(snapped)
    final = np.where(shapely.is_empty(final), snapped, final)

    # County outlines are the merged shapes of each county's own units, so they follow the very same edges the map draws.
    by_county = {}
    for r, g in zip(records, final):
        by_county.setdefault(r["county"], []).append(g)
    PROJECTION["county_geoms"] = merge_county_shapes(by_county, 0.1 * scale / 6371.0088)   # gaps up to ~200 m are closed
    # The city outlines (for the city borders) and which city each unit is in (for Color By City).
    PROJECTION["cities"] = city_map_shapes()
    unit_city = assign_cities(final)
    print("units in a city: %d of %d" % (sum(1 for c in unit_city if c), len(unit_city)))

    out_records = []
    total_path_chars = 0
    identity = lambda x, y: (x, y)
    for r, g, city in zip(records, final, unit_city):
        d = geom_to_path(g, identity)
        total_path_chars += len(d)

        bx0, by0, bx1, by1 = g.bounds

        out_records.append(
            {
                "precinct": r["precinct"],
                "county": r["county"],
                "city": city,
                "totreg": int(r["totreg"]),
                **{field: int(round(r.get(field, 0))) for field in list(POP_FIELDS.values()) + list(ETH_VARS) + EDU_FIELDS + AGE_FIELDS + ORIGIN_FIELDS + LANG_FIELDS + INC_FIELDS + HOUSING_FIELDS + DEMO20_FIELDS},
                "d": d,
                "bbox": [bx0, by0, bx1, by1],
            }
        )

    print("geometry:", len(out_records), "precincts,",
          "%.1fMB" % (total_path_chars / 1e6), "of path data,",
          "viewbox %sx%.0f" % (TARGET_W, target_h))
    return out_records, TARGET_W, target_h


def build_county_borders():
    """One outline per county, taken from build_geometry's merged county shapes (already in map coordinates), so the
    county lines match the precinct / block group edges exactly."""
    identity = lambda x, y: (x, y)
    out = [{"id": county, "name": county, "d": geom_to_path(geom, identity)}
           for county, geom in sorted(PROJECTION["county_geoms"].items())]
    print("county borders:", len(out), "counties")
    return out


def border_line_paths(geoms):
    """The edges of a set of outlines (map coordinates) as SVG path strings of lines, every edge exactly once.

    The page used to stroke each outline whole, so a border two counties (or cities) share was drawn twice: darker than
    the state's outer edge with the GPU lines (the copies' alpha stacks), and doubled or blurred wherever the two copies
    differed by a hair. Here the outlines' rings (the sliver rings geom_to_path leaves out are left out too) are noded and
    dissolved on the GRID_UNIT grid the shapes are snapped to, then joined into the longest runs between junctions. That is
    also about half the line segments to draw. A run that closes on itself (an island county) ends where it starts."""
    identity = lambda x, y: (x, y)
    rings = []
    for g in geoms:
        if g is None or g.is_empty:
            continue
        mine = [r for p in shapely.get_parts(g) if p.geom_type == "Polygon" for r in [p.exterior, *p.interiors]]
        kept = [r for r in mine if not ring_is_sliver(r.coords, identity)] or mine
        rings.extend(shapely.LineString(r.coords) for r in kept if len(r.coords) >= 2)
    if not rings:
        return []
    try:
        net = shapely.union_all(rings, grid_size=GRID_UNIT)
    except shapely.errors.GEOSException:
        try:
            net = shapely.union_all(rings)
        except shapely.errors.GEOSException:
            return []
    lines = [p for p in shapely.get_parts(shapely.line_merge(net)) if p.geom_type == "LineString" and not p.is_empty]
    out = []
    for line in lines:
        pts, last = [], None
        for x, y in line.coords:
            p = f"{x:.2f},{y:.2f}"
            if p != last:
                pts.append(p)
                last = p
        if len(pts) >= 2:
            out.append("M " + " ".join(pts) + (" Z" if len(pts) > 3 and pts[0] == pts[-1] else ""))
    return out


# load_city_shapes() lives in the state module (it names the state's TIGER places file and the CRS its pieces are measured in).


def city_map_shapes():
    """The city boundaries in the same map coordinates as the units: [(name, geometry)]. Neighbouring cities are
    simplified together as a coverage, so a shared edge stays one line. Needs the projection set by build_geometry."""
    cities = load_city_shapes()
    if not cities:
        return []
    p = PROJECTION["params"]

    def to_xy(coords):
        x, y = albers_raw(coords[:, 0], coords[:, 1])
        return np.column_stack([(x - p["xmin"]) * p["scale"], (p["ymax"] - y) * p["scale"]])

    geoms = np.array([g for _, g in cities], dtype=object)
    projected = shapely.transform(geoms, to_xy)
    snapped = snap_to_grid(projected)
    snapped = np.where(shapely.is_empty(snapped), projected, snapped)
    final = simplify_as_coverage(snapped)
    final = np.where(shapely.is_empty(final), snapped, final)
    out = [(name, g) for (name, _), g in zip(cities, final)]
    # A census-designated place that shares its name with a city (or with another place) is named with its county.
    if any(isinstance(n, CdpName) for n, _ in out) and PROJECTION.get("county_geoms"):
        counties = list(PROJECTION["county_geoms"].items())
        tree = STRtree(np.array([g for _, g in counties], dtype=object))
        used = {str(n) for n, _ in out if not isinstance(n, CdpName)}
        renamed = []
        for name, g in out:
            if isinstance(name, CdpName):
                best, best_area = None, 0.0
                for i in tree.query(g, predicate="intersects"):
                    try:
                        a = g.intersection(counties[i][1]).area
                    except shapely.errors.GEOSException:
                        a = 0.0
                    if a > best_area:
                        best, best_area = counties[i][0], a
                new = "%s (%s County)" % (name, best) if best else str(name)
                base, n = new, 2
                while new in used:   # two same-named places in one county
                    new = "%s %d" % (base, n)
                    n += 1
                used.add(new)
                CDP_NAMES.add(new)
                name = new
            renamed.append((name, g))
        out = renamed
    return out


def assign_cities(unit_geoms):
    """The city each unit (a map shape) belongs to, as a list of names ('' when it is not in a city): the city covering
    at least half of the unit's area (the one covering most, where it touches several). A city that covers half of no unit
    (a small town inside a large rural precinct) is still given the free unit it overlaps most, so it exists as a city."""
    out = [""] * len(unit_geoms)
    cities = PROJECTION.get("cities") or []
    if not cities:
        return out
    unit_geoms = np.asarray(unit_geoms, dtype=object)
    city_geoms = np.array([g for _, g in cities], dtype=object)
    tree = STRtree(city_geoms)
    ui, ci = tree.query(unit_geoms, predicate="intersects")
    if not len(ui):
        return out
    try:
        inter = shapely.area(shapely.intersection(unit_geoms[ui], city_geoms[ci]))
    except shapely.errors.GEOSException:
        inter = np.zeros(len(ui))
        for k, (u, c) in enumerate(zip(ui, ci)):
            try:
                inter[k] = unit_geoms[u].intersection(city_geoms[c]).area
            except shapely.errors.GEOSException:
                inter[k] = 0.0
    area = shapely.area(unit_geoms)
    best = {}
    for u, c, a in zip(ui, ci, inter):
        if a > best.get(u, (0.0, -1))[0]:
            best[u] = (a, c)
    for u, (a, c) in best.items():
        if area[u] > 0 and a / area[u] >= 0.5:
            out[u] = cities[c][0]
    placed = set(out)
    for k in np.argsort(-inter):
        u, c = ui[k], ci[k]
        name = cities[c][0]
        if inter[k] > 0 and name not in placed and not out[u]:
            out[u] = name
            placed.add(name)
    return out


def build_city_borders():
    """One outline per city (path data in map coordinates), from the city shapes build_geometry worked out."""
    identity = lambda x, y: (x, y)
    out = []
    for name, g in PROJECTION.get("cities") or []:
        d = geom_to_path(g, identity)
        if d:
            out.append({"id": name, "name": name, "d": d, **({"cdp": True} if name in CDP_NAMES else {})})
    print("city borders:", len(out), "cities")
    return out


_GEO_ALWAYS_KEEP = ("precinct", "county", "totreg", "d", "bbox")


# ============================================================================
# Writing data files
# Writes the geometry, race and index files the page loads.
# ============================================================================
def _compact_geo_record(rec):
    """A geometry record as small as it can be while the page reads it the same way: fields that are zero (or an empty
    city) are left out, since the page reads every one of them as `g.field || 0`, and the bounding box is rounded
    outward to 2 decimals (the path itself is only written to 2). A smaller file is less to download, parse and hold,
    which is most of the time spent loading the precinct / block group layer."""
    out = {}
    for k, v in rec.items():
        if k in _GEO_ALWAYS_KEEP or (v != 0 and v != "" and v is not None):
            out[k] = v
    bx0, by0, bx1, by1 = rec["bbox"]
    out["bbox"] = [math.floor(bx0 * 100) / 100, math.floor(by0 * 100) / 100,
                   math.ceil(bx1 * 100) / 100, math.ceil(by1 * 100) / 100]
    return out


def write_data(records, geo_records, W, H, state_key):
    data_dir = os.path.join(CIVITAS_DIR, "data", state_key)
    os.makedirs(data_dir, exist_ok=True)

    geo_by_county = {}
    for gr in geo_records:
        geo_by_county.setdefault(gr["county"], []).append(gr)

    geo_dir = os.path.join(data_dir, "geometry")
    os.makedirs(geo_dir, exist_ok=True)
    geo_manifest_files = []
    for county, county_records in sorted(geo_by_county.items()):
        fname = "precincts-%s.json" % slugify(county)
        with open(os.path.join(geo_dir, fname), "w", encoding="utf-8") as f:
            json.dump({"records": [_compact_geo_record(r) for r in county_records]}, f, separators=(",", ":"))
        geo_manifest_files.append(fname)
    # "records": one closed outline per county / city (the page tests points against them and fills them);
    # "lines": the same borders with every shared edge once, which is what the page strokes (see border_line_paths).
    county_lines = border_line_paths(PROJECTION["county_geoms"].values())
    with open(os.path.join(geo_dir, "counties.json"), "w", encoding="utf-8") as f:
        json.dump({"records": build_county_borders(), "lines": county_lines}, f, separators=(",", ":"))
    cities = build_city_borders()
    cities_file = os.path.join(geo_dir, "cities.json")
    if cities:
        city_lines = border_line_paths([g for _, g in PROJECTION.get("cities") or []])
        out_cities = {"records": cities, "lines": city_lines}
        if any(name in CDP_NAMES for name, _ in PROJECTION.get("cities") or []):
            # the same borders without the census-designated places, for when the page hides them: a city next to one keeps its whole outline
            out_cities["cityLines"] = border_line_paths([g for name, g in PROJECTION.get("cities") or [] if name not in CDP_NAMES])
        with open(cities_file, "w", encoding="utf-8") as f:
            json.dump(out_cities, f, separators=(",", ":"))
    elif os.path.exists(cities_file):
        os.remove(cities_file)
    manifest = {"width": W, "height": H, "files": geo_manifest_files, "counties": "counties.json",
                "projection": PROJECTION.get("params")}
    if cities:
        manifest["cities"] = "cities.json"
    with open(os.path.join(geo_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f)
    print(f"geometry data: {len(geo_by_county)} counties, {len(geo_records)} precincts -> {geo_dir}")

    entries = write_race_sets(records, state_key, list(RACE_META))
    write_races_index(state_key, entries)


def race_sides():
    """The vote channels of the races: "dem", "rep", "other" (everyone who is neither) and, when some race is a three-way one, "third":
    the votes of its main third candidates, which are a part of "other" (the rest of "other" is minor candidates and write-ins)."""
    sides = ("dem", "rep", "other")
    for spec in RACES.values():
        if (spec.get("swdb") or spec).get("third"):
            sides = ("dem", "rep", "other", "third")
            break
    if any("pdem" in spec for spec in RACES.values()):
        sides += ("pdem", "prep")   # the votes of all of each party's candidates (Alaska: the candidate sides hold only the top Democrat and top Republican)
    return sides


def write_race_sets(units, state_key, race_keys):
    """Write the per-county vote files and manifest for each race in `race_keys`.

    `units` are the map units (precincts or block groups) as dicts with "precinct", "county" and "races".
    Returns {race_key: its entry for races.json}. Races not in `race_keys` are left untouched."""
    data_dir = os.path.join(CIVITAS_DIR, "data", state_key)
    entries = {}
    if "clip_provisional" in globals():   # a state with a year that covers only some counties blanks the rest
        clip_provisional(units, race_keys)
    for race_key in race_keys:
        meta = RACE_META[race_key]
        sparse = bool(meta.get("sparse"))
        race_dir = os.path.join(data_dir, race_key)
        os.makedirs(race_dir, exist_ok=True)

        by_county = {}
        for vr in units:
            votes = vr["races"][race_key]
            if sparse and not (votes["dem"] or votes["rep"] or votes["other"]):
                continue
            rec = {
                "precinct": vr["precinct"],
                "county": vr["county"],
                "dem": int(votes["dem"]),
                "rep": int(votes["rep"]),
                "other": int(votes["other"]),
            }
            if meta.get("threeWay"):
                # the main third candidates' part of "other" (what is left of it is minor candidates and write-ins)
                rec["third"] = min(int(votes.get("third", votes["other"])), rec["other"])
            if "pdem" in votes:
                rec["pd"], rec["pr"] = int(votes["pdem"]), int(votes.get("prep", 0))   # the party totals the block group stats use
            if meta.get("sparse") and not (rec["dem"] or rec["rep"] or rec["other"]):
                continue
            by_county.setdefault(vr["county"], []).append(rec)

        total_dem = sum(r["dem"] for county_records in by_county.values() for r in county_records)
        total_rep = sum(r["rep"] for county_records in by_county.values() for r in county_records)
        two_party = total_dem + total_rep
        total_other = sum(r["other"] for county_records in by_county.values() for r in county_records)
        total_third = sum(r.get("third", r["other"]) for county_records in by_county.values() for r in county_records)
        if meta.get("threeWay") and total_dem + total_rep + total_other > 0:
            # Democrat vs. Republican vs. a third party: first place minus second place, as a share of all the votes (the third place is the
            # main third candidate alone; minor candidates and write-ins count in the total only)
            ranked = sorted([("dem", total_dem), ("rep", total_rep), ("other", total_third)], key=lambda t: -t[1])
            all_votes = total_dem + total_rep + total_other
            gap = (ranked[0][1] - ranked[1][1]) / all_votes
            winner = ranked[0][0]
            statewide_margin = -gap if winner == "rep" else gap
            tag = {"dem": meta.get("demTag", "D"), "rep": meta.get("repTag", "R"), "other": meta.get("otherShort", "I")}[winner]
            if meta.get("leadName"):   # (a race whose button names the leader: "Peltola+23")
                tag = {"dem": meta.get("demShort", tag), "rep": meta.get("repShort", tag), "other": meta.get("otherShort", tag)}[winner]
            margin_text = "%s+%d" % (tag, round(gap * 100))
            two_party = all_votes
        elif two_party > 0:
            # the margin is the first place's lead over the second, as a share of all the votes (the other candidates and write-ins count in
            # the total), the same as in the app's maps and panels
            two_party = total_dem + total_rep + total_other
            statewide_margin = (total_dem - total_rep) / two_party
            winner = "dem" if statewide_margin >= 0 else "rep"
            tag = meta.get("demTag", "D") if statewide_margin >= 0 else meta.get("repTag", "R")
            if meta.get("leadName"):
                tag = meta.get("demShort", tag) if statewide_margin >= 0 else meta.get("repShort", tag)
            margin_text = "%s+%d" % (tag, round(abs(statewide_margin) * 100))
        else:
            winner = None
            margin_text = None
        print(f"{race_key}: statewide margin {margin_text}")

        manifest_files = []
        for county, county_records in sorted(by_county.items()):
            fname = "votes-%s.json" % slugify(county)
            out_path = os.path.join(race_dir, fname)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump({"records": county_records}, f, separators=(",", ":"))
            manifest_files.append(fname)

        manifest_path = os.path.join(race_dir, "manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump({"files": manifest_files}, f)

        total_precincts = sum(len(v) for v in by_county.values())
        print(f"{race_key}: {len(by_county)} counties, {total_precincts} precincts -> {race_dir}")

        entries[race_key] = {
            "key": race_key,
            "year": meta["year"],
            "label": meta["label"],
            "legend": meta["legend"],
            "demName": meta["demName"],
            "repName": meta["repName"],
            "partyLabels": bool(meta.get("partyLabels")),
            "demShort": meta["demShort"],
            "repShort": meta["repShort"],
            "hasOther": meta["hasOther"],
            "blurb": meta["blurb"],
            "demColor": meta.get("demColor"),
            "repColor": meta.get("repColor"),
            "threeWay": bool(meta.get("threeWay")),   # Democrat vs. Republican vs. a third party that matters (Oregon): three columns
            "otherName": meta.get("otherName"),
            "otherShort": meta.get("otherShort"),
            "otherColor": meta.get("otherColor"),
            "margin": round(statewide_margin, 4) if two_party > 0 else None,
            "marginText": margin_text,
            "winner": winner,
            "group": meta.get("group"),
            "moreGroup": meta.get("moreGroup"),
            "chip": meta.get("chip"),   # the text of a district's menu button when it is not the number in its label (Washington's 1.1, 1.2, ...)
            "sparse": bool(meta.get("sparse")),
            "provisional": bool(meta.get("provisional")),
            "manifest": "data/%s/%s/manifest.json" % (state_key, race_key),
        }
    return entries


def write_races_index(state_key, fresh_entries):
    """Write races.json in RACE_META order, taking `fresh_entries` for the races just rewritten and the
    existing races.json entry for every other race. Returns False (writing nothing) if an untouched race has
    no existing entry, so the caller can fall back to a full build."""
    path = os.path.join(CIVITAS_DIR, "data", state_key, "races.json")
    old = {}
    try:
        with open(path, encoding="utf-8") as f:
            old = {e["key"]: e for e in json.load(f).get("races", [])}
    except (OSError, ValueError):
        pass
    races_index = []
    for race_key in RACE_META:
        entry = fresh_entries.get(race_key) or old.get(race_key)
        if entry is None:
            return False
        races_index.append(entry)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"races": races_index, "geometry": "data/%s/geometry/manifest.json" % state_key}, f)
    print("wrote", path, "with", len(races_index), "races (%d rewritten)" % len(fresh_entries))
    return True


BUILD_BLOCK_LAYER = True
BLOCK_LAYER_VERSION = 3
BLOCK_DIR_NAME = "blocks"
BLOCK_STATE_NAME = "build_state.json"
BLOCK_SNAP_GRID = 0.002
BLOCK_SIMPLIFY_TOL = 0.004
BLOCK_MIN_PIECE_AREA = 2e-6
BLOCK_MIN_REMAINDER_AREA = 1e-4
BLOCK_COORD_DECIMALS = 7
BLOCK_SHARD_ATOMS = 40000
BLOCK_SLIVER_WIDTH = 0.012
BLOCK_SLIVER_WIDTH_FOREIGN = 0.03
BLOCK_SLIVER_SAMPLE = 300


# ============================================================================
# Census block layer
# Builds the 2020 census block layer that precincts and block groups can be split into.
# ============================================================================
def _block_path_to_geom(d):
    """A parent unit's SVG path (rings, even-odd) as a shapely geometry."""
    rings = []
    for part in d.split(" Z"):
        part = part.strip()
        if not part:
            continue
        if part[0] == "M":
            part = part[1:].strip()
        pts = []
        for tok in part.split():
            if "," in tok:
                x, y = tok.split(",")
                pts.append((float(x), float(y)))
        if len(pts) >= 3:
            rings.append(pts)
    geom = None
    for pts in sorted(rings, key=lambda r: -abs(shapely.area(shapely.Polygon(r)))):
        poly = shapely.Polygon(pts)
        if not poly.is_valid:
            poly = shapely.make_valid(poly)
        geom = poly if geom is None else geom.symmetric_difference(poly)
    return geom if geom is not None else shapely.Polygon()


def _block_polygons(geom):
    """The polygonal parts of any geometry (lines and points left by clipping are dropped)."""
    if geom is None or geom.is_empty:
        return []
    t = geom.geom_type
    if t == "Polygon":
        return [geom]
    if t in ("MultiPolygon", "GeometryCollection"):
        return [p for g in geom.geoms for p in _block_polygons(g)]
    return []


def _block_snap_simplify(geoms):
    """Snap block outlines to BLOCK_SNAP_GRID and simplify them as one coverage so blocks that shared an edge
    still share it; shapes the coverage check flags are simplified on their own."""
    geoms = np.asarray(geoms, dtype=object)
    try:
        snapped = shapely.set_precision(geoms, BLOCK_SNAP_GRID)
    except shapely.errors.GEOSException:
        snapped = np.empty(len(geoms), dtype=object)
        for i, g in enumerate(geoms):
            try:
                snapped[i] = shapely.set_precision(g, BLOCK_SNAP_GRID)
            except shapely.errors.GEOSException:
                try:
                    snapped[i] = shapely.set_precision(shapely.make_valid(g), BLOCK_SNAP_GRID)
                except shapely.errors.GEOSException:
                    snapped[i] = g
    snapped = np.where(shapely.is_empty(snapped), geoms, snapped)
    out = np.empty(len(snapped), dtype=object)
    tid = shapely.get_type_id(snapped)
    use = (tid == 3) | (tid == 6)
    bad = np.zeros(len(snapped), dtype=bool)
    try:
        inv = shapely.coverage_invalid_edges(snapped[use])
        bad_sub = np.array([g is not None and not g.is_empty for g in inv], dtype=bool)
        bad[np.flatnonzero(use)[bad_sub]] = True
        good = use & ~bad
        out[good] = shapely.coverage_simplify(snapped[good], BLOCK_SIMPLIFY_TOL)
    except (AttributeError, shapely.errors.GEOSException) as err:
        print(f"blocks: coverage simplify unavailable ({err!r}); simplifying each block on its own")
        good = np.zeros(len(snapped), dtype=bool)
    rest = ~good
    if rest.any():
        out[rest] = shapely.simplify(snapped[rest], BLOCK_SIMPLIFY_TOL, preserve_topology=True)
    out = np.where(shapely.is_empty(out), snapped, out)
    print(f"blocks: simplified {len(out):,} outlines ({int(good.sum()):,} as a coverage, {int(rest.sum()):,} individually)")
    return out


def _block_parents(state_key):
    """The map's geometry manifest and its parent units as (id, county, SVG path). Only the unit ids and
    outlines matter to the block layer; the demographics and votes stored beside them do not."""
    geo_dir = os.path.join(CIVITAS_DIR, "data", state_key, "geometry")
    with open(os.path.join(geo_dir, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    parents = []
    for fname in manifest["files"]:
        with open(os.path.join(geo_dir, fname), encoding="utf-8") as f:
            for rec in json.load(f)["records"]:
                parents.append((rec["county"] + "|" + rec["precinct"], rec["county"], rec["d"]))
    return manifest, parents


def block_algo_fingerprint(manifest):
    """Hash of how blocks are cut and weighted: the code, its settings, the census block inputs and the map
    projection (the pieces are stored in map coordinates). It deliberately leaves out the units themselves, so
    changing demographics, votes or a few units does not redo every unit's blocks."""
    h = _hash_inputs(
        (_block_path_to_geom, _block_polygons, _block_snap_simplify, _block_coords, _cut_block_atoms, _absorb_sliver_atoms),
        ("BLOCK_LAYER_VERSION", "BLOCK_SNAP_GRID", "BLOCK_SIMPLIFY_TOL", "BLOCK_MIN_PIECE_AREA",
         "BLOCK_MIN_REMAINDER_AREA", "BLOCK_COORD_DECIMALS", "BLOCK_SHARD_ATOMS", "BLOCK_SLIVER_WIDTH",
         "BLOCK_SLIVER_WIDTH_FOREIGN", "BLOCK_SLIVER_SAMPLE"),
        [os.path.join(DEMO_DIR, OLD_BLOCK_SHAPES["2020"][0]),
         os.path.join(DEMO_DIR, POP_SOURCES["2020"]["block_csv"]),
         os.path.join(DEMO_DIR, POP_SOURCES["vap2020"]["block_csv"])])
    return hashlib.sha256((h + json.dumps(manifest["projection"], sort_keys=True)).encode("utf-8")).hexdigest()


def _block_unit_hash(pid, d):
    return hashlib.sha1((pid + "|" + d).encode("utf-8")).hexdigest()


def _absorb_sliver_atoms(atoms, own_prefix=None):
    """Fold the sliver atoms of one unit into its nearest proper atom (outline and weights); see BLOCK_SLIVER_WIDTH.
    atoms: dicts with id, w, v, a and _g (shapely). own_prefix: the unit's block-group id when blocks carry their
    block group in their id (a piece of any other block is a clipping fragment). Returns the atoms that remain."""
    from shapely.geometry import MultiPoint, box

    n = len(atoms)
    geoms = [a["_g"] for a in atoms]
    sliver = np.zeros(n, dtype=bool)
    for i, g in enumerate(geoms):
        if g is None or g.is_empty or g.length <= 0:
            continue
        width = 2 * g.area / g.length
        foreign = own_prefix is not None and atoms[i]["id"] != "rem" and not str(atoms[i]["id"]).startswith(own_prefix)
        if width < BLOCK_SLIVER_WIDTH or (foreign and width < BLOCK_SLIVER_WIDTH_FOREIGN):
            sliver[i] = True
    solid = [i for i in range(n) if not sliver[i] and geoms[i] is not None and not geoms[i].is_empty]
    if not sliver.any() or not solid:
        return atoms
    pts, owner = [], []
    for i in solid:
        c = shapely.get_coordinates(geoms[i])
        c = c[::max(1, len(c) // BLOCK_SLIVER_SAMPLE)]
        pts.append(c)
        owner.extend([i] * len(c))
    pts = np.vstack(pts)
    owner = np.array(owner)
    _, first = np.unique(np.round(pts, 6), axis=0, return_index=True)
    first.sort()
    pts, owner = pts[first], owner[first]
    bb = np.array([geoms[i].bounds for i in range(n) if geoms[i] is not None and not geoms[i].is_empty])
    env = box(bb[:, 0].min() - 1, bb[:, 1].min() - 1, bb[:, 2].max() + 1, bb[:, 3].max() + 1)
    if len(pts) < 3:
        cells = np.array([env], dtype=object)
        cell_owner = [max(solid, key=lambda i: geoms[i].area)]
    else:
        cells = np.array(list(shapely.voronoi_polygons(MultiPoint(pts), extend_to=env).geoms), dtype=object)
        ctree = STRtree(cells)
        hit = ctree.query(shapely.points(pts), predicate="intersects")
        cell_owner = [None] * len(cells)
        for s_i, c_i in zip(hit[0], hit[1]):
            if cell_owner[c_i] is None:
                cell_owner[c_i] = int(owner[s_i])
    ctree = STRtree(cells)
    sl_idx = np.flatnonzero(sliver)
    sl_geoms = np.array([geoms[i] for i in sl_idx], dtype=object)
    pair = ctree.query(sl_geoms, predicate="intersects")
    parts = shapely.intersection(sl_geoms[pair[0]], cells[pair[1]])
    area = shapely.area(parts)
    gained, shares = {}, {}
    for k in range(len(parts)):
        o = cell_owner[pair[1][k]]
        if o is None or area[k] <= 0:
            continue
        gained.setdefault(o, []).append(parts[k])
        key = (int(pair[0][k]), o)
        shares[key] = shares.get(key, 0.0) + area[k]
    best_of = {}
    for (si, o), v in shares.items():
        if si not in best_of or v > shares[(si, best_of[si])]:
            best_of[si] = o
    merged = {o: shapely.union_all([geoms[o]] + extra) for o, extra in gained.items()}
    gone = set()
    for si, o in best_of.items():
        i = int(sl_idx[si])
        atoms[o]["w"] = round(atoms[o]["w"] + atoms[i]["w"], 3)
        atoms[o]["v"] = round(atoms[o]["v"] + atoms[i]["v"], 3)
        atoms[o]["a"] = round(atoms[o]["a"] + atoms[i]["a"], 6)
        gone.add(i)
    for o, g in merged.items():
        atoms[o]["_g"] = g
    return [a for i, a in enumerate(atoms) if i not in gone]


def _block_coords(geom):
    """A (multi)polygon as nested [polygon][ring][[x, y], ...] lists rounded to BLOCK_COORD_DECIMALS."""
    out = []
    for poly in _block_polygons(geom):
        rings = []
        for ring in [poly.exterior] + list(poly.interiors):
            arr = np.round(np.asarray(ring.coords), BLOCK_COORD_DECIMALS)
            keep = np.ones(len(arr), dtype=bool)
            keep[1:] = np.any(arr[1:] != arr[:-1], axis=1)
            arr = arr[keep]
            if len(arr) >= 4:
                rings.append(arr.tolist())
        if rings:
            out.append(rings)
    return out


def _cut_block_atoms(state_key, manifest, parents, block_ids, block_geoms_ll, pop_w, vap_w, t0):
    """Cut `parents` ((id, county, geometry in map coordinates) tuples) into their census-block pieces. Returns
    one list of atoms per parent, in the same order."""
    proj = manifest["projection"]
    xmin, ymax, scale = proj["xmin"], proj["ymax"], proj["scale"]
    parent_geoms = np.array([p[2] for p in parents], dtype=object)
    print(f"blocks[{state_key}]: {len(parents):,} parent units to cut ({time.time()-t0:.0f}s)")

    def to_map(coords):
        x, y = albers_raw(coords[:, 0], coords[:, 1])
        return np.column_stack([(x - xmin) * scale, (ymax - y) * scale])

    blocks = shapely.transform(block_geoms_ll, to_map)
    blocks = _block_snap_simplify(blocks)
    block_area = shapely.area(blocks)

    tree = STRtree(blocks)
    shapely.prepare(parent_geoms)
    pi, bi = tree.query(parent_geoms, predicate="intersects")
    order = np.argsort(pi, kind="stable")
    pi, bi = pi[order], bi[order]
    print(f"blocks[{state_key}]: {len(pi):,} unit/block overlaps to cut ({time.time()-t0:.0f}s)")

    pieces = np.empty(len(pi), dtype=object)
    CHUNK = 20000
    for s in range(0, len(pi), CHUNK):
        sl = slice(s, s + CHUNK)
        pg, bg = parent_geoms[pi[sl]], blocks[bi[sl]]
        try:
            inside = shapely.contains(pg, bg)
            part = bg.copy()
            idx = np.flatnonzero(~inside)
            if len(idx):
                part[idx] = shapely.intersection(pg[idx], bg[idx])
        except shapely.errors.GEOSException:
            part = np.empty(len(pg), dtype=object)
            for k in range(len(pg)):
                try:
                    part[k] = shapely.intersection(pg[k], bg[k])
                except shapely.errors.GEOSException:
                    try:
                        part[k] = shapely.intersection(shapely.make_valid(pg[k]), shapely.make_valid(bg[k]))
                    except shapely.errors.GEOSException:
                        part[k] = shapely.Polygon()
        pieces[sl] = part
        if (s // CHUNK) % 10 == 0:
            print(f"  cut {min(s + CHUNK, len(pi)):,}/{len(pi):,} ({time.time()-t0:.0f}s)")

    piece_area = shapely.area(pieces)
    atoms_by_parent = [[] for _ in parents]
    for k in range(len(pi)):
        if piece_area[k] <= BLOCK_MIN_PIECE_AREA:
            continue
        if not _block_polygons(pieces[k]):
            continue
        b = bi[k]
        frac = min(1.0, piece_area[k] / block_area[b]) if block_area[b] > 0 else 0.0
        gid = block_ids[b]
        atoms_by_parent[pi[k]].append({
            "id": gid, "w": round(float(pop_w.get(gid, 0)) * frac, 3), "v": round(float(vap_w.get(gid, 0)) * frac, 3),
            "a": round(float(piece_area[k]), 6), "_g": pieces[k],
        })

    n_rem = n_empty = n_absorbed = 0
    worst = 0.0
    for i, (pid, county, geom) in enumerate(parents):
        atoms = atoms_by_parent[i]
        if atoms:
            try:
                covered = shapely.union_all([a["_g"] for a in atoms])
                rest = shapely.difference(geom, covered)
            except shapely.errors.GEOSException:
                covered = shapely.make_valid(shapely.union_all([shapely.make_valid(a["_g"]) for a in atoms]))
                rest = shapely.difference(shapely.make_valid(geom), covered)
            rest_polys = [p for p in _block_polygons(rest) if p.area >= BLOCK_MIN_REMAINDER_AREA]
            rest = shapely.union_all(rest_polys) if rest_polys else None
        else:
            rest = geom if not geom.is_empty else None
            n_empty += 1
        if rest is not None and not rest.is_empty:
            atoms.append({"id": "rem", "w": 0.0, "v": 0.0, "a": round(float(rest.area), 6), "_g": rest})
            n_rem += 1
        before = len(atoms)
        try:
            atoms_by_parent[i] = atoms = _absorb_sliver_atoms(atoms, pid.split("|")[-1] if state_key.endswith("-BG") else None)
        except shapely.errors.GEOSException:
            pass
        n_absorbed += before - len(atoms)
        pa = geom.area
        if pa > 0:
            worst = max(worst, abs(pa - sum(a["_g"].area for a in atoms)) / pa)
    print(f"blocks[{state_key}]: {n_absorbed:,} sliver pieces folded into their neighbours")
    print(f"blocks[{state_key}]: {sum(len(a) for a in atoms_by_parent):,} atoms; {n_rem:,} units got a remainder piece, "
          f"{n_empty:,} had no block overlap; worst area mismatch {worst*100:.3f}% ({time.time()-t0:.0f}s)")
    return atoms_by_parent


def build_block_layer_state(state_key, manifest, units, kept, algo, block_ids, block_geoms_ll, pop_w, vap_w):
    """Write the block layer. `units` is every parent unit ((id, county, path)); `kept` maps each county whose
    existing files are still right to its list of (file name, [unit ids in it]); every other county is cut
    afresh. block_ids/block_geoms_ll/pop_w/vap_w are only needed (and may be None) if nothing is kept for some
    county."""
    t0 = time.time()
    out_dir = os.path.join(CIVITAS_DIR, "data", state_key, BLOCK_DIR_NAME)
    parents = [(pid, county, _block_path_to_geom(d)) for pid, county, d in units if county not in kept]
    atoms_by_parent = _cut_block_atoms(state_key, manifest, parents, block_ids, block_geoms_ll, pop_w, vap_w, t0) if parents else []

    import gzip

    os.makedirs(out_dir, exist_ok=True)
    keep_files = {fname for k in kept.values() for fname, _ in k["files"]} | {k["points"] for k in kept.values()}
    for name in os.listdir(out_dir):
        if name.startswith(("atoms-", "points-")) and name.endswith(".json.gz") and name not in keep_files:
            os.remove(os.path.join(out_dir, name))
    by_county = {}
    for i, (pid, county, _) in enumerate(parents):
        by_county.setdefault(county, []).append(i)
    shards = []
    parent_shard = {}
    county_files = {}
    county_points = {}
    for county in sorted(set(by_county) | set(kept)):
        if county in kept:
            county_points[county] = kept[county]["points"]
            for fname, pids in kept[county]["files"]:
                for pid_done in pids:
                    parent_shard[pid_done] = len(shards)
                county_files.setdefault(county, []).append([fname, pids])
                shards.append(fname)
            continue
        base_name = "atoms-%s" % slugify(county)
        state = {"chunk": {}, "n": 0, "part": 0}

        def flush():
            if not state["chunk"]:
                return
            state["part"] += 1
            fname = "%s-%d.json.gz" % (base_name, state["part"])
            payload = json.dumps({"parents": state["chunk"]}, separators=(",", ":")).encode("utf-8")
            with open(os.path.join(out_dir, fname), "wb") as raw:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz:
                    gz.write(payload)
            for pid_done in state["chunk"]:
                parent_shard[pid_done] = len(shards)
            county_files.setdefault(county, []).append([fname, list(state["chunk"])])
            shards.append(fname)
            state["chunk"], state["n"] = {}, 0

        pt_pids, pt_geoms, pt_atoms, pt_counts = [], [], [], []
        for i in by_county[county]:
            recs = []
            n_before = len(pt_atoms)
            for a in atoms_by_parent[i]:
                coords = _block_coords(a["_g"])
                if coords:
                    recs.append({"id": a["id"], "w": a["w"], "v": a["v"], "a": a["a"], "p": coords})
                    pt_geoms.append(a["_g"])
                    pt_atoms.append(a)
            pt_pids.append(parents[i][0])
            pt_counts.append(len(pt_atoms) - n_before)
            state["chunk"][parents[i][0]] = recs
            state["n"] += len(recs)
            if state["n"] >= BLOCK_SHARD_ATOMS:
                flush()
        flush()
        if pt_atoms:
            xy = shapely.get_coordinates(shapely.point_on_surface(np.array(pt_geoms, dtype=object)))
            pts = {"p": pt_pids, "n": pt_counts,
                   "x": np.round(xy[:, 0], 3).tolist(), "y": np.round(xy[:, 1], 3).tolist(),
                   "s": [round(a["v"] + a["w"] * 1e-3 + a["a"] * 1e-9, 6) for a in pt_atoms],
                   "i": [int(a["id"]) if str(a["id"]).isdigit() else 0 for a in pt_atoms]}
        else:
            pts = {"p": pt_pids, "n": pt_counts, "x": [], "y": [], "s": [], "i": []}
        pname = "points-%s.json.gz" % slugify(county)
        with open(os.path.join(out_dir, pname), "wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz:
                gz.write(json.dumps(pts, separators=(",", ":")).encode("utf-8"))
        county_points[county] = pname
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"version": BLOCK_LAYER_VERSION, "shards": shards, "parents": parent_shard, "points": county_points},
                  f, separators=(",", ":"))
    with open(os.path.join(out_dir, BLOCK_STATE_NAME), "w", encoding="utf-8") as f:
        json.dump({"algo": algo, "units": {pid: _block_unit_hash(pid, d) for pid, _, d in units},
                   "counties": county_files, "points": county_points, "slivers": True}, f, separators=(",", ":"))
    print(f"blocks[{state_key}]: wrote {len(shards)} files ({len(kept)} counties kept as they were) -> {out_dir} in {time.time()-t0:.0f}s")


def _refine_block_shard(args):
    """Fold the slivers of one atoms file (see _absorb_sliver_atoms). Returns (file name, units, points, folded)."""
    path, state_key = args
    with gzip.open(path, "rt", encoding="utf-8") as f:
        parents = json.load(f)["parents"]
    units, points = {}, {}
    folded = 0
    for pid, recs in parents.items():
        atoms = []
        for r in recs:
            parts = [shapely.Polygon(q[0], q[1:]) for q in r["p"] if len(q[0]) >= 4]
            atoms.append({"id": r["id"], "w": r["w"], "v": r["v"], "a": r["a"],
                          "_g": shapely.make_valid(shapely.MultiPolygon(parts)) if parts else shapely.Polygon()})
        before = len(atoms)
        try:
            atoms = _absorb_sliver_atoms(atoms, pid.split("|")[-1] if state_key.endswith("-BG") else None)
        except shapely.errors.GEOSException:
            pass
        folded += before - len(atoms)
        recs_out, geoms = [], []
        for a in atoms:
            coords = _block_coords(a["_g"])
            if coords:
                recs_out.append({"id": a["id"], "w": a["w"], "v": a["v"], "a": a["a"], "p": coords})
                geoms.append(a["_g"])
        units[pid] = recs_out
        xy = shapely.get_coordinates(shapely.point_on_surface(np.array(geoms, dtype=object))) if geoms else np.zeros((0, 2))
        points[pid] = {"n": len(recs_out), "x": np.round(xy[:, 0], 3).tolist(), "y": np.round(xy[:, 1], 3).tolist(),
                       "s": [round(r["v"] + r["w"] * 1e-3 + r["a"] * 1e-9, 6) for r in recs_out],
                       "i": [int(r["id"]) if str(r["id"]).isdigit() else 0 for r in recs_out]}
    return os.path.basename(path), units, points, folded


def _write_gzip_json(path, obj):
    with open(path, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz:
            gz.write(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


def _refine_existing_block_layer(key, out_dir, old):
    """A block layer built before slivers were folded is brought up to date in place (about two minutes, no recut
    from the census blocks): every atoms file is rewritten with its slivers folded and the points files are redone."""
    t0 = time.time()
    jobs = [(os.path.join(out_dir, fname), key) for files in old["counties"].values() for fname, _ in files]
    done, folded = {}, 0
    workers = max(1, (os.cpu_count() or 2) - 2)
    print(f"blocks[{key}]: folding sliver pieces in the existing block layer ({len(jobs)} files, {workers} workers) ...")
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
        for n, (fname, units, points, f) in enumerate(pool.map(_refine_block_shard, jobs, chunksize=1), 1):
            _write_gzip_json(os.path.join(out_dir, fname), {"parents": units})
            done[fname] = points
            folded += f
            if n % 10 == 0 or n == len(jobs):
                print(f"  {n}/{len(jobs)} files, {folded:,} slivers folded ({time.time() - t0:.0f}s)")
    for county, files in old["counties"].items():
        pts = {"p": [], "n": [], "x": [], "y": [], "s": [], "i": []}
        for fname, pids in files:
            for pid in pids:
                u = done[fname][pid]
                pts["p"].append(pid)
                pts["n"].append(u["n"])
                for k in ("x", "y", "s", "i"):
                    pts[k].extend(u[k])
        _write_gzip_json(os.path.join(out_dir, old["points"][county]), pts)


def _geometry_stamp(key):
    """The map's geometry manifest and a cheap stamp of its files (name, size, modification time): if the stamp and the
    cutting rules are the same as when the block layer was built, nothing it depends on has changed and the unit
    outlines need not even be read."""
    geo_dir = os.path.join(CIVITAS_DIR, "data", key, "geometry")
    with open(os.path.join(geo_dir, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    stamp = []
    for name in ["manifest.json"] + list(manifest["files"]):
        st = os.stat(os.path.join(geo_dir, name))
        stamp.append([name, st.st_size, st.st_mtime_ns])
    return manifest, stamp


def _block_layer_complete(out_dir, state):
    """Every atoms and points file the state names is on disk."""
    return bool(state.get("counties")) and all(
        os.path.exists(os.path.join(out_dir, fname)) for files in state["counties"].values() for fname, _ in files
    ) and all(os.path.exists(os.path.join(out_dir, pname)) for pname in state.get("points", {}).values())


def _save_geo_stamp(out_dir, stamp):
    path = os.path.join(out_dir, BLOCK_STATE_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return
    state["geo_stamp"] = stamp
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(",", ":"))


def build_block_layer():
    """Build (or reuse) the block layer of every map type (precincts, and block groups when built)."""
    if not BUILD_BLOCK_LAYER:
        return
    keys = [STATE_KEY] + ([STATE_KEY_BG] if BUILD_BLOCK_GROUPS else [])
    # The census block files are inputs of the fingerprint below (their size and date are hashed), so they have to exist
    # before it is computed. On a state's first run they are downloaded here; computing the fingerprint first would record
    # them as missing and make the next run think the inputs had changed and redo the whole block layer.
    _fname, _url = OLD_BLOCK_SHAPES["2020"]
    if not os.path.exists(os.path.join(DEMO_DIR, _fname)):
        print(f"blocks: downloading {_url} (large, setup-only) ...")
        urllib.request.urlretrieve(_url, os.path.join(DEMO_DIR, _fname))
    load_bg_population("2020", level="block")
    load_bg_population("vap2020", level="block")
    todo = []
    for key in keys:
        out_dir = os.path.join(CIVITAS_DIR, "data", key, BLOCK_DIR_NAME)
        manifest, geo_stamp = _geometry_stamp(key)
        algo = block_algo_fingerprint(manifest)
        try:
            with open(os.path.join(out_dir, BLOCK_STATE_NAME), encoding="utf-8") as f:
                old = json.load(f)
        except (OSError, ValueError):
            old = None
        if old and old.get("algo") != algo and not old.get("slivers") and old.get("counties") \
                and all(os.path.exists(os.path.join(out_dir, fname)) for files in old["counties"].values() for fname, _ in files):
            _refine_existing_block_layer(key, out_dir, old)
            old["algo"], old["slivers"] = algo, True
            with open(os.path.join(out_dir, BLOCK_STATE_NAME), "w", encoding="utf-8") as f:
                json.dump(old, f, separators=(",", ":"))
        if old and old.get("algo") == algo and old.get("geo_stamp") == geo_stamp and _block_layer_complete(out_dir, old):
            print(f"blocks[{key}]: up to date")
            continue
        manifest, units = _block_parents(key)
        kept = {}
        if old and old.get("algo") == algo:
            new_hash, by_county = {}, {}
            for pid, county, d in units:
                new_hash[pid] = _block_unit_hash(pid, d)
                by_county.setdefault(county, []).append(pid)
            for county, pids in by_county.items():
                files = old["counties"].get(county)
                points = old.get("points", {}).get(county)
                if not files or not points or not all(os.path.exists(os.path.join(out_dir, fname)) for fname, _ in files) \
                        or not os.path.exists(os.path.join(out_dir, points)):
                    continue
                old_pids = [p for _, ps in files for p in ps]
                if len(old_pids) == len(pids) and all(old["units"].get(p) == new_hash[p] for p in pids) \
                        and set(old_pids) == set(pids):
                    kept[county] = {"files": files, "points": points}
            if len(kept) == len(by_county) and set(old["counties"]) == set(by_county):
                print(f"blocks[{key}]: up to date")
                _save_geo_stamp(out_dir, geo_stamp)
                continue
        todo.append((key, manifest, units, kept, algo, geo_stamp))
    if not todo:
        return
    needs_blocks = any(len(kept) < len({u[1] for u in units}) for _, _, units, kept, _, _ in todo)
    ids = geoms = pop_w = vap_w = None
    if needs_blocks:
        ids, geoms = load_raw_blocks()
        pop_w = load_bg_population("2020", level="block")
        vap_w = load_bg_population("vap2020", level="block")
    for key, manifest, units, kept, algo, geo_stamp in todo:
        build_block_layer_state(key, manifest, units, kept, algo, ids, geoms, pop_w, vap_w)
        _save_geo_stamp(os.path.join(CIVITAS_DIR, "data", key, BLOCK_DIR_NAME), geo_stamp)


# ============================================================================
# The page
# Writes the single HTML file: its styles and the whole editor script.
# ============================================================================
def write_html():
    html = r"""<meta charset="utf-8">
<title>ElectionCord's Civitas</title>
<link rel="icon" type="image/jpeg" href="favicon.jpg">
<link rel="apple-touch-icon" href="favicon.jpg">
<meta name="description" content="Zoomable precinct-level election results, colored by margin.">
<style>
:root {
  --dem: #1375B7;
  --rep: #C93135;
  --dem-mid: #9dc3e2;
  --rep-mid: #e8a6a7;
  --bg: #ffffff;
  --surface: #ffffff;
  --border: #d8dbe0;
  --text: #14181f;
  --text-dim: #666e7a;
  --accent: #b9862e;
  --district-sidebar-w: 310px;
  --panel-gap: 8px;
  --sidebar-w: 0px;
  --right-sidebar-w: 270px;
  color-scheme: light;
}
* { box-sizing: border-box; }
html, body {
  height: 100%;
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: "IBM Plex Sans", -apple-system, "Segoe UI", sans-serif;
  overflow: hidden;
  overscroll-behavior: none;
}
#stage {
  position: fixed;
  top: 0;
  left: calc(var(--district-sidebar-w) + var(--panel-gap) + var(--sidebar-w));
  right: var(--right-sidebar-w);
  bottom: 0;
  background: var(--bg);
  touch-action: none;
  transition: left 0.22s cubic-bezier(.32,.72,0,1), right 0.22s cubic-bezier(.32,.72,0,1);
}
#map {
  width: 100%;
  height: 100%;
  display: block;
  cursor: grab;
  touch-action: none;
}
#map.panning { cursor: grabbing; }
#basemap-attribution {
  position: absolute;
  right: 6px;
  bottom: 4px;
  z-index: 4;
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(255, 255, 255, 0.78);
  font-size: 0.64rem;
  color: var(--text-dim);
}
#basemap-attribution[hidden] { display: none; }
#hover-overlay {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
}
.settings-columns {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(340px, max-content));
  column-gap: 56px;
  align-items: start;
}
.settings-column > .setting-row:first-child { margin-top: 0; }
.setting-row input[type="color"] {
  flex: none;
  width: 34px;
  height: 26px;
  padding: 0;
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 4px;
  background: none;
  cursor: pointer;
}
.setting-row .hex-input {
  flex: none;
  width: 84px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  font-family: "IBM Plex Mono", monospace;
  font-size: 0.8rem;
  padding: 5px 8px;
}
.setting-row .hex-input.input-error { border-color: #C93135; }
#basemap-attribution a { color: inherit; }

#loading {
  position: absolute;
  inset: 0;
  z-index: 5;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--bg);
  color: var(--text-dim);
  font-size: 0.9rem;
  transition: opacity 0.2s ease;
}
#loading[hidden] { display: none; }

.legend-bar {
  height: 10px;
  border-radius: 5px;
  background: linear-gradient(to right, var(--rep), var(--rep-mid), #ffffff, var(--dem-mid), var(--dem));
  border: 1px solid rgba(255, 255, 255, 0.15);
}
.legend-cat-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
  font-size: 0.72rem;
  color: rgba(255, 255, 255, 0.75);
}
.legend-cat-label {
  width: 58px;
  flex: none;
}
.legend-cat-swatch {
  flex: 1;
  height: 12px;
  border-radius: 3px;
}
.legend-bar-pop {
  height: 10px;
  border-radius: 5px;
  background: linear-gradient(to right, #d53e4f, #fc8d59, #fee08b, #ffffbf, #e6f598, #99d594, #3288bd);
  border: 1px solid rgba(255, 255, 255, 0.15);
}
.layer-btn::after {
  content: "A";
  margin-left: auto;
  color: rgba(255, 255, 255, 0.5);
  font-size: 1rem;
  line-height: 1;
}
.legend-ticks {
  display: flex;
  justify-content: space-between;
  font-size: 0.65rem;
  font-family: "IBM Plex Mono", monospace;
  color: rgba(255, 255, 255, 0.5);
  margin-top: 2px;
}
.legend-scale-label {
  font-size: 0.6rem;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: rgba(255, 255, 255, 0.4);
  margin: 5px 0 2px;
}
.legend-bar + .legend-ticks { margin-top: 1px; }
.legend-names {
  display: flex;
  justify-content: space-between;
  font-size: 0.68rem;
  color: rgba(255, 255, 255, 0.5);
  margin-top: 10px;
}
#detail-box .precinct-id {
  font-family: "IBM Plex Mono", monospace;
  font-size: 1.15rem;
  font-weight: 600;
  line-height: 1.2;
  color: #ffffff;
}
#detail-box .county-name {
  font-size: 0.72rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: rgba(255, 255, 255, 0.5);
  margin-bottom: 10px;
}
#detail-box .district-line {
  font-size: 0.72rem;
  letter-spacing: 0.04em;
  color: rgba(255, 255, 255, 0.8);
  margin: 2px 0 10px;
}
#detail-box .district-line[hidden] { display: none; }
.stat-row[hidden] { display: none; }
.stat-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  padding: 6px 0;
  border-bottom: 1px solid rgba(255, 255, 255, 0.12);
  font-size: 0.86rem;
  gap: 10px;
}
.stat-row:last-child { border-bottom: none; }
.district-divider { border-top: 1px solid rgba(255, 255, 255, 0.14); margin: 10px 0 8px; }
body.three-way .stat-row { padding: 3px 0; font-size: 0.76rem; gap: 6px; }
body.three-way .stat-row .pct { font-size: 0.68rem; }
body.three-way .district-divider { margin: 6px 0 5px; }
body.three-way #detail-box .county-name { margin-bottom: 5px; }
body.three-way .legend-bar { height: 7px; }
body.three-way .legend-scale-label { font-size: 0.55rem; margin: 3px 0 1px; }
body.three-way .legend-ticks { font-size: 0.58rem; margin-top: 0; }
.stat-row.shift-gap { margin-bottom: 16px; }   /* a bigger divide between the blocks of a shift */
#d-dem-name, #d-rep-name, #di-dem-name, #di-rep-name { flex: 1 1 0; min-width: 0; white-space: nowrap; overflow: hidden; }
.stat-row .n {
  font-family: "IBM Plex Mono", monospace;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.stat-row .pct {
  color: rgba(255, 255, 255, 0.5);
  font-size: 0.78rem;
}
.dem-text { color: var(--dem); font-weight: 600; }
.rep-text { color: var(--rep); font-weight: 600; }
.other-text { color: rgba(255, 255, 255, 0.65); font-weight: 600; }
.placeholder {
  color: rgba(255, 255, 255, 0.5);
  font-size: 0.84rem;
  line-height: 1.5;
}
#district-sidebar, #race-sidebar, #demo-sidebar, #detail-sidebar {
  position: fixed;
  top: 0;
  bottom: 0;
  z-index: 15;
  background: #1e1f24;
  color: #ffffff;
  padding: 16px 12px 64px;
  overflow-x: hidden;
  overflow-y: auto;
  transition: width 0.22s cubic-bezier(.32,.72,0,1), padding 0.22s cubic-bezier(.32,.72,0,1), box-shadow 0.22s ease;
}
#district-sidebar, #race-sidebar, #demo-sidebar, #detail-sidebar {
  scrollbar-width: thin;   /* a thin, dark scroll bar that matches the panel */
  scrollbar-color: rgba(255, 255, 255, 0.18) transparent;
}
#district-sidebar {
  left: 0;
  width: var(--district-sidebar-w);
  box-shadow: 2px 0 10px rgba(20, 24, 31, 0.12);
}
#race-sidebar, #demo-sidebar {
  left: calc(var(--district-sidebar-w) + var(--panel-gap));
  width: max-content;
  min-width: 240px;
  box-shadow: 2px 0 10px rgba(20, 24, 31, 0.12);
}
#detail-sidebar {
  right: 0;
  width: var(--right-sidebar-w);
  box-shadow: -2px 0 10px rgba(20, 24, 31, 0.12);
}
#race-sidebar.collapsed, #demo-sidebar.collapsed { width: 0; min-width: 0; }
#district-sidebar.collapsed, #race-sidebar.collapsed, #demo-sidebar.collapsed, #detail-sidebar.collapsed {
  padding-left: 0;
  padding-right: 0;
  box-shadow: none;
}
.sidebar-toggle {
  position: fixed;
  top: 16px;
  width: 20px;
  height: 28px;
  border: none;
  border-radius: 6px;
  background: #000000;
  color: rgba(255, 255, 255, 0.7);
  cursor: pointer;
  font-size: 0.78rem;
  line-height: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 2px 6px rgba(20, 24, 31, 0.35);
  z-index: 16;
  transition: left 0.22s cubic-bezier(.32,.72,0,1), right 0.22s cubic-bezier(.32,.72,0,1), background 0.15s ease, color 0.15s ease;
}
.sidebar-toggle:hover { background: #1a1b1f; color: #ffffff; }
#toggle-district-sidebar { left: calc(var(--district-sidebar-w) + var(--panel-gap) + 2px); }   /* just outside the menu, clear of its scroll bar */
#app-view::before {   /* the strip between the left menu and the map is the menu's colour (it used to show the white page behind) */
  content: ''; position: fixed; top: 0; bottom: 0; left: 0; width: calc(var(--district-sidebar-w) + var(--panel-gap)); background: #1e1f24; z-index: 1; pointer-events: none;
}
#toggle-detail-sidebar { right: calc(var(--right-sidebar-w) + 4px); }
#toggle-layer-sidebar { left: calc(var(--district-sidebar-w) + var(--panel-gap) + 36px); }   /* placed by placeLayerToggle once a layer panel is open */
#toggle-layer-sidebar[hidden] { display: none; }
.sidebar-content { transition: opacity 0.15s ease; }
#detail-sidebar .sidebar-content { display: flex; flex-direction: column; height: 100%; }
#legend-box { margin-top: auto; }
#district-sidebar.collapsed .sidebar-content, #race-sidebar.collapsed .sidebar-content, #demo-sidebar.collapsed .sidebar-content, #detail-sidebar.collapsed .sidebar-content {
  opacity: 0;
  pointer-events: none;
}
#district-sidebar .eyebrow, #race-sidebar .eyebrow, #demo-sidebar .eyebrow, #detail-sidebar .eyebrow {
  font-size: 0.68rem;
  text-transform: uppercase;
  letter-spacing: 0.07em;
  color: rgba(255, 255, 255, 0.5);
  margin-bottom: 10px;
}
#legend-title { white-space: nowrap; }
.section-gap { margin-top: 24px; }
.district-controls { margin-bottom: 14px; }
.district-controls label {
  display: block;
  font-size: 0.78rem;
  color: rgba(255, 255, 255, 0.7);
  margin-bottom: 6px;
}
.district-count-row { display: flex; align-items: center; gap: 6px; }
.district-ideal {
  margin-top: 6px;
  font-family: "IBM Plex Mono", monospace;
  font-size: 0.72rem;
  color: rgba(255, 255, 255, 0.55);
}
.district-count-row button {
  width: 28px;
  height: 28px;
  flex: none;
  border: 1px solid rgba(255, 255, 255, 0.18);
  background: rgba(255, 255, 255, 0.06);
  color: #ffffff;
  border-radius: 6px;
  font-size: 1rem;
  cursor: pointer;
}
.district-count-row button:hover { background: rgba(255, 255, 255, 0.14); }
.district-count-row input {
  flex: 1;
  min-width: 0;
  text-align: center;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  font-family: "IBM Plex Mono", monospace;
  font-size: 0.9rem;
  padding: 5px 0;
}
.district-mode-toggle {
  display: flex;
  gap: 4px;
  margin-bottom: 14px;
  background: rgba(255, 255, 255, 0.06);
  border-radius: 6px;
  padding: 3px;
}
.district-mode-btn {
  flex: 1;
  background: transparent;
  border: none;
  color: rgba(255, 255, 255, 0.6);
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.68rem;
  font-weight: 600;
  letter-spacing: 0.03em;
  text-transform: uppercase;
  padding: 7px 4px;
  border-radius: 4px;
  cursor: pointer;
}
.district-mode-btn.active { background: rgba(255, 255, 255, 0.18); color: #ffffff; }
#shift-box { margin: 0 0 8px; }
#shift-box.active { background: #c9b6f2; border-color: #c9b6f2; color: #1a1305; }
#shift-panel { margin-bottom: 12px; }
#shift-panel label {
  display: block;
  margin: 8px 0 4px;
  font-size: 0.68rem;
  font-weight: 600;
  letter-spacing: 0.03em;
  text-transform: uppercase;
  color: rgba(255, 255, 255, 0.6);
}
#shift-panel select {
  width: 100%;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  color-scheme: dark;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.82rem;
  padding: 6px 8px;
}
#shift-panel select option { background: #1e1f24; color: #ffffff; }
#district-list { max-height: 33vh; overflow-y: auto; }
#district-list.measuring .district-name { flex: none; }
#district-list.measuring .district-count-badge { margin-left: 0; }   /* its auto margin reads back as all the free space, which would count the panel's own width again at every redraw */
.district-divider {
  border: none;
  border-top: 1px solid rgba(255, 255, 255, 0.12);
  margin: 16px 0;
}
.district-tool-toggle {
  display: flex;
  gap: 4px;
  background: rgba(255, 255, 255, 0.06);
  border-radius: 6px;
  padding: 3px;
}
.district-tool-btn {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  background: transparent;
  border: none;
  color: rgba(255, 255, 255, 0.6);
  padding: 8px 4px;
  border-radius: 4px;
  cursor: pointer;
}
.district-tool-btn:hover { color: #ffffff; }
.district-tool-btn.active { background: rgba(255, 255, 255, 0.18); color: #ffffff; }
.edu-more-btn {
  display: block;
  background: none;
  border: none;
  padding: 8px 2px 4px;
  font: inherit;
  font-size: 0.8rem;
  color: rgba(255, 255, 255, 0.6);
  cursor: pointer;
}
.edu-more-btn:hover { color: #ffffff; }
.paint-by-row { margin-top: 10px; }
.brush-size-row { margin-top: 10px; }
.brush-size-row[hidden] { display: none; }
.brush-size-row input[type=range] { width: 100%; margin: 4px 0 0; }
#overlay-name { word-break: break-word; }
#overlay-name:empty { display: none; }
.paint-by-label {
  font-size: 11px;
  color: rgba(255, 255, 255, 0.5);
  margin-bottom: 4px;
}
.paint-by-row .district-tool-btn { font-size: 12px; padding: 7px 4px; }
.district-checkbox-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  font-size: 0.8rem;
  color: rgba(255, 255, 255, 0.75);
  cursor: pointer;
}
.district-checkbox-row input[type="checkbox"] {
  width: 15px;
  height: 15px;
  accent-color: var(--accent);
  cursor: pointer;
}
.district-name-input {
  flex: 1;
  min-width: 0;
  background: rgba(255, 255, 255, 0.1);
  border: 1px solid rgba(255, 255, 255, 0.3);
  border-radius: 4px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.8rem;
  padding: 2px 6px;
}
.district-name-row {
  display: flex;
  align-items: center;
  gap: 6px;
}
.district-name-row .precinct-id, .district-name-row .district-name-input { flex: 1; }
#di-desc { margin: 3px 0 10px; font-size: 0.78rem; line-height: 1.4; color: rgba(255, 255, 255, 0.65); }
#di-desc[hidden] { display: none; }
.district-rename-btn {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  background: transparent;
  border: none;
  color: rgba(255, 255, 255, 0.4);
  cursor: pointer;
  padding: 2px;
  border-radius: 4px;
}
.district-rename-btn:hover { color: #ffffff; background: rgba(255, 255, 255, 0.1); }
.district-box {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  text-align: left;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.12);
  border-radius: 8px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-weight: 600;
  font-size: 0.8rem;
  padding: 8px 10px;
  margin-top: 6px;
  cursor: pointer;
  white-space: nowrap;
}
.district-name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.district-box:hover { background: rgba(255, 255, 255, 0.1); }
.district-box.active { background: rgba(255, 255, 255, 0.18); border-color: rgba(255, 255, 255, 0.4); }
.district-swatch {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  flex: none;
}
.district-count-badge {
  flex: none;
  margin-left: auto;
  font-family: "IBM Plex Mono", monospace;
  font-size: 0.72rem;
  color: rgba(255, 255, 255, 0.55);
}
.district-pct-badge {
  flex: none;
  min-width: 46px;
  margin-left: 4px;
  text-align: right;
  font-family: "IBM Plex Mono", monospace;
  font-size: 0.72rem;
  color: rgba(255, 255, 255, 0.55);
}
.district-lock-btn {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-left: 6px;
  background: transparent;
  border: none;
  color: rgba(255, 255, 255, 0.35);
  cursor: pointer;
  padding: 2px;
  border-radius: 4px;
}
.district-lock-btn:hover { color: rgba(255, 255, 255, 0.7); background: rgba(255, 255, 255, 0.08); }
.district-lock-btn.locked { color: var(--accent); }
.race-year-label {
  font-size: 0.7rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: rgba(255, 255, 255, 0.45);
  margin: 16px 0 6px;
}
.race-year-label:first-child { margin-top: 0; }
.race-box {
  display: flex;
  align-items: baseline;
  gap: 0.3em;
  white-space: nowrap;
  width: 100%;
  text-align: left;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.12);
  border-radius: 8px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-weight: 600;
  font-size: calc(0.82rem - 1px);
  padding: 10px 12px;
  margin-top: 6px;
  cursor: pointer;
}
.race-box:hover { background: rgba(255, 255, 255, 0.1); }
.race-grid { display: grid; grid-template-columns: repeat(6, 1fr); gap: 5px; margin-top: 6px; }
.race-grid[hidden] { display: none; }
.race-chip { margin-top: 0; padding: 6px 0; justify-content: center; text-align: center; }
.race-chip .race-margin { display: none; }
.race-box.party-dem { border-color: var(--dem); }
.race-box.party-rep { border-color: var(--rep); }
.race-box .race-label { flex: none; }
.race-box .race-margin { flex: none; font-weight: 700; }
.race-box .race-margin::before { content: "- "; }
.race-box.party-dem .race-margin { color: var(--dem); }
.race-box.party-rep .race-margin { color: var(--rep); }
.race-box.active .race-margin { color: inherit; }
.race-box.active.party-none {
  background: var(--accent);
  border-color: var(--accent);
  color: #1a1305;
}
.race-box.active.party-dem {
  background: var(--dem);
  border-color: var(--dem);
  color: #ffffff;
}
.race-box.active.party-rep {
  background: var(--rep);
  border-color: var(--rep);
  color: #ffffff;
}
#demo-list .race-box.active {
  border-color: #2ecc71;
  box-shadow: 0 0 0 1px #2ecc71;
}

#dock {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 22;
  display: flex;
  flex-direction: column;
}

#settings-panel {
  max-height: 0;
  overflow: hidden;
  opacity: 0;
  background: #000000;
  color: #ffffff;
  border-top: 1px solid rgba(255, 255, 255, 0.12);
  box-shadow: 0 -6px 20px rgba(20, 24, 31, 0.12);
  transition: max-height 0.22s cubic-bezier(.32,.72,0,1), opacity 0.16s ease;
}
#settings-panel.open { max-height: 65vh; opacity: 1; }
#settings-panel .inner {
  padding: 18px 24px;
  max-height: 65vh;
  overflow-y: auto;
}
#settings-panel h3 {
  margin: 0 0 4px;
  font-size: 0.72rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: rgba(255, 255, 255, 0.55);
}
.sources-lede {
  font-size: 0.88rem;
  line-height: 1.55;
  max-width: 62ch;
  margin: 10px 0 0;
}
.sources-lede a { color: var(--accent); }
.sources-list {
  margin: 10px 0 0;
  padding-left: 18px;
  font-size: 0.9rem;
  line-height: 1.6;
  max-width: 70ch;
}
.sources-list li { margin: 0 0 6px; }
.sources-list a { color: var(--accent); }
.sources-sub { margin: 18px 0 0; }
.sources-caveats {
  margin: 14px 0 0;
  padding-left: 0;
  font-size: 0.84rem;
  line-height: 1.6;
  color: rgba(255, 255, 255, 0.55);
  column-count: 3;
  column-width: 260px;
  column-gap: 36px;
}
.sources-caveats li {
  margin: 0 0 8px 18px;
  break-inside: avoid;
}
.sources-coverage {
  margin: 14px 0 0;
  font-size: 0.84rem;
  color: rgba(255, 255, 255, 0.55);
}
.sources-columns {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: 0 24px;
  margin-top: 8px;
  max-width: 780px;
}
.sources-county-row {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  padding: 4px 0;
  border-bottom: 1px solid rgba(255, 255, 255, 0.12);
  font-size: 0.82rem;
}
.sources-county-row .n {
  font-family: "IBM Plex Mono", monospace;
  font-variant-numeric: tabular-nums;
  color: rgba(255, 255, 255, 0.55);
}
.setting-row[hidden] { display: none; }
.setting-row {
  display: flex;
  align-items: center;
  gap: 16px;
  margin-top: 14px;
  max-width: 420px;
}
.setting-row label {
  font-size: 0.88rem;
  flex: none;
  width: 180px;
}
.setting-row input[type="range"] {
  flex: 1;
  accent-color: var(--accent);
}
.setting-row input[type="checkbox"] {
  flex: none;
  width: 15px;
  height: 15px;
  margin: 0;
  accent-color: var(--accent);
  cursor: pointer;
}
.setting-row select {
  flex: 1;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  color-scheme: dark;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.82rem;
  padding: 6px 8px;
}
.setting-row select option { background: #1e1f24; color: #ffffff; }
.setting-hint {
  max-width: 420px;
  margin-top: 6px;
  font-size: 0.72rem;
  color: rgba(255, 255, 255, 0.5);
}
.setting-row .value {
  font-family: "IBM Plex Mono", monospace;
  font-size: 0.8rem;
  width: 46px;
  text-align: right;
  color: rgba(255, 255, 255, 0.55);
}

#bottom-bar {
  background: #000000;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 18px;
  padding-bottom: calc(9px + env(safe-area-inset-bottom, 0px));
}
#bottom-bar .bar-menu {
  display: flex;
  align-items: center;
  gap: 4px;
}
.nav-item-btn {
  background: transparent;
  border: none;
  cursor: pointer;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-weight: 600;
  font-size: 0.72rem;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  padding: 9px 14px;
  border-radius: 6px;
}
.nav-item-btn:hover { background: rgba(255, 255, 255, 0.08); }
.nav-item-btn.active { background: rgba(255, 255, 255, 0.16); }
/* The centered "Exporting..." notice shown while a CSV / GeoJSON export is being prepared. */
#export-loading {
  position: fixed; inset: 0; z-index: 10000;
  display: flex; align-items: center; justify-content: center;
  background: rgba(0, 0, 0, 0.35);
}
#export-loading[hidden] { display: none; }
#export-loading .box {
  display: flex; align-items: center; gap: 12px;
  padding: 16px 24px; border-radius: 10px;
  background: #1b1d22; color: #fff; font-size: 0.95rem;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.5);
}
#export-loading .spin {
  width: 18px; height: 18px; border-radius: 50%;
  border: 3px solid rgba(255, 255, 255, 0.25); border-top-color: #fff;
  animation: export-spin 0.8s linear infinite;
}
@keyframes export-spin { to { transform: rotate(360deg); } }
/* The small pop-up above the Export button: just the two file types. */
.export-wrap { position: relative; display: inline-block; }
#export-menu {
  position: absolute;
  bottom: calc(100% + 14px);
  right: 0;
  min-width: 120px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px;
  background: #000000;
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 8px;
  box-shadow: 0 -6px 20px rgba(20, 24, 31, 0.3);
  z-index: 23;
}
#export-menu[hidden] { display: none; }
#export-menu button {
  background: transparent;
  border: none;
  cursor: pointer;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-weight: 600;
  font-size: 0.72rem;
  letter-spacing: 0.05em;
  text-align: left;
  padding: 9px 14px;
  border-radius: 6px;
}
#export-menu button:hover { background: rgba(255, 255, 255, 0.12); }
#export-menu button:disabled { opacity: 0.6; cursor: default; }
#bottom-bar input[type="text"] {
  background: rgba(255, 255, 255, 0.08);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.78rem;
  padding: 7px 10px;
  width: 160px;
  transition: border-color 0.15s ease;
}
#bottom-bar input[type="text"]::placeholder { color: rgba(255, 255, 255, 0.4); }
#bottom-bar input[type="text"].input-error { border-color: #C93135; }

#unsaved-modal, #shot-modal {
  position: fixed;
  inset: 0;
  z-index: 40;
  background: rgba(15, 18, 24, 0.55);
  display: flex;
  align-items: center;
  justify-content: center;
}
#unsaved-modal[hidden], #shot-modal[hidden] { display: none; }
#unsaved-modal-box, #shot-modal-box {
  width: 340px;
  max-width: 90vw;
  background: #1e1f24;
  color: #ffffff;
  border-radius: 12px;
  padding: 22px;
  box-shadow: 0 12px 40px rgba(0, 0, 0, 0.4);
}
#shot-modal-box { width: 380px; }
.shot-field { margin-bottom: 16px; }
.shot-field-label { display: block; font-size: 0.68rem; letter-spacing: 0.07em; text-transform: uppercase; color: rgba(255, 255, 255, 0.5); margin-bottom: 8px; }
.shot-choice { display: flex; flex-wrap: wrap; gap: 8px 18px; font-size: 0.86rem; margin-bottom: 8px; }
.shot-choice input:disabled + span, .shot-choice label.disabled { opacity: 0.4; cursor: default; }
.shot-check { display: flex; align-items: center; gap: 6px; font-size: 0.86rem; margin-top: 10px; cursor: pointer; }
#shot-area-field[hidden] { display: none; }
.shot-choice label { display: flex; align-items: center; gap: 6px; cursor: pointer; }
#shot-area-select, .shot-layer-select {
  width: 100%;
  background: rgba(255, 255, 255, 0.08);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.82rem;
  padding: 8px 10px;
}
#shot-area-select option, .shot-layer-select option { background: #1e1f24; color: #ffffff; }
.shot-layer-select { margin-top: 8px; }
.shot-layer-select:first-of-type { margin-top: 0; }
.shot-layer-select[hidden] { display: none; }
#shot-view-choice { margin-top: 10px; margin-bottom: 0; }
#shot-view-choice[hidden] { display: none; }
#unsaved-modal-box h3, #shot-modal-box h3 { margin: 0 0 10px; font-size: 1.02rem; }
#unsaved-modal-box p, #shot-modal-box p {
  margin: 0 0 18px;
  font-size: 0.86rem;
  color: rgba(255, 255, 255, 0.7);
  line-height: 1.5;
}
.unsaved-modal-actions { display: flex; flex-direction: column; gap: 8px; }
.unsaved-modal-actions button {
  width: 100%;
  border-radius: 8px;
  padding: 10px 12px;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.82rem;
  font-weight: 600;
  cursor: pointer;
  border: 1px solid rgba(255, 255, 255, 0.18);
  background: rgba(255, 255, 255, 0.06);
  color: #ffffff;
}
.unsaved-modal-actions button:hover { background: rgba(255, 255, 255, 0.14); }
#unsaved-save-btn, #shot-go-btn { background: var(--accent); border-color: var(--accent); color: #1a1305; margin-top: 0; }
#unsaved-save-btn:hover, #shot-go-btn:hover { filter: brightness(1.08); background: var(--accent); }

#backdrop {
  position: fixed;
  inset: 0;
  background: rgba(15, 18, 24, 0.14);
  z-index: 19;
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.18s ease;
}
#backdrop.open { opacity: 1; pointer-events: auto; }

#debug-hud {
  position: fixed;
  left: 8px;
  bottom: 58px;   /* kept just above the bottom menu (and any panel opened from it) by placeDebugHud */
  max-height: calc(100vh - 80px);
  overflow: hidden;
  z-index: 200;
  padding: 6px 9px;
  border-radius: 6px;
  background: rgba(0, 0, 0, 0.78);
  color: #7CFC9A;
  font: 11px/1.45 "IBM Plex Mono", Consolas, monospace;
  white-space: pre;
  pointer-events: none;
}
#debug-hud[hidden] { display: none; }
.tool-btn { background: rgba(255, 255, 255, 0.1); border: 0; border-radius: 6px; color: #ffffff; font: inherit; font-size: 0.82rem; padding: 7px 12px; cursor: pointer; }
.tool-btn:hover:not(:disabled) { background: rgba(255, 255, 255, 0.2); }
.tool-btn:disabled { opacity: 0.4; cursor: default; }
.tool-actions { margin-top: 10px; }
.tool-result { margin-top: 10px; min-height: 1.3em; font-size: 0.84rem; color: rgba(255, 255, 255, 0.85); }
.tool-nav { display: flex; align-items: center; gap: 12px; margin-top: 10px; font-size: 0.84rem; }
.debug-row { display: flex; align-items: center; gap: 10px; font-size: 0.88rem; padding: 6px 0; }
.debug-row input { width: auto; }
#home-settings-btn {
  position: absolute;
  left: 20px;
  bottom: 16px;
  z-index: 2;
  background: transparent;
  border: 1px solid rgba(128, 128, 128, 0.45);
  border-radius: 6px;
  color: inherit;
  cursor: pointer;
  font-family: "IBM Plex Sans", sans-serif;
  font-weight: 600;
  font-size: 0.72rem;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  padding: 8px 14px;
  opacity: 0.75;
}
#home-settings-btn:hover { opacity: 1; }
#home-settings-box {
  position: absolute;
  left: 20px;
  bottom: 56px;
  z-index: 3;
  background: #000000;
  color: #ffffff;
  border-radius: 8px;
  padding: 12px 16px;
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.3);
}
#home-settings-box[hidden] { display: none; }
#home-settings-box h3 { margin: 0 0 4px; font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.06em; color: rgba(255, 255, 255, 0.55); }

#home-screen {
  position: fixed;
  inset: 0;
  z-index: 30;
  display: flex;
  background: var(--bg);
}
#home-screen[hidden] { display: none; }
.home-hero {
  flex: 1;
  display: flex;
  flex-direction: column;
  padding: 60px;
  overflow-y: auto;
}
.home-hero h1 {
  font-size: 2.4rem;
  margin: 0 0 8px;
  color: var(--text);
}
.home-hero .home-tagline {
  font-size: 1rem;
  color: var(--text-dim);
  margin: 0;
  line-height: 1.55;
}
.home-hero-bar {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 12px 24px;
  margin: 0 0 32px;
}
.home-maps-filters { display: flex; gap: 8px; margin-left: auto; }
.home-maps-filters input, .home-maps-filters select {
  font-family: inherit;
  font-size: 0.84rem;
  color: var(--text);
  background: transparent;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 10px;
}
.home-maps-filters input { width: 300px; max-width: 100%; }
.home-maps-filters button, .home-tag-add {
  font-family: inherit;
  font-size: 0.84rem;
  color: var(--text);
  background: transparent;
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 6px 10px;
  cursor: pointer;
}
.home-tag-add { font-size: 0.74rem; padding: 2px 8px; color: var(--text-dim); border-style: dashed; margin: 0 4px 4px 0; }
.home-tag-add:hover { color: var(--text); }
.home-tag-input { font-family: inherit; font-size: 0.74rem; width: 110px; padding: 2px 6px; color: var(--text); background: transparent; border: 1px solid var(--border); border-radius: 6px; }
.home-tag-name { cursor: pointer; }
.home-tag-name:hover { text-decoration: underline; }
.home-map-tags { white-space: normal; }
.home-tag-chip {
  display: inline-flex; align-items: center; gap: 4px;
  font-size: 0.74rem; line-height: 1;
  padding: 3px 4px 3px 8px; margin: 0 4px 4px 0;
  border: 1px solid var(--border); border-radius: 999px;
  color: var(--text);
}
.home-tag-chip button {
  font: inherit; color: var(--text-dim); background: transparent; border: 0; cursor: pointer; padding: 0 3px;
}
.home-tag-chip button:hover { color: var(--text); }
.home-maps-filters select option { color: #000000; }
.home-maps-table th.home-sort { cursor: pointer; user-select: none; }
.home-maps-table th.home-sort:hover { color: var(--text); }
.home-maps-table th.home-sort.on { color: var(--text); }
.home-maps-table .home-empty { cursor: default; color: var(--text-dim); text-align: center; }
.home-maps-table tbody tr.home-empty-row:hover { background: transparent; }
.home-maps-table-wrap { flex: 1; width: 100%; }
.home-maps-table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
.home-maps-table th {
  text-align: left;
  font-size: 0.68rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-dim);
  padding: 0 10px 8px;
  border-bottom: 1px solid var(--border);
}
.home-maps-table td {
  padding: 10px;
  border-bottom: 1px solid var(--border);
  color: var(--text);
}
.home-maps-table tbody tr { cursor: pointer; }
.home-maps-table tbody tr:hover { background: rgba(185, 134, 46, 0.08); }
.home-maps-table .home-map-name { font-weight: 600; }
.home-maps-table .home-map-delete {
  background: transparent;
  border: none;
  color: var(--text-dim);
  font-size: 0.72rem;
  text-transform: uppercase;
  letter-spacing: 0.03em;
  cursor: pointer;
  padding: 4px 6px;
}
.home-maps-table .home-map-delete:hover { color: #a0262a; }
.home-maps-table .home-map-share {
  background: transparent;
  border: none;
  color: var(--text-dim);
  font-size: 0.72rem;
  text-transform: uppercase;
  letter-spacing: 0.03em;
  cursor: pointer;
  padding: 4px 6px;
}
.home-maps-table .home-map-share:hover { color: var(--accent); }
#home-panel {
  width: 320px;
  flex: none;
  background: #1e1f24;
  color: #ffffff;
  padding: 24px 20px;
  overflow-y: auto;
  box-shadow: -2px 0 10px rgba(20, 24, 31, 0.12);
}
#home-panel .eyebrow {
  font-size: 0.68rem;
  text-transform: uppercase;
  letter-spacing: 0.07em;
  color: rgba(255, 255, 255, 0.5);
  margin-bottom: 10px;
}
.district-controls select option {
  background: #1e1f24;
  color: #ffffff;
}
.district-controls select {
  color-scheme: dark;
  width: 100%;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.82rem;
  padding: 6px 8px;
}
.home-primary-btn {
  display: block;
  width: 100%;
  background: var(--accent);
  border: none;
  color: #1a1305;
  font-family: "IBM Plex Sans", sans-serif;
  font-weight: 700;
  font-size: 0.86rem;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  padding: 11px 12px;
  border-radius: 8px;
  cursor: pointer;
  margin-top: 4px;
}
.home-primary-btn:hover { filter: brightness(1.08); }
#home-create-btn { background: #7c5cbf; color: #ffffff; }
#home-import-btn { background: rgba(255, 255, 255, 0.1); color: #ffffff; margin-top: 10px; }
#home-import-btn[hidden] { display: none; }
#home-import-note { margin-top: 6px; font-size: 12px; color: rgba(255, 255, 255, 0.55); text-align: center; }
#home-import-note[hidden] { display: none; }
#readonly-banner {
  position: fixed;
  top: 10px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 40;
  display: flex;
  align-items: center;
  gap: 12px;
  max-width: min(640px, calc(100vw - 32px));
  background: #1e1f24;
  color: #ffffff;
  border: 1px solid rgba(255, 255, 255, 0.25);
  border-radius: 10px;
  padding: 8px 12px;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.78rem;
  line-height: 1.35;
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.35);
}
#readonly-banner[hidden] { display: none; }
#readonly-banner.flash { border-color: var(--accent); }
#readonly-banner button {
  flex: none;
  background: var(--accent);
  border: none;
  color: #1a1305;
  font-family: "IBM Plex Sans", sans-serif;
  font-weight: 700;
  font-size: 0.74rem;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  padding: 7px 10px;
  border-radius: 6px;
  cursor: pointer;
}
.account-note { margin: 14px 0 0; font-size: 0.7rem; line-height: 1.45; color: rgba(255, 255, 255, 0.45); }

#stats-page, #pstats-page {
  position: fixed;
  inset: 0;
  z-index: 26;
  display: flex;
  flex-direction: column;
  background: #1e1f24;
  color: #ffffff;
}
#stats-page[hidden], #pstats-page[hidden] { display: none; }
#pstats-table { font-size: 0.86rem; }
#pstats-table th { cursor: default; padding: 6px 8px; }
#pstats-table td { padding: 8px; }
.pstats-divider { align-self: stretch; width: 1px; min-height: 26px; margin: 0 6px; background: rgba(255, 255, 255, 0.18); }
#pstats-table tbody tr { cursor: pointer; }
#pstats-table tbody tr.on { background: rgba(255, 255, 255, 0.12); }
#pstats-table tr.pstats-sub td { color: rgba(255, 255, 255, 0.6); }
#pstats-table tbody tr.pstats-base { font-weight: 600; }
#pstats-table tr.pstats-sub td:first-child { padding-left: 28px; }
#pstats-table .stats-dot, .pstats-legend .stats-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; }
.pstats-legend { display: flex; flex-wrap: wrap; gap: 6px 18px; margin-bottom: 10px; font-size: 0.78rem; color: rgba(255, 255, 255, 0.7); }
#pstats-chart { display: block; width: 100%; height: auto; }
#pstats-chart[hidden] { display: none; }
#pstats-chart text { font-family: "IBM Plex Sans", sans-serif; }
.stats-header {
  display: flex;
  align-items: center;
  gap: 18px;
  padding: 14px 24px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.12);
}
.stats-header h2 { margin: 0; font-size: 1.1rem; }
.stats-back-btn {
  background: rgba(255, 255, 255, 0.08);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 8px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.82rem;
  font-weight: 600;
  padding: 8px 14px;
  cursor: pointer;
}
.stats-back-btn:hover { background: rgba(255, 255, 255, 0.16); }
.stats-body { flex: 1; overflow-y: auto; padding: 24px; }
.stats-card {
  max-width: none;
  margin: 0 0 24px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.1);
  border-radius: 12px;
  padding: 20px 22px;
}
.stats-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 18px;
}
.stats-card h3 { margin: 0; font-size: 0.95rem; }
.stats-controls { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.stats-controls label { font-size: 0.78rem; color: rgba(255, 255, 255, 0.7); }
.stats-controls select {
  color-scheme: dark;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.82rem;
  padding: 6px 8px;
}
.stats-controls select option { background: #1e1f24; color: #ffffff; }
#lean-wrap { position: relative; margin-top: 30px; }
#lean-flip {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 0;
  margin-left: -1.5px;
  border-left: 3px solid #000000;
  z-index: 2;
  pointer-events: none;
}
#lean-flip[hidden] { display: none; }
#lean-flip-label {
  position: absolute;
  top: -22px;
  left: 1.5px;
  transform: translateX(-50%);
  white-space: nowrap;
  font-size: 0.72rem;
  font-weight: 600;
  color: #ffffff;
}
#lean-chart {
  display: flex;
  width: 100%;
  height: 150px;
  border-radius: 6px;
  overflow: hidden;
}
.lean-sliver { flex: 1 1 0; min-width: 0; height: 100%; cursor: default; }
.lean-sliver:hover { outline: 2px solid #ffffff; outline-offset: -2px; }
.lean-axis {
  display: flex;
  justify-content: space-between;
  margin-top: 8px;
  font-size: 0.72rem;
  font-weight: 600;
}
.lean-axis[hidden] { display: none; }
.lean-readout { margin-top: 14px; min-height: 1.4em; font-size: 0.86rem; color: rgba(255, 255, 255, 0.85); }
.lean-summary { margin-top: 10px; font-size: 0.8rem; color: rgba(255, 255, 255, 0.55); }
.stats-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 24px; align-items: start; }
.stats-gcol { min-width: 0; }
.stats-card[hidden] { display: none; }
@media (max-width: 1000px) { .stats-grid { grid-template-columns: minmax(0, 1fr); } }
.stats-controls input[type="number"] {
  color-scheme: dark;
  width: 64px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.82rem;
  padding: 6px 8px;
}
#pop-chart { width: 100%; height: 150px; margin-top: 14px; display: block; }
#pop-chart rect { cursor: default; }
#pop-chart rect:hover { stroke: #ffffff; stroke-width: 2px; vector-effect: non-scaling-stroke; }
.stats-scroll { max-height: 300px; overflow-y: auto; margin-top: 6px; }
.stats-table { width: 100%; border-collapse: collapse; font-size: 0.8rem; color: rgba(255, 255, 255, 0.85); }
.stats-table th { position: sticky; top: 0; background: #1e1f24; text-align: right; font-weight: 600; font-size: 0.72rem; color: rgba(255, 255, 255, 0.6); padding: 4px 6px; cursor: pointer; user-select: none; }
.stats-table th:first-child, .stats-table td:first-child { text-align: left; }
.stats-table th.on { color: #ffffff; }
.stats-table td { text-align: right; padding: 3px 6px; font-variant-numeric: tabular-nums; }
.stats-table tbody tr:hover { background: rgba(255, 255, 255, 0.06); }
.stats-extra { display: flex; gap: 24px; }
.stats-foot { margin-top: 18px; }
.stats-col { flex: 1 1 0; min-width: 0; }
.stats-divider { height: 1px; margin: 6px 0; background: rgba(255, 255, 255, 0.15); }
.stats-col h4 { margin: 0 0 8px; font-size: 0.82rem; font-weight: 600; color: rgba(255, 255, 255, 0.85); }
.stats-col h4 + .stats-sub { margin-top: -4px; }
.stats-sub { font-size: 0.72rem; color: rgba(255, 255, 255, 0.45); margin: 12px 0 6px; }
.stats-row { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 3px 0; font-size: 0.82rem; color: rgba(255, 255, 255, 0.85); }
.stats-row .stats-n { font-variant-numeric: tabular-nums; font-weight: 600; }
.stats-row.zero { color: rgba(255, 255, 255, 0.35); }
.stats-row .stats-dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 7px; }
/* Block splitting controls */
.paint-by-row .district-tool-toggle { flex-wrap: wrap; }
#block-done { width:100%; padding:8px; margin-top:8px; background:rgba(255,255,255,0.06); color:rgba(255,255,255,0.8); border:0; border-radius:6px; font:inherit; font-size:12px; cursor:pointer; }
#block-done:hover { background:rgba(255,255,255,0.14); color:#ffffff; }
#block-done[hidden], #editor-status[hidden] { display:none; }
.editor-history { display:flex; gap:6px; margin:10px 0; }
.editor-history button { flex:1; padding:8px; border:0; border-radius:6px; background:rgba(255,255,255,0.06); color:rgba(255,255,255,0.8); font:inherit; font-size:12px; cursor:pointer; }
.editor-history button:hover:not(:disabled) { background:rgba(255,255,255,0.14); color:#ffffff; }
.editor-history button:disabled { opacity:.35; cursor:default; }
#editor-status { position:absolute; bottom:65px; left:16px; z-index:6; max-width:min(520px,calc(100% - 32px)); padding:10px 14px; border-radius:6px; background:#1e1f24; color:#fff; font:13px system-ui; box-shadow:0 2px 12px #0005; pointer-events:none; }
#editor-status.error { background:#742e31; }
</style>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500&display=swap">

<div id="home-screen">
  <button id="home-settings-btn" type="button">Settings</button>
  <div id="home-settings-box" hidden>
    <h3>Settings</h3>
    <label class="debug-row"><input type="checkbox" class="debug-toggle"> Debug mode (FPS / memory)</label>
    <label class="debug-row"><input type="checkbox" class="border-diag-toggle"> Border diagnostics (color-coded)</label>
    <label class="debug-row"><input type="checkbox" class="border-pic-toggle"> Show border picture (needs diagnostics)</label>
  </div>
  <div class="home-hero">
    <h1>ElectionCord's Civitas</h1>
    <div class="home-hero-bar">
      <p class="home-tagline">The Ultimate Redistricting and Election Analyzing Tool</p>
      <div class="home-maps-filters">
        <input type="search" id="home-search" placeholder="Search maps by name or tag" aria-label="Search maps by name or tag" autocomplete="off">
        <select id="home-filter-state" aria-label="Filter maps by state"></select>
      </div>
    </div>
    <div class="home-maps-table-wrap">
      <table class="home-maps-table">
        <thead>
          <tr><th class="home-sort" data-sort="name" title="Sort by name">Name</th><th class="home-sort" data-sort="state" title="Sort by state">State</th><th>Tags</th><th>Districts</th><th class="home-sort" data-sort="updated" title="Sort by when the map was last saved">Last Saved</th><th></th></tr>
        </thead>
        <tbody id="home-maps-tbody"></tbody>
      </table>
    </div>
  </div>
  <div id="home-panel">
    <div class="eyebrow">New Map</div>
    <div class="district-controls">
      <label for="home-state-select">State</label>
      <select id="home-state-select"></select>
    </div>
    <div class="district-controls">
      <label for="home-geo-select">Geography</label>
      <select id="home-geo-select"></select>
    </div>
    <div class="district-controls">
      <label for="home-district-count">Number of districts</label>
      <div class="district-count-row">
        <button id="home-count-minus" type="button">&minus;</button>
        <input type="number" id="home-district-count" min="0" max="1000" value="52">
        <button id="home-count-plus" type="button">+</button>
      </div>
      <div class="district-ideal" id="home-ideal" hidden></div>
    </div>
    <div class="district-controls">
      <label for="home-pop-baseline">Population (Year)</label>
      <select id="home-pop-baseline">
        <option value="pop20">2020 Census</option>
        <option value="pop">2024 ACS (5-year)</option>
      </select>
    </div>
    <div class="district-controls" id="home-preset-row" hidden>
      <label for="home-preset-select">Preset</label>
      <select id="home-preset-select"></select>
    </div>
    <button class="home-primary-btn" id="home-create-btn" type="button">Create Map</button>
    <button class="home-primary-btn" id="home-import-btn" type="button" hidden>Open map file&hellip;</button>
    <div class="home-import-note" id="home-import-note" hidden>Opens Civitas maps and district GeoJSON from DRA or Redistricter (pick the state and geography above first).</div>
    <input type="file" id="home-import-file" accept=".geojson,.civitasmap,.json" hidden>
  </div>
</div>

<div id="app-view" hidden>
<div id="readonly-banner" hidden>
  <span id="readonly-text"></span>
  <button type="button" id="readonly-copy">Save a copy</button>
</div>
<button class="sidebar-toggle" id="toggle-district-sidebar" type="button" aria-label="Toggle districts panel"></button>
<div id="district-sidebar">
  <div class="sidebar-content">
    <div class="eyebrow">Districts</div>
    <div class="district-controls">
      <label for="district-count-input">Number of districts</label>
      <div class="district-count-row">
        <button id="district-count-minus" type="button">&minus;</button>
        <input type="number" id="district-count-input" min="0" max="1000" value="0">
        <button id="district-count-plus" type="button">+</button>
      </div>
      <div class="district-ideal" id="district-ideal" hidden></div>
    </div>
    <div class="district-controls">
      <label for="pop-baseline-select">Population (Year)</label>
      <select id="pop-baseline-select">
        <option value="pop20">2020 Census</option>
        <option value="pop">2024 ACS (5-year)</option>
      </select>
    </div>
    <div class="district-mode-toggle">
      <button class="district-mode-btn active" id="district-mode-by-district" type="button">By District</button>
      <button class="district-mode-btn" id="district-mode-by-lean" type="button">By Map Layer</button>
    </div>
    <div id="district-list"></div>
    <hr class="district-divider">
    <div class="eyebrow">Map Layers</div>
    <button class="district-box layer-btn" id="layer-elections" type="button">Elections</button>
    <button class="district-box layer-btn" id="layer-demographics" type="button">Demographics</button>
    <hr class="district-divider">
    <div class="eyebrow">Tools</div>
    <div class="district-tool-toggle">
      <button class="district-tool-btn active" id="tool-cursor" type="button" title="Cursor: pan and inspect" aria-label="Cursor">
        <svg viewBox="0 0 20 20" width="16" height="16"><polygon points="4,3 4,16 7.5,12.8 10,18 12,17 9.7,12 15,12" fill="currentColor"/></svg>
      </button>
      <button class="district-tool-btn" id="tool-paint" type="button" title="Paint: assign precincts to the selected district" data-geo-title="Paint: assign {units} to the selected district" aria-label="Paint">
        <svg viewBox="0 0 20 20" width="16" height="16" fill="currentColor"><path d="M10 3 C10 3 5 9 5 12 a5 5 0 0 0 10 0 C15 9 10 3 10 3 Z"/></svg>
      </button>
      <button class="district-tool-btn" id="tool-eraser" type="button" title="Eraser: unassign precincts" data-geo-title="Eraser: unassign {units}" aria-label="Eraser">
        <svg viewBox="0 0 20 20" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="14" height="8" rx="1.5" transform="rotate(-20 10 10)"></rect><line x1="3" y1="10" x2="17" y2="10" transform="rotate(-20 10 10)"></line></svg>
      </button>
    </div>
    <div class="brush-size-row" id="brush-size-row" hidden>
      <div class="paint-by-label">Brush Size: <span id="brush-size-value">Single</span></div>
      <input type="range" id="brush-size" min="0" max="150" value="0">
    </div>
    <div class="paint-by-row">
      <div class="paint-by-label">Color By</div>
      <div class="district-tool-toggle">
        <button class="district-tool-btn" id="paintby-block" type="button" title="Click a precinct or block group to open its census blocks, then paint the blocks one at a time">Block</button>
        <button class="district-tool-btn active" id="paintby-unit" type="button" data-geo-text="{Unit}">Precinct</button>
        <button class="district-tool-btn" id="paintby-county" type="button">County</button>
      </div>
    </div>
    <button id="block-done" type="button" hidden>Close Split Block Group</button>
    <div class="editor-history"><button id="editor-undo" type="button" disabled>↶ Undo</button><button id="editor-redo" type="button" disabled>↷ Redo</button></div>
    <label class="district-checkbox-row">
      <input type="checkbox" id="drag-paint" checked>
      <span data-geo-text="Drag to paint/erase {units}">Drag to paint/erase precincts</span>
    </label>
    <label class="district-checkbox-row">
      <input type="checkbox" id="show-county-borders">
      <span>Show county borders</span>
    </label>
    <label class="district-checkbox-row">
      <input type="checkbox" id="show-city-borders">
      <span>Show city borders</span>
    </label>
    <div class="district-divider"></div>
    <label class="district-checkbox-row">
      <input type="checkbox" id="show-county-results">
      <span>Show county results</span>
    </label>
    <label class="district-checkbox-row">
      <input type="checkbox" id="show-city-results">
      <span>Show city results</span>
    </label>
    <div class="district-divider"></div>
    <label class="district-checkbox-row">
      <input type="checkbox" id="highlight-district">
      <span>Highlight selected district</span>
    </label>
    <label class="district-checkbox-row">
      <input type="checkbox" id="show-units-in-district">
      <span data-geo-text="Show {units} on selected district">Show precincts on selected district</span>
    </label>
  </div>
</div>

<div id="race-sidebar" class="collapsed">
  <div class="sidebar-content">
    <div class="eyebrow">Elections</div>
    <div class="district-mode-toggle">
      <button class="district-mode-btn active" id="election-view-margin" type="button">Margin</button>
      <button class="district-mode-btn" id="election-view-turnout" type="button">Turnout</button>
    </div>
    <button class="race-box party-none" id="shift-box" type="button"><span class="race-label">Shift</span></button>
    <div id="shift-panel" hidden>
      <label for="shift-from">From</label>
      <select id="shift-from"></select>
      <label for="shift-to">To</label>
      <select id="shift-to"></select>
    </div>
    <div id="race-list"></div>
  </div>
</div>
<div id="demo-sidebar" class="collapsed">
  <div class="sidebar-content">
    <div class="eyebrow">Demographics</div>
    <div class="district-controls">
      <label for="demo-year-select">Year</label>
      <select id="demo-year-select">
        <option value="2024">2024</option>
        <option value="2020">2020</option>
      </select>
    </div>
    <div id="demo-list">
      <div class="race-year-label">Population</div>
    </div>

  </div>
</div>

<button class="sidebar-toggle" id="toggle-layer-sidebar" type="button" aria-label="Toggle the elections / demographics panel" hidden></button>
<div id="stage">
  <canvas id="map"></canvas>
  <canvas id="hover-overlay"></canvas>
  <div id="editor-status" role="status" aria-live="polite" hidden></div>
  <div id="loading">Loading precincts&hellip;</div>
  <div id="basemap-attribution"><a href="https://openfreemap.org" target="_blank" rel="noopener">OpenFreeMap</a> <a href="https://www.openmaptiles.org/" target="_blank" rel="noopener">&copy; OpenMapTiles</a> Data from <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a></div>
</div>

<button class="sidebar-toggle" id="toggle-detail-sidebar" type="button" aria-label="Toggle detail panel"></button>
<div id="detail-sidebar">
  <div class="sidebar-content">
    <div class="eyebrow">District</div>
    <div id="district-info-box">
      <div class="placeholder" id="district-placeholder">Select a district to see its totals.</div>
      <div id="district-detail" hidden>
        <div class="district-name-row">
          <span class="precinct-id" id="di-name"></span>
          <input type="text" class="district-name-input" id="di-name-input" maxlength="40" hidden>
          <button class="district-rename-btn" id="di-rename-btn" type="button" title="Rename district" aria-label="Rename district">
            <svg viewBox="0 0 20 20" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12.5 3.5 L16.5 7.5 L7 17 L3 17.5 L3.5 13.5 Z"></path></svg>
          </button>
        </div>
        <div id="di-desc" hidden></div>
        <div class="stat-row" id="di-dem-row"><span class="dem-text" id="di-dem-name"></span><span class="n"><span id="di-dem"></span> <span class="pct" id="di-dem-pct"></span></span></div>
        <div class="stat-row" id="di-rep-row"><span class="rep-text" id="di-rep-name"></span><span class="n"><span id="di-rep"></span> <span class="pct" id="di-rep-pct"></span></span></div>
        <div class="stat-row" id="di-other-row"><span class="other-text">Other</span><span class="n"><span id="di-other"></span> <span class="pct" id="di-other-pct"></span></span></div>
        <div class="stat-row" id="di-rest-row" hidden><span class="other-text">Other</span><span class="n"><span id="di-rest"></span> <span class="pct" id="di-rest-pct"></span></span></div>
        <div class="stat-row" id="di-margin-row"><span>Margin</span><span class="n" id="di-margin"></span></div>
        <div class="stat-row" id="di-turnout-row" hidden><span>Turnout (VAP)</span><span class="n"><span id="di-turnout"></span></span></div>
        <div class="stat-row" id="di-shift-row" hidden><span id="di-shift-label"></span><span class="n" id="di-shift"></span></div>
        <div class="stat-row" id="di-shiftft-row" hidden><span>From &rarr; To</span><span class="n" id="di-shiftft"></span></div>
        <div class="stat-row" id="di-shiftA-row" hidden><span id="di-shiftA-label"></span><span class="n" id="di-shiftA"></span></div>
        <div class="stat-row" id="di-shiftAr-row" hidden><span>Raw Margin</span><span class="n" id="di-shiftAr"></span></div>
        <div class="stat-row" id="di-shiftB-row" hidden><span id="di-shiftB-label"></span><span class="n" id="di-shiftB"></span></div>
        <div class="stat-row" id="di-shiftBr-row" hidden><span>Raw Margin</span><span class="n" id="di-shiftBr"></span></div>
        <div class="stat-row"><span id="di-pop-label"></span><span class="n" id="di-pop"></span></div>
      </div>
    </div>
    <label class="district-checkbox-row">
      <input type="checkbox" id="hover-district">
      <span>Show hovered district</span>
    </label>
    <hr class="district-divider">
    <div class="eyebrow" id="detail-heading" data-geo-text="{Unit}">Precinct</div>
    <div id="detail-box">
      <div class="placeholder" id="placeholder" data-geo-text="Hover or tap a {unit}.">Hover or tap a precinct.</div>
      <div id="detail" hidden>
        <div class="precinct-id" id="d-precinct"></div>
        <div class="county-name" id="d-county"></div>
        <div class="district-line" id="d-district" hidden></div>
        <div class="stat-row" id="d-dem-row"><span class="dem-text" id="d-dem-name"></span><span class="n"><span id="d-dem"></span> <span class="pct" id="d-dem-pct"></span></span></div>
        <div class="stat-row" id="d-rep-row"><span class="rep-text" id="d-rep-name"></span><span class="n"><span id="d-rep"></span> <span class="pct" id="d-rep-pct"></span></span></div>
        <div class="stat-row" id="d-other-row"><span class="other-text">Other</span><span class="n"><span id="d-other"></span> <span class="pct" id="d-other-pct"></span></span></div>
        <div class="stat-row" id="d-rest-row" hidden><span class="other-text">Other</span><span class="n"><span id="d-rest"></span> <span class="pct" id="d-rest-pct"></span></span></div>
        <div class="stat-row" id="d-margin-row"><span>Margin</span><span class="n" id="d-margin"></span></div>
        <div class="stat-row" id="d-turnout-row" hidden><span>Turnout (VAP)</span><span class="n"><span id="d-turnout"></span></span></div>
        <div class="stat-row" id="d-shift-row" hidden><span id="d-shift-label"></span><span class="n" id="d-shift"></span></div>
        <div class="stat-row" id="d-shiftft-row" hidden><span>From &rarr; To</span><span class="n" id="d-shiftft"></span></div>
        <div class="stat-row" id="d-shiftA-row" hidden><span id="d-shiftA-label"></span><span class="n" id="d-shiftA"></span></div>
        <div class="stat-row" id="d-shiftAr-row" hidden><span>Raw Margin</span><span class="n" id="d-shiftAr"></span></div>
        <div class="stat-row" id="d-shiftB-row" hidden><span id="d-shiftB-label"></span><span class="n" id="d-shiftB"></span></div>
        <div class="stat-row" id="d-shiftBr-row" hidden><span>Raw Margin</span><span class="n" id="d-shiftBr"></span></div>
        <div class="stat-row"><span id="d-pop-label"></span><span class="n" id="d-pop"></span></div>
        <div class="stat-row" id="d-layer-row" hidden><span id="d-layer-label"></span><span class="n" id="d-layer"></span></div>
      </div>
    </div>
    <div id="legend-box">
      <div id="legend-pop" hidden>
        <div class="eyebrow" id="legend-pop-title">Population</div>
        <div id="legend-pop-bars">
        <div class="legend-scale-label" id="legend-pop-scale-label" data-geo-text="{Unit} population">Precinct population</div>
        <div class="legend-bar-pop"></div>
        <div class="legend-ticks"><span id="legend-pop-lo"></span><span id="legend-pop-mid"></span><span id="legend-pop-hi"></span></div>
        <div id="legend-dpop-block">
        <div class="legend-scale-label" id="legend-dpop-scale-label">District population</div>
        <div class="legend-bar-pop"></div>
        <div class="legend-ticks"><span id="legend-dpop-lo"></span><span id="legend-dpop-mid"></span><span id="legend-dpop-hi"></span></div>
        </div>
        </div>
        <div id="legend-cat" hidden></div>
      </div>
      <div id="legend-election">
      <div class="eyebrow" id="legend-title">President 2024 &middot; margin</div>
      <div id="legend-shift" hidden></div>
      <div id="legend-turnout" hidden>
        <div class="legend-scale-label">Turnout (votes &divide; voting age population)</div>
        <div class="legend-bar-pop"></div>
        <div class="legend-ticks"><span id="legend-turnout-lo"></span><span id="legend-turnout-mid"></span><span id="legend-turnout-hi"></span></div>
      </div>
      <div id="legend-margin">
      <div id="legend-margin-three" hidden></div>
      <div id="legend-margin-two">
      <div class="legend-scale-label" data-geo-text="{Unit} margin">Precinct margin</div>
      <div class="legend-bar"></div>
      <div class="legend-ticks"><span>-100</span><span>-50</span><span>Even</span><span>+50</span><span>+100</span></div>
      <div class="legend-scale-label">District margin</div>
      <div class="legend-bar"></div>
      <div class="legend-ticks"><span>-30</span><span>-15</span><span>Even</span><span>+15</span><span>+30</span></div>
      <div class="legend-names"><span id="legend-rep-short">Trump</span><span id="legend-dem-short">Harris</span></div>
      </div>
      </div>
      </div>
    </div>
  </div>
</div>

<div id="backdrop"></div>
<div id="dock">
  <div id="settings-panel" role="region" aria-label="Map settings and sources">
    <div class="inner">
      <div id="panel-map-settings">
        <div class="settings-columns">
        <div class="settings-column">
        <div class="setting-row">
          <label for="border-slider" data-geo-text="{Unit} Border Width">Precinct Border Width</label>
          <input type="range" id="border-slider" min="0" max="2.4" step="0.05" value="0.15">
          <span class="value" id="border-value">0.15px</span>
        </div>
        <div class="setting-row">
          <label for="district-border-slider">District Border Width</label>
          <input type="range" id="district-border-slider" min="0" max="2.4" step="0.05" value="1">
          <span class="value" id="district-border-value">1px</span>
        </div>
        <div class="setting-row">
          <label for="county-border-slider">County Border Width</label>
          <input type="range" id="county-border-slider" min="0" max="2.4" step="0.05" value="0.5">
          <span class="value" id="county-border-value">0.50px</span>
        </div>
        <div class="setting-row">
          <label for="city-border-slider">City Border Width</label>
          <input type="range" id="city-border-slider" min="0" max="2.4" step="0.05" value="0.5">
          <span class="value" id="city-border-value">0.50px</span>
        </div>
        <div class="setting-row">
          <label for="shape-opacity">Shape Opacity</label>
          <input type="range" id="shape-opacity" min="0.15" max="1" step="0.05" value="0.8">
          <span class="value" id="shape-opacity-value">80%</span>
        </div>
        </div>
        <div class="settings-column">
        <div class="setting-row">
          <label for="border-color-hex" data-geo-text="{Unit} Border Color">Precinct Border Color</label>
          <input type="color" id="border-color" value="#000000">
          <input type="text" id="border-color-hex" class="hex-input" value="#000000" maxlength="7" spellcheck="false">
        </div>
        <div class="setting-row">
          <label for="district-border-color-hex">District Border Color</label>
          <input type="color" id="district-border-color" value="#000000">
          <input type="text" id="district-border-color-hex" class="hex-input" value="#000000" maxlength="7" spellcheck="false">
        </div>
        <div class="setting-row">
          <label for="county-border-color-hex">County Border Color</label>
          <input type="color" id="county-border-color" value="#000000">
          <input type="text" id="county-border-color-hex" class="hex-input" value="#000000" maxlength="7" spellcheck="false">
        </div>
        <div class="setting-row">
          <label for="city-border-color-hex">City Border Color</label>
          <input type="color" id="city-border-color" value="#000000">
          <input type="text" id="city-border-color-hex" class="hex-input" value="#000000" maxlength="7" spellcheck="false">
        </div>
        <div class="setting-row">
          <label for="demo-scheme">Map Color (Demographics &amp; Turnout)</label>
          <select id="demo-scheme"></select>
        </div>
        </div>
        <div class="settings-column">
        <div class="setting-row">
          <label for="show-basemap" style="width:auto;flex:1;cursor:pointer;">Show Background Map</label>
          <input type="checkbox" id="show-basemap" checked>
        </div>
        <div class="setting-hint" id="basemap-hint"></div>
        <div class="setting-row">
          <label for="show-place-names" style="width:auto;flex:1;cursor:pointer;">Show Place Names</label>
          <input type="checkbox" id="show-place-names" checked>
        </div>
        <div class="setting-row">
          <label for="place-names-front" style="width:auto;flex:1;cursor:pointer;">Place Names In Front of Shapes</label>
          <input type="checkbox" id="place-names-front">
        </div>
        <div class="setting-row">
          <label for="show-district-labels" style="width:auto;flex:1;cursor:pointer;">Show District Names on Map</label>
          <input type="checkbox" id="show-district-labels">
        </div>
        <div class="setting-row" id="show-cdp-row" hidden>
          <label for="show-cdp-places" style="width:auto;flex:1;cursor:pointer;" title="Unincorporated census-designated places (like Evans, GA) on the city borders and city results. Only changes the map view, not the district names.">Show Unincorporated Places on City Map</label>
          <input type="checkbox" id="show-cdp-places">
        </div>
        </div>
        </div>
      </div>
      <div id="panel-overlays" hidden>
        <div class="settings-columns">
        <div class="settings-column">
        <div class="setting-row">
          <label style="width:auto;flex:1;">Boundary Overlay (GeoJSON)</label>
          <button class="district-tool-btn" id="overlay-upload" type="button" style="width:auto;padding:6px 10px;" title="Show the borders from a GeoJSON file on top of this map. It does not create or change any districts.">Upload</button>
          <button class="district-tool-btn" id="overlay-clear" type="button" style="display:none;width:auto;padding:6px 10px;">Clear</button>
          <input type="file" id="overlay-file" accept=".geojson,.json,application/geo+json,application/json" hidden>
        </div>
        <div class="setting-hint" id="overlay-name"></div>
        <div class="setting-row">
          <label for="overlay-width-slider">Overlay Border Width</label>
          <input type="range" id="overlay-width-slider" min="0.25" max="4" step="0.25" value="1">
          <span class="value" id="overlay-width-value">1.00px</span>
        </div>
        <div class="setting-row">
          <label for="overlay-color-hex">Overlay Border Color</label>
          <input type="color" id="overlay-color" value="#000000">
          <input type="text" id="overlay-color-hex" class="hex-input" value="#000000" maxlength="7" spellcheck="false">
        </div>
        </div>
        </div>
      </div>
      <div id="panel-tools" hidden>
        <div class="settings-columns">
          <div class="settings-column">
            <h3>Contiguity</h3>
            <div class="setting-hint">Finds districts that are split into separate, disconnected pieces. Each stray piece is zoomed to and circled; flip through them.</div>
            <div class="tool-actions"><button class="tool-btn" id="tools-contig-run" type="button">Check Contiguity</button> <button class="tool-btn" id="tools-contig-clearok" type="button" hidden title="Flag the pieces you marked as OK again">Clear “OK” list</button></div>
            <div class="tool-result" id="tools-contig-result"></div>
            <div class="tool-nav" id="tools-contig-nav" hidden>
              <button class="tool-btn" id="tools-contig-prev" type="button">&larr; Previous</button>
              <span id="tools-contig-pos"></span>
              <button class="tool-btn" id="tools-contig-next" type="button">Next &rarr;</button>
              <button class="tool-btn" id="tools-contig-ok" type="button" title="This piece is fine (for example an island). Stop flagging it.">Mark as OK</button>
            </div>
          </div>
          <div class="settings-column">
            <h3 id="tools-unassigned-title">Unassigned</h3>
            <div class="setting-hint" id="tools-unassigned-hint"></div>
            <label class="debug-row"><input type="checkbox" id="tools-unassigned-skip" checked> <span id="tools-unassigned-skip-label"></span></label>
            <label class="debug-row"><input type="checkbox" id="tools-unassigned-all"> Highlight every unassigned one on the map</label>
            <div class="tool-actions"><button class="tool-btn" id="tools-unassigned-run" type="button">Find Unassigned</button></div>
            <div class="tool-result" id="tools-unassigned-result"></div>
            <div class="tool-nav" id="tools-unassigned-nav" hidden>
              <button class="tool-btn" id="tools-unassigned-prev" type="button">&larr; Previous</button>
              <span id="tools-unassigned-pos"></span>
              <button class="tool-btn" id="tools-unassigned-next" type="button">Next &rarr;</button>
            </div>
          </div>
        </div>
      </div>
      <div id="panel-sources" hidden></div>
      <div id="panel-debug" hidden>
        <h3>Settings</h3>
        <label class="debug-row"><input type="checkbox" class="debug-toggle"> Debug mode (FPS / memory)</label>
        <label class="debug-row"><input type="checkbox" class="border-diag-toggle"> Border diagnostics (color-coded)</label>
        <label class="debug-row"><input type="checkbox" class="border-pic-toggle"> Show border picture (needs diagnostics)</label>
        <label class="debug-row"><input type="checkbox" id="gpu-render-toggle" checked> GPU map drawing (much faster; turn off to compare or if the map looks wrong)</label>
        <p class="account-note" id="gpu-render-status"></p>
        <h3>Performance report</h3>
        <p class="account-note">Finds what makes the map lag. <b>Record</b>: start it, do exactly what feels slow (pan, zoom, hover, paint, open panels), then stop. <b>Automatic test</b>: runs a fixed set of moves for about 20 seconds (don't touch the map meanwhile) so results can be compared between computers. Both save a .txt report that ranks what took the time, with what was happening at each slow moment; send it along with a lag complaint.</p>
        <button type="button" id="perf-rec-btn">Start recording</button>
        <button type="button" id="perf-test-btn">Run automatic test</button>
        <p class="account-note" id="perf-rec-status"></p>
      </div>
    </div>
  </div>
  <div id="debug-hud" hidden></div>
  <div id="bottom-bar">
    <div class="bar-menu">
      <button class="nav-item-btn" id="nav-map-settings" type="button">Map Settings</button>
      <button class="nav-item-btn" id="nav-overlays" type="button">Map Overlays</button>
      <button class="nav-item-btn" id="nav-stats" type="button">District Stats</button>
      <button class="nav-item-btn" id="nav-pstats" type="button" data-geo-text="{Unit} Stats">Precinct Stats</button>
      <button class="nav-item-btn" id="nav-tools" type="button">Tools</button>
      <button class="nav-item-btn" id="nav-sources" type="button">Sources</button>
      <button class="nav-item-btn" id="nav-debug" type="button">Settings</button>
    </div>
    <div class="bar-menu">
      <button class="nav-item-btn" id="nav-screenshot" type="button" title="Save a high-resolution picture of the map">Screenshot</button>
      <span class="export-wrap">
        <button class="nav-item-btn" id="nav-share-map" type="button" title="Copy a link to this map">Share</button>
        <div id="export-menu" hidden>
          <button type="button" id="export-csv-btn">CSV</button>
          <button type="button" id="export-geojson-btn">GeoJSON</button>
        </div>
      </span>
      <input type="text" id="map-name-input" placeholder="Map name" maxlength="40">
      <button class="nav-item-btn" id="nav-save-map" type="button">Save</button>
      <button class="nav-item-btn" id="nav-home" type="button">Back to Menu</button>
    </div>
  </div>
</div>

<div id="stats-page" hidden>
  <div class="stats-header">
    <button class="stats-back-btn" id="stats-back" type="button">&larr; Back to Map</button>
    <h2>District Stats</h2>
  </div>
  <div class="stats-body">
    <section class="stats-card">
      <div class="stats-card-head">
        <h3>District Lean</h3>
        <div class="stats-controls">
          <label for="stats-race">Election</label>
          <select id="stats-race"></select>
        </div>
      </div>
      <div class="placeholder" id="lean-empty" hidden></div>
      <div id="lean-wrap">
        <div id="lean-flip" hidden><span id="lean-flip-label"></span></div>
        <div id="lean-chart"></div>
      </div>
      <div class="lean-axis" id="lean-axis"><span id="lean-axis-rep"></span><span id="lean-axis-dem"></span></div>
      <div class="lean-readout" id="lean-readout">Hover a sliver to see its district.</div>
      <div class="lean-summary" id="lean-summary"></div>
    </section>
    <div class="stats-grid">
    <div class="stats-gcol">
    <section class="stats-card" id="stats-districts-card" hidden>
      <div class="stats-card-head">
        <h3>District Stats</h3>
      </div>
      <div class="stats-extra" id="stats-extra">
        <div class="stats-col" id="stats-maj"></div>
        <div class="stats-col" id="stats-pres"></div>
      </div>
      <div class="stats-controls stats-foot">
        <label for="stats-display">Show</label>
        <select id="stats-display">
          <option value="count">Numbers</option>
          <option value="percent">Percentages</option>
        </select>
      </div>
    </section>
    </div>
    <div class="stats-gcol">
    <section class="stats-card" id="stats-pop-card" hidden>
      <div class="stats-card-head">
        <h3>Population Equality</h3>
        <div class="stats-controls">
          <label for="stats-tol">Tolerance &plusmn;</label>
          <input type="number" id="stats-tol" min="0" step="0.5" value="1">
          <label for="stats-tol">%</label>
        </div>
      </div>
      <div id="pop-summary"></div>
      <svg id="pop-chart" preserveAspectRatio="none"></svg>
      <div class="lean-readout" id="pop-readout"></div>
    </section>
    <section class="stats-card" id="stats-shape-card" hidden>
      <div class="stats-card-head">
        <h3>Compactness &amp; County Splits</h3>
      </div>
      <div class="stats-extra">
        <div class="stats-col" id="stats-compact"></div>
        <div class="stats-col" id="stats-splits"></div>
      </div>
      <div class="stats-controls stats-foot">
        <label for="stats-splits-display">Show County Splits as</label>
        <select id="stats-splits-display">
          <option value="count">Numbers</option>
          <option value="percent">Percentages</option>
        </select>
      </div>
    </section>
    </div>
    </div>
  </div>
</div>

<div id="pstats-page" hidden>
  <div class="stats-header">
    <button class="stats-back-btn" id="pstats-back" type="button">&larr; Back to Map</button>
    <h2 data-geo-text="{Unit} Stats">Precinct Stats</h2>
  </div>
  <div class="stats-body">
    <div class="stats-grid">
    <div class="stats-gcol">
    <section class="stats-card" style="margin-bottom: 6px">
      <div class="stats-controls">
        <label for="pstats-year">Election</label>
        <select id="pstats-year"></select>
        <select id="pstats-type" aria-label="Election type"></select>
        <select id="pstats-race" aria-label="District" hidden></select>
        <span class="pstats-divider" aria-hidden="true"></span>
        <label for="pstats-demo-year">Demographics</label>
        <select id="pstats-demo-year">
          <option value="2024">2024 (ACS)</option>
          <option value="2020">2020 (Census)</option>
        </select>
        <select id="pstats-demo-kind" aria-label="Demographic">
          <option value="eth">Ethnicity</option>
          <option value="edu">Education</option>
          <option value="inc">Income</option>
          <option value="dens">Population Density</option>
          <option value="age">Age</option>
          <option value="orig">Place of Origin</option>
          <option value="lang">Language</option>
          <option value="hous">Housing</option>
        </select>
      </div>
    </section>
    <section class="stats-card">
      <div class="stats-controls">
        <label for="pstats-filter-kind">Filter</label>
        <select id="pstats-filter-kind" aria-label="Filter by location">
          <option value="none">None</option>
          <option value="county">County</option>
          <option value="city">City</option>
          <option value="district">District</option>
        </select>
        <select id="pstats-filter-value" aria-label="Filter value" hidden></select>
      </div>
    </section>
    <section class="stats-card">
      <div class="stats-card-head">
        <h3 id="pstats-title">Precincts by Ethnicity</h3>
      </div>
      <table class="stats-table" id="pstats-table"></table>
      <div class="lean-summary" id="pstats-note"></div>
    </section>
    </div>
    <div class="stats-gcol">
    <section class="stats-card">
      <div class="stats-card-head">
        <h3 id="pstats-chart-title">Results Over Time</h3>
        <div class="stats-controls">
          <select id="pstats-chart-mode" aria-label="Chart view">
            <option value="party">Vote Share by Party</option>
            <option value="raw">Raw Votes by Party</option>
            <option value="margin">Margin</option>
            <option value="turnout">Turnout</option>
          </select>
        </div>
      </div>
      <div class="pstats-legend" id="pstats-chart-legend"></div>
      <svg id="pstats-chart" viewBox="0 0 600 300" hidden></svg>
      <div class="lean-readout" id="pstats-chart-readout"></div>
    </section>
    <section class="stats-card">
      <div class="stats-card-head">
        <h3 id="pstats-scatter-title">Plot of Block Groups</h3>
      </div>
      <div class="stats-controls" style="margin-bottom: 10px">
        <label for="pstats-x-mode">X</label>
        <select id="pstats-x-mode" aria-label="X axis">
          <option value="margin">Margin</option>
          <option value="shift">Margin Shift</option>
        </select>
        <select id="pstats-x-race" aria-label="X axis: compare with election" hidden></select>
        <span class="pstats-divider" aria-hidden="true"></span>
        <label for="pstats-y-mode">Y</label>
        <select id="pstats-y-mode" aria-label="Y axis">
          <option value="turnout">Turnout</option>
          <option value="shift">Turnout Shift</option>
        </select>
        <select id="pstats-y-race" aria-label="Y axis: compare with election" hidden></select>
      </div>
      <canvas id="pstats-scatter" width="1200" height="720" style="display:block;width:100%;height:auto"></canvas>
      <div class="lean-readout" id="pstats-scatter-note"></div>
    </section>
    </div>
    </div>
  </div>
</div>

<div id="shot-modal" hidden>
  <div id="shot-modal-box">
    <h3>Screenshot</h3>
    <div class="shot-field">
      <span class="shot-field-label">Map layer</span>
      <select id="shot-layer-type" class="shot-layer-select"></select>
      <select id="shot-layer-cat" class="shot-layer-select" hidden></select>
      <select id="shot-layer-year" class="shot-layer-select" hidden></select>
      <select id="shot-layer-from" class="shot-layer-select" hidden></select>
      <select id="shot-layer-to" class="shot-layer-select" hidden></select>
      <select id="shot-layer-select" class="shot-layer-select" hidden></select>
      <select id="shot-layer-dist" class="shot-layer-select" hidden></select>
      <div class="shot-choice" id="shot-view-choice" hidden>
        <label><input type="radio" name="shot-view" value="margin" checked> <span>Margin</span></label>
        <label><input type="radio" name="shot-view" value="turnout"> <span>Turnout</span></label>
      </div>
    </div>
    <div class="shot-field">
      <span class="shot-field-label">Show</span>
      <div class="shot-choice">
        <label><input type="radio" name="shot-scope" value="statewide" checked> <span>Statewide</span></label>
        <label><input type="radio" name="shot-scope" value="individual"> <span>Individual</span></label>
      </div>
    </div>
    <div class="shot-field">
      <span class="shot-field-label">By</span>
      <div class="shot-choice">
        <label><input type="radio" name="shot-by" value="units" checked> <span id="shot-by-units-label">Precinct</span></label>
        <label><input type="radio" name="shot-by" value="city"> <span>City</span></label>
        <label><input type="radio" name="shot-by" value="county"> <span>County</span></label>
        <label><input type="radio" name="shot-by" value="district"> <span>District</span></label>
      </div>
    </div>
    <div class="shot-field" id="shot-area-field" hidden>
      <span class="shot-field-label" id="shot-area-label">District</span>
      <select id="shot-area-select"></select>
      <label class="shot-check"><input type="checkbox" id="shot-show-units" checked> <span id="shot-show-units-label">Show the precincts inside it</span></label>
    </div>
    <div class="shot-field" id="shot-metro-field" hidden>
      <span class="shot-field-label">Insets</span>
      <label class="shot-check"><input type="checkbox" id="shot-metros" checked> <span>Show Metro Insets</span></label>
    </div>
    <div class="shot-field" id="shot-bins-field">
      <span class="shot-field-label">Colors</span>
      <label class="shot-check"><input type="checkbox" id="shot-bins"> <span>Simplified Colors</span></label>
    </div>
    <div class="shot-field">
      <span class="shot-field-label">Aspect ratio</span>
      <div class="shot-choice">
        <label><input type="radio" name="shot-aspect" value="16x9"> <span>16:9</span></label>
        <label><input type="radio" name="shot-aspect" value="4x3"> <span>4:3</span></label>
        <label><input type="radio" name="shot-aspect" value="1x1" checked> <span>Square</span></label>
      </div>
    </div>
    <div class="unsaved-modal-actions">
      <button id="shot-go-btn" type="button" class="home-primary-btn">Take screenshot</button>
      <button id="shot-cancel-btn" type="button">Cancel</button>
    </div>
  </div>
</div>

<div id="unsaved-modal" hidden>
  <div id="unsaved-modal-box">
    <h3>Unsaved changes</h3>
    <p>This map has changes that haven&rsquo;t been saved yet. What would you like to do?</p>
    <div class="unsaved-modal-actions">
      <button id="unsaved-save-btn" type="button" class="home-primary-btn">Save &amp; Back to Menu</button>
      <button id="unsaved-discard-btn" type="button">Discard &amp; Back to Menu</button>
      <button id="unsaved-cancel-btn" type="button">Cancel</button>
    </div>
  </div>
</div>
</div>

<script src="https://cdn.jsdelivr.net/npm/polygon-clipping@0.15.7/dist/polygon-clipping.umd.js"></script>
<script>
/* Shared, reversible map state. Usable in the browser and in Node tests. */
(function(root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CivitasEditor = api;
})(typeof globalThis === 'object' ? globalThis : this, function() {
  'use strict';
  const copy = value => JSON.parse(JSON.stringify(value));
  const equal = (a,b) => JSON.stringify(a) === JSON.stringify(b);
  function difference(before, after) {
    const changes = [];
    for (const section of new Set([...Object.keys(before), ...Object.keys(after)])) {
      const a = before[section] || {}, b = after[section] || {};
      for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) {
        const old = Object.hasOwn(a,key) ? a[key] : null;
        const next = Object.hasOwn(b,key) ? b[key] : null;
        if (!equal(old,next)) changes.push({ section,key,before:copy(old),after:copy(next) });
      }
    }
    return changes;
  }
  class History {
    constructor(persisted) {
      this.commands = persisted ? copy(persisted.commands || []) : [];
      this.cursor = persisted ? Math.max(0,Math.min(this.commands.length,persisted.cursor|0)) : 0;
    }
    record(label,before,after) {
      const changes = difference(before,after);
      if (!changes.length) return false;
      this.commands.splice(this.cursor);
      this.commands.push({label,changes});
      this.cursor++;
      return true;
    }
    get canUndo() { return this.cursor > 0; }
    get canRedo() { return this.cursor < this.commands.length; }
    undo(state) {
      if (!this.canUndo) return null;
      const command = this.commands[this.cursor-1];
      const result = this.apply(state,command,'before');
      this.cursor--;
      return result;
    }
    redo(state) {
      if (!this.canRedo) return null;
      const command = this.commands[this.cursor];
      const result = this.apply(state,command,'after');
      this.cursor++;
      return result;
    }
    apply(state,command,direction) {
      const result = copy(state);
      for (const c of command.changes) {
        if (!Object.hasOwn(result,c.section)) continue;
        const section = result[c.section];
        if (!section || typeof section !== 'object' || Array.isArray(section)) continue;
        if (c[direction] === null) delete section[c.key];
        else Object.defineProperty(section,c.key,{value:copy(c[direction]),writable:true,enumerable:true,configurable:true});
      }
      return result;
    }
    persistent(limit=15) {
      const start = Math.max(0,this.cursor-limit), end = Math.min(this.commands.length,this.cursor+limit);
      return {commands:copy(this.commands.slice(start,end)),cursor:this.cursor-start};
    }
  }
  function allocate(total,weights,ids) {
    if (!Number.isFinite(total) || total < 0) throw new Error('Invalid allocation total');
    if (!weights.length) return [];
    const sum = weights.reduce((a,w) => a + Math.max(0,w),0);
    const shares = weights.map(w => sum ? Math.max(0,w)/sum : 1/weights.length);
    if (!Number.isInteger(total)) return shares.map(w => total*w);
    const exact = shares.map(w => w*total), result=exact.map(Math.floor);
    let left = total-result.reduce((a,v) => a+v,0);
    const order=exact.map((v,i) => i).sort((a,b) => (exact[b]-result[b])-(exact[a]-result[a]) || String(ids?.[a] ?? a).localeCompare(String(ids?.[b] ?? b)));
    for (let n=0;n<left;n++) result[order[n%order.length]]++;
    return result;
  }
  function setElectionMargin(out) {
    const d=out.dem||0,r=out.rep||0,x=out.other||0;
    out.lead=null;
    if(!(d+r+x>0)){out.margin=null;return out;}
    const order=[['d',d],['r',r],['x',x]].sort((a,b)=>b[1]-a[1]);
    if(order[0][0]!=='x'&&order[1][0]!=='x') {
      out.margin=(d-r)/(d+r+x);out.lead=out.margin>=0?'d':'r';   // the first place's lead over the second, as a share of all the votes
    }else {
      const [top,second]=order,mag=(top[1]-second[1])/(d+r+x);
      out.lead=top[0];out.margin=top[0]==='r'?-mag:mag;
    }
    return out;
  }
  function aggregate(records,keys) {
    const out={};
    for (const key of keys) out[key]=records.reduce((s,r) => s+(Number(r[key])||0),0);
    out.age_avg=out.age_total ? out.age_sum/out.age_total : 0;
    out.inc_med=out.inc_medhh ? out.inc_medw/out.inc_medhh : 0;
    out.hv_med=out.hv_medhh ? out.hv_medw/out.hv_medhh : 0;
    out.yb_avg=out.yb_total ? out.yb_sum/out.yb_total : 0;
    return setElectionMargin(out);
  }
  function displayRing(ring,lod,scale) {
    if(ring._displaySize===undefined) {
      let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
      for(const p of ring){x0=Math.min(x0,p[0]);y0=Math.min(y0,p[1]);x1=Math.max(x1,p[0]);y1=Math.max(y1,p[1]);}
      ring._displaySize=Math.max(x1-x0,y1-y0);
    }
    const minimum=Number.isFinite(scale)&&scale>0?0.3/scale:[0.005,0.2,0.8][lod];
    return ring._displaySize>=minimum;
  }
  class SpatialIndex {
    constructor(records,cell=30) {
      this.cell=cell;this.buckets=new Map();this.large=[];
      for (const record of records) {
        const b=record.bbox, x0=Math.floor(b[0]/cell),x1=Math.floor(b[2]/cell),y0=Math.floor(b[1]/cell),y1=Math.floor(b[3]/cell);
        if ((x1-x0+1)*(y1-y0+1)>1000) {this.large.push(record);continue;}
        for(let x=x0;x<=x1;x++)for(let y=y0;y<=y1;y++) {
          const key=x+','+y;
          if(!this.buckets.has(key))this.buckets.set(key,[]);
          this.buckets.get(key).push(record);
        }
      }
    }
    at(x,y) {
      const bucket=this.buckets.get(Math.floor(x/this.cell)+','+Math.floor(y/this.cell));
      const res=[];
      if(bucket) for(let i=0;i<bucket.length;i++){const r=bucket[i];if(x>=r.bbox[0]&&x<=r.bbox[2]&&y>=r.bbox[1]&&y<=r.bbox[3])res.push(r);}
      for(let i=0;i<this.large.length;i++){const r=this.large[i];if(x>=r.bbox[0]&&x<=r.bbox[2]&&y>=r.bbox[1]&&y<=r.bbox[3])res.push(r);}
      return res;
    }
    range(b) {
      const found=new Set(this.large),x0=Math.floor(b[0]/this.cell),x1=Math.floor(b[2]/this.cell),y0=Math.floor(b[1]/this.cell),y1=Math.floor(b[3]/this.cell);
      for(let x=x0;x<=x1;x++)for(let y=y0;y<=y1;y++){const bucket=this.buckets.get(x+','+y);if(bucket)for(let i=0;i<bucket.length;i++)found.add(bucket[i]);}
      const res=[];
      for(const r of found){if(r.bbox[0]<=b[2]&&r.bbox[2]>=b[0]&&r.bbox[1]<=b[3]&&r.bbox[3]>=b[1])res.push(r);}
      return res;
    }
  }
  return {History,difference,allocate,aggregate,setElectionMargin,SpatialIndex,displayRing,copy};
});

</script>
<script type="text/plain" id="civitas-union-src">
/* Robust display-outline unions. Usable in the block worker and in Node tests.
   Projected block edges that should coincide differ by floating-point noise, which makes
   polygon-clipping's sweep line fail ("Unable to complete output ring", "Infinite loop").
   Coordinates are snapped to the 1e-7 world-unit precision already used by serialized world
   paths, so shared vertices become identical; a 1e-6 grid is tried only if that fails. At the
   100,000x maximum zoom one CSS pixel is about 1e-5 world units, so the largest vertex move
   (grid*sqrt(2)/2) is about 0.007 px, or 0.07 px on the fallback grid.
   Inputs are never modified. Snapping can only remove a ring by collapsing it; a collapsed
   ring narrower than the 1e-7 world precision (a zero-width artifact) is counted and reported,
   and any wider collapse rejects the grid. Every source piece must also be covered by the result. */
(function(root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory(require('../vendor/polygon-clipping.umd.js'));
  else root.CivitasUnion = factory(root.polygonClipping);
})(typeof globalThis === 'object' ? globalThis : this, function(polygonClipping) {
  'use strict';
  const GRIDS = [1e-7, 1e-6], QUANTUM = 1e-7, FAN_IN = 8;
  function ringArea(ring) {
    if (ring.length < 3) return 0;
    const x0 = ring[0][0], y0 = ring[0][1];
    let a = 0;
    for (let i = 1; i + 1 < ring.length; i++) a += (ring[i][0] - x0) * (ring[i + 1][1] - y0) - (ring[i + 1][0] - x0) * (ring[i][1] - y0);
    return a / 2;
  }
  function ringLength(ring) {
    let n = 0;
    for (let i = 1; i < ring.length; i++) n += Math.hypot(ring[i][0] - ring[i - 1][0], ring[i][1] - ring[i - 1][1]);
    return n;
  }
  const polygonsOf = geom => typeof geom[0]?.[0]?.[0] === 'number' ? [geom] : geom;
  function geomArea(geom) {
    let total = 0;
    for (const poly of polygonsOf(geom)) poly.forEach((ring, i) => { const a = Math.abs(ringArea(ring)); total += i ? -a : a; });
    return total;
  }
  function geomPerimeter(geom) {
    let total = 0;
    for (const poly of polygonsOf(geom)) for (const ring of poly) total += ringLength(ring);
    return total;
  }
  function snapPolygons(geoms, grid, collapsed = []) {
    const scale = Math.round(1 / grid), out = [];
    geoms.forEach((geom, g) => {
      const snapped = [];
      polygonsOf(geom).forEach((poly, p) => {
        const rings = [];
        for (let r = 0; r < poly.length; r++) {
          const ring = [];
          for (const point of poly[r]) {
            const x = Math.round(point[0] * scale) / scale, y = Math.round(point[1] * scale) / scale, last = ring[ring.length - 1];
            if (!last || last[0] !== x || last[1] !== y) ring.push([x, y]);
          }
          if (ring.length && (ring[0][0] !== ring[ring.length - 1][0] || ring[0][1] !== ring[ring.length - 1][1])) ring.push(ring[0].slice());
          if (ring.length >= 4 && ringArea(ring) !== 0) { rings.push(ring); continue; }
          const area = Math.abs(ringArea(poly[r]));
          if (area > 0) collapsed.push({geom: g, polygon: p, ring: r, area, width: 2 * area / ringLength(poly[r])});
          if (r === 0) break; // holes of a collapsed outer ring have nothing to cut
        }
        if (rings.length) snapped.push(rings);
      });
      if (snapped.length) out.push(snapped);
    });
    return out;
  }
  function balancedUnion(geoms, fanIn = FAN_IN, grid = 0, collapsed = []) {
    if (geoms.length < 2) return geoms.length ? polygonClipping.union(geoms[0]) : [];
    const step = group => {
      try { return polygonClipping.union(...group); } catch (error) {
        if (!grid) throw error;
        const snapped = snapPolygons(group, grid, collapsed);
        return snapped.length ? polygonClipping.union(...snapped) : [];
      }
    };
    let level = geoms;
    while (level.length > 1) {
      const next = [];
      for (let i = 0; i < level.length; i += fanIn) {
        const group = level.slice(i, i + fanIn);
        next.push(group.length === 1 ? group[0] : step(group));
      }
      level = next;
    }
    return level[0];
  }
  function interiorPoint(poly) {
    const ys = [...new Set(poly.flatMap(ring => ring.map(p => p[1])))].sort((a, b) => a - b);
    let y = null, gap = -1;
    for (let i = 1; i < ys.length; i++) if (ys[i] - ys[i - 1] > gap) { gap = ys[i] - ys[i - 1]; y = (ys[i] + ys[i - 1]) / 2; }
    if (y === null) return null;
    const xs = [];
    for (const ring of poly) for (let i = 1; i < ring.length; i++) {
      const [x1, y1] = ring[i - 1], [x2, y2] = ring[i];
      if ((y1 > y) !== (y2 > y)) xs.push(x1 + (y - y1) * (x2 - x1) / (y2 - y1));
    }
    xs.sort((a, b) => a - b);
    let best = null;
    for (let i = 0; i + 1 < xs.length; i += 2) if (!best || xs[i + 1] - xs[i] > best.width) best = {point: [(xs[i] + xs[i + 1]) / 2, y], width: xs[i + 1] - xs[i]};
    if (!best) return null;
    let clearance = Infinity;
    const [px, py] = best.point;
    for (const ring of poly) for (let i = 1; i < ring.length; i++) {
      const [ax, ay] = ring[i - 1], dx = ring[i][0] - ax, dy = ring[i][1] - ay, length = dx * dx + dy * dy;
      const t = length ? Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / length)) : 0;
      clearance = Math.min(clearance, Math.hypot(px - ax - t * dx, py - ay - t * dy));
    }
    return {point: best.point, clearance};
  }
  function containment(polygons) {
    const edges = [];
    for (const poly of polygons) for (const ring of poly) for (let i = 1; i < ring.length; i++) edges.push([ring[i - 1], ring[i]]);
    let y0 = Infinity, y1 = -Infinity;
    for (const [a, b] of edges) { y0 = Math.min(y0, a[1], b[1]); y1 = Math.max(y1, a[1], b[1]); }
    const count = Math.max(1, Math.ceil(Math.sqrt(edges.length))), size = (y1 - y0) / count || 1, bands = Array.from({length: count}, () => []);
    for (const edge of edges) {
      const lo = Math.min(edge[0][1], edge[1][1]), hi = Math.max(edge[0][1], edge[1][1]);
      for (let b = Math.max(0, Math.floor((lo - y0) / size)); b <= Math.min(count - 1, Math.floor((hi - y0) / size)); b++) bands[b].push(edge);
    }
    return ([x, y]) => {
      if (y < y0 || y > y1) return false;
      let inside = false;
      for (const [[ax, ay], [bx, by]] of bands[Math.min(count - 1, Math.floor((y - y0) / size))])
        if ((ay > y) !== (by > y) && x < ax + (y - ay) * (bx - ax) / (by - ay)) inside = !inside;
      return inside;
    };
  }
  function nestRings(rings) {
    const polys = [];
    const prepared = rings.map(ring => {
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const [x, y] of ring) { if (x < x0) x0 = x; if (y < y0) y0 = y; if (x > x1) x1 = x; if (y > y1) y1 = y; }
      return {ring, area: Math.abs(ringArea(ring)), box: [x0, y0, x1, y1]};
    }).sort((a, b) => b.area - a.area);
    for (const {ring, box} of prepared) {
      const [x0, y0, x1, y1] = box, pt = ring[0];
      let placed = false;
      for (const poly of polys) {
        const outer = poly.box;
        if (pt[0] < outer[0] || pt[0] > outer[2] || pt[1] < outer[1] || pt[1] > outer[3]) continue;
        if (!pipRing(poly[0], pt)) continue;
        poly.push(ring); placed = true; break;
      }
      if (!placed) polys.push(Object.assign([ring], {box}));
    }
    return polys;
  }
  function pipRing(ring, [x, y]) {
    let inside = false;
    for (let i = 1; i < ring.length; i++) {
      const [x1, y1] = ring[i - 1], [x2, y2] = ring[i];
      if ((y1 > y) !== (y2 > y) && x < x1 + (y - y1) * (x2 - x1) / (y2 - y1)) inside = !inside;
    }
    return inside;
  }
  function needsCoverageRepair(polygons, margin = 0) {
    if (!polygons.length) return () => true;
    const edges = [];
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const poly of polygons) for (const ring of poly) for (let i = 1; i < ring.length; i++) {
      const a = ring[i - 1], b = ring[i]; edges.push([a, b]);
      x0 = Math.min(x0, a[0], b[0]); y0 = Math.min(y0, a[1], b[1]);
      x1 = Math.max(x1, a[0], b[0]); y1 = Math.max(y1, a[1], b[1]);
    }
    const count = 2 ** Math.min(7, Math.ceil(Math.log2(Math.max(1, Math.sqrt(edges.length)))));
    const dx = (x1 - x0) / count, dy = (y1 - y0) / count;
    const col = x => Math.max(0, Math.min(count - 1, Math.floor((x - x0) / dx)));
    const row = y => Math.max(0, Math.min(count - 1, Math.floor((y - y0) / dy)));
    const boundary = new Map(), inside = containment(polygons);
    for (const [index, [a, b]] of edges.entries()) {
      const left = col(Math.min(a[0], b[0])), right = col(Math.max(a[0], b[0]));
      const top = row(Math.min(a[1], b[1])), bottom = row(Math.max(a[1], b[1]));
      for (let y = top; y <= bottom; y++) for (let x = left; x <= right; x++) {
        const key = y * count + x;
        if (!boundary.has(key)) boundary.set(key, []);
        boundary.get(key).push(index);
      }
    }
    return poly => {
      let a = Infinity, b = Infinity, c = -Infinity, d = -Infinity;
      for (const ring of poly) for (const [x, y] of ring) {
        a = Math.min(a, x); b = Math.min(b, y); c = Math.max(c, x); d = Math.max(d, y);
      }
      if (c < x0 || a > x1 || d < y0 || b > y1) return true;
      const left = col(a), right = col(c), top = row(b), bottom = row(d);
      let touches = false;
      for (let y = top; y <= bottom && !touches; y++) for (let x = left; x <= right; x++)
        if (boundary.has(y * count + x)) { touches = true; break; }
      if (!touches) return !inside(poly[0][0]);
      const sourceEdges = poly.flatMap(ring => ring.slice(1).map((p, i) => [ring[i], p]));
      const epsilon = 64 * Number.EPSILON * Math.max(1, Math.abs(a), Math.abs(b), Math.abs(c), Math.abs(d));
      const nearby = new Set();
      for (let y = top; y <= bottom; y++) for (let x = left; x <= right; x++)
        for (const index of boundary.get(y * count + x) || []) nearby.add(index);
      const cuts = [...nearby].some(index => {
        const [p, q] = edges[index], vx = q[0] - p[0], vy = q[1] - p[1], length = vx * vx + vy * vy;
        if (!length || Math.max(p[0], q[0]) < a || Math.min(p[0], q[0]) > c ||
            Math.max(p[1], q[1]) < b || Math.min(p[1], q[1]) > d) return false;
        const ts = [0, 1];
        const band = Math.max(margin, epsilon) * Math.sqrt(length);
        for (const [s, e] of sourceEdges) {
          const wx = e[0] - s[0], wy = e[1] - s[1], sx = s[0] - p[0], sy = s[1] - p[1];
          const denominator = vx * wy - vy * wx;
          if (denominator) {
            const t = (sx * wy - sy * wx) / denominator, u = (sx * vy - sy * vx) / denominator;
            if (t >= 0 && t <= 1 && u >= 0 && u <= 1) ts.push(t);
          }
          for (const v of [s, e]) {
            if (Math.abs((v[0] - p[0]) * vy - (v[1] - p[1]) * vx) <= band) {
              const t = ((v[0] - p[0]) * vx + (v[1] - p[1]) * vy) / length;
              if (t > 0 && t < 1) ts.push(t);
            }
          }
        }
        ts.sort((a, b) => a - b);
        for (let i = 1; i < ts.length; i++) {
          if (ts[i] === ts[i - 1]) continue;
          const t = (ts[i - 1] + ts[i]) / 2, point = [p[0] + t * vx, p[1] + t * vy];
          if (point[0] < a || point[0] > c || point[1] < b || point[1] > d) continue;
          const ends = [ts[i - 1], ts[i]].map(t => [p[0] + t * vx, p[1] + t * vy]);
          const onBoundary = sourceEdges.some(([s, e]) => {
            const dx = e[0] - s[0], dy = e[1] - s[1], len = dx * dx + dy * dy;
            return ends.every(([x, y]) => {
              const t = len ? Math.max(0, Math.min(1, ((x - s[0]) * dx + (y - s[1]) * dy) / len)) : 0;
              return Math.hypot(x - s[0] - t * dx, y - s[1] - t * dy) <= Math.max(margin, epsilon);
            });
          });
          if (!onBoundary && poly.reduce((hit, ring) => pipRing(ring, point) ? !hit : hit, false)) return true;
        }
        return false;
      });
      if (cuts) return true;
      const probe = interiorPoint(poly);
      if (!probe) throw new Error('could not establish remainder coverage');
      return !inside(probe.point);
    };
  }
  function robustDifference(subject, clips, remainder, options = {}) {
    const timing = options.timing || null;
    if (timing) { timing.clipMs = 0; timing.diffMs = 0; timing.guardMs = 0; }
    const errors = [];
    if (!Array.isArray(subject) || !subject.length || !Array.isArray(clips) || !clips.length)
      errors.push('difference needs a subject and at least one clip');
    else for (const grid of options.grids || GRIDS) {
      try {
        const t0 = timing && performance.now();
        const mergedClips = clips.map(clip => robustUnion(clip).polygons);
        const t1 = timing && performance.now();
        const collapsed = [], snapOne = (mp, into) => snapPolygons([mp], grid, into)[0] || [];
        const snappedSubject = snapOne(nestRings(subject), collapsed);
        const snappedClips = mergedClips.map(clip => snapOne(clip, collapsed));
        if (!snappedSubject.length || snappedClips.some(clip => !clip.length)) throw new Error('subject or clip collapses on this grid');
        let polygons = polygonClipping.difference(snappedSubject, ...snappedClips);
        const t2 = timing && performance.now();
        let inputArea = 0, perimeter = 0;
        for (const g of remainder) { inputArea += geomArea(g); perimeter += geomPerimeter(g); }
        const displacement = grid * Math.SQRT1_2, tolerance = displacement * perimeter;
        const snappedRemainder = snapPolygons(remainder, grid, collapsed);
        const lost = collapsed.filter(c => c.width > QUANTUM).length;
        if (lost) throw new Error(lost + ' ring(s) wider than ' + QUANTUM + ' collapse on this grid');
        if (geomArea(polygons) > inputArea + tolerance) {
          errors.push('grid ' + grid + ': difference area exceeds remainder area before repair');
          break; // an incompatible record needs the full union, not another display grid
        }
        if (snappedRemainder.length && !polygons.length) throw new Error('difference is empty');
        const boxOf = poly => {
          let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
          for (const ring of poly) for (const [x, y] of ring) { if (x < x0) x0 = x; if (y < y0) y0 = y; if (x > x1) x1 = x; if (y > y1) y1 = y; }
          return [x0, y0, x1, y1];
        };
        const needsRepair = needsCoverageRepair(polygons, displacement);
        const boxes = polygons.map(boxOf);
        let repaired = 0, appended = 0;
        const uncovered = [];
        for (const geom of snappedRemainder) for (const poly of geom) {
          if (needsRepair(poly)) uncovered.push(poly);
        }
        if (uncovered.length) {
          const near = [];
          for (const poly of uncovered) {
            const [x0, y0, x1, y1] = boxOf(poly);
            if (boxes.some(b => !(x1 < b[0] || x0 > b[2] || y1 < b[1] || y0 > b[3]))) near.push(poly);
            else { polygons.push(poly); appended++; }
          }
          if (near.length) polygons = polygonClipping.union(polygons, ...near);
          const recheck = needsCoverageRepair(polygons, displacement);
          let still = 0;
          for (const poly of uncovered) {
            if (recheck(poly)) still++;
          }
          if (still) throw new Error(still + ' remainder piece(s) missing after adding record gaps');
          repaired = uncovered.length;
        }
        const outputArea = geomArea(polygons);
        if (outputArea > inputArea + tolerance) {
          errors.push('grid ' + grid + ': difference area ' + outputArea + ' exceeds remainder area ' + inputArea);
          break;
        }
        if (timing) { timing.clipMs += t1 - t0; timing.diffMs += t2 - t1; timing.guardMs += performance.now() - t2; timing.attempts = (timing.attempts || 0) + 1; }
        return {polygons, grid, inputArea, outputArea, tolerance, droppedRings: collapsed.length,
          droppedArea: collapsed.reduce((n, c) => n + c.area, 0), unchecked: 0, repaired, appended, attempts: errors, method: 'difference'};
      } catch (error) { errors.push('grid ' + grid + ': ' + error.message); }
    }
    const fallback = robustUnion(remainder, options);
    return {...fallback, method: 'union', fallbackReason: errors.join('; ')};
  }
  function robustUnion(geoms, options = {}) {
    const errors = [], grids = options.grids || GRIDS;
    const timing = options.timing || null;
    if (timing) { timing.snapMs = 0; timing.unionMs = 0; timing.guardMs = 0; timing.attempts = 0; }
    let inputArea = 0, perimeter = 0;
    for (const g of geoms) { inputArea += geomArea(g); perimeter += geomPerimeter(g); }
    for (const grid of grids) {
      try {
        const t0 = timing && performance.now();
        const collapsed = [], input = snapPolygons(geoms, grid, collapsed);
        const t1 = timing && performance.now();
        const lost = collapsed.filter(c => c.width > QUANTUM).length;
        if (lost) throw new Error(lost + ' source ring(s) wider than ' + QUANTUM + ' collapse on this grid');
        const resnapped = [], polygons = balancedUnion(input, FAN_IN, grid, resnapped);
        const t2 = timing && performance.now();
        const resnapLost = resnapped.filter(c => c.width > QUANTUM).length;
        if (resnapLost) throw new Error(resnapLost + ' merged ring(s) wider than ' + QUANTUM + ' collapse when re-snapping a failed step');
        const dropped = collapsed.concat(resnapped);
        const outputArea = geomArea(polygons), displacement = grid * Math.SQRT1_2, tolerance = displacement * perimeter;
        if (input.length && !polygons.length) throw new Error('union is empty');
        if (outputArea > inputArea + tolerance) throw new Error('union area ' + outputArea + ' exceeds input area ' + inputArea);
        const inside = containment(polygons);
        let unchecked = 0, uncovered = 0;
        for (const geom of input) for (const poly of geom) {
          const probe = interiorPoint(poly);
          if (!probe || probe.clearance <= displacement) { unchecked++; continue; }
          if (!inside(probe.point)) uncovered++;
        }
        if (uncovered) throw new Error(uncovered + ' source polygon(s) missing from the union');
        if (timing) { timing.snapMs += t1 - t0; timing.unionMs += t2 - t1; timing.guardMs += performance.now() - t2; timing.attempts++; }
        return {polygons, grid, inputArea, outputArea, tolerance, droppedRings: dropped.length, droppedArea: dropped.reduce((n, c) => n + c.area, 0), unchecked, attempts: errors};
      } catch (error) {
        errors.push('grid ' + grid + ': ' + error.message);
      }
    }
    throw new Error('Could not merge outline (' + errors.join('; ') + ')');
  }
  return {GRIDS, QUANTUM, snapPolygons, balancedUnion, robustUnion, robustDifference, needsCoverageRepair, nestRings, interiorPoint, geomArea, geomPerimeter, ringArea};
});

</script>
<script type="text/plain" id="civitas-worker-src">
/* Runs outside the page's UI thread: reads and decompresses block files, and merges block outlines.
   (polygon-clipping and the union library are placed in front of this source when the worker is created.) */
const cache=new Map(),queue=[];let draining=false;
self.onmessage=({data})=>{
  if(data.operation==='release'){cache.clear();return;}
  if(data.supersede)for(const job of queue)if(job.supersede===data.supersede&&!job.cancelled){job.cancelled=true;self.postMessage({id:job.id,cancelled:true});}
  queue.push(data);if(!draining){draining=true;setTimeout(drain,0);}
};
async function drain() {
  const data=queue.shift();
  if(data&&!data.cancelled)await run(data);
  if(queue.length)setTimeout(drain,0);else draining=false;
}
/* A district's blocks inside one very large unit (a county that reports as one "Countywide" precinct has thousands) can be too many for
   one robustUnion call. Left unmerged, overlapping block outlines cancel out where they meet and show as block-shaped holes. So the
   blocks are merged in spatial chunks of 150 and a chunk that still fails is halved until the few blocks that cannot be merged stand
   alone. The shapes keep their total area; a pair that will not merge is kept side by side in the same multipolygon. */
function mergeInParts(polygons) {
  const joinParts=parts=>{
    if(parts.length===1)return parts[0];
    try{return CivitasUnion.robustUnion(parts).polygons;}catch(error){return parts.flat();}
  };
  const merge=part=>{
    if(part.length===1)return part[0];
    try{return CivitasUnion.robustUnion(part).polygons;}
    catch(error){
      if(part.length===2)return part.flat();
      const half=part.length>>1;
      return joinParts([merge(part.slice(0,half)),merge(part.slice(half))]);
    }
  };
  const left=p=>{const ring=(p[0]&&p[0][0])||[];let x=0;for(const pt of ring)x+=pt[0];return ring.length?x/ring.length:0;};
  let level=polygons.map(p=>({p,x:left(p)})).sort((a,b)=>a.x-b.x).map(o=>o.p);
  while(level.length>1){
    const next=[];
    for(let i=0;i<level.length;i+=150)next.push(merge(level.slice(i,i+150)));
    if(next.length>=level.length)break;
    level=next;
  }
  return level.length===1?level[0]:joinParts(level);
}
async function run(data) {
  try {
    if(data.operation==='union') {
      const groups={},grids={},areas={},errors={},methods={};
      for(const [key,group] of Object.entries(data.groups)) {
        try {
          const spec=group&&group.difference?group.difference:null,polygons=spec?group.polygons:group;
          const result=spec
            ?CivitasUnion.robustDifference(spec.subject,spec.clips,polygons)
            :CivitasUnion.robustUnion(polygons);
          groups[key]=result.polygons;grids[key]=result.grid;areas[key]=[result.inputArea,result.outputArea];
          methods[key]=spec?(result.fallbackReason?'fallback':'difference'):'union';
        }catch(error){errors[key]=error.message;}
      }
      self.postMessage({id:data.id,groups,grids,areas,errors,methods});return;
    }
    let doc=cache.get(data.url);
    if(!doc) {
      const response=await fetch(data.url);
      if(!response.ok)throw new Error('Could not load block data ('+response.status+')');
      const body=data.url.endsWith('.gz') ? response.body.pipeThrough(new DecompressionStream('gzip')) : response.body;
      doc=JSON.parse(await new Response(body).text());
      cache.clear();cache.set(data.url,doc);
    }
    if(data.operation==='fragments') {
      const units={};
      for(const [id,spec] of Object.entries(data.units)) {
        const recs=doc.parents[id];
        if(!recs){units[id]=null;continue;}
        const dist=recs.map(r=>Object.hasOwn(spec.ov,r.id)?spec.ov[r.id]:spec.home);
        const byDistrict=new Map();
        recs.forEach((r,i)=>{const k=String(dist[i]);if(!byDistrict.has(k))byDistrict.set(k,[]);byDistrict.get(k).push(r);});
        const groups={};
        const unions=new Map();
        for(const [k,list] of byDistrict) {
          const polygons=list.map(r=>r.p);
          try{unions.set(k,polygons.length===1?polygons[0]:CivitasUnion.robustUnion(polygons).polygons);}
          catch(error){unions.set(k,mergeInParts(polygons));}
        }
        for(const [k,mp] of unions)groups[k]=mp;
        units[id]={ids:recs.map(r=>r.id),w:recs.map(r=>r.w),v:recs.map(r=>r.v),a:recs.map(r=>r.a),dist,groups};
      }
      self.postMessage({id:data.id,units});return;
    }
    const parents={};
    for(const id of data.parents){
      if(!doc.parents[id])throw new Error('Missing block data for '+id);
      parents[id]=doc.parents[id];
    }
    self.postMessage({id:data.id,parents});
  }catch(error){self.postMessage({id:data.id,error:error.message});}
}

</script>
<script>
/* Block splitting: opens a precinct / block group into its 2020 census blocks and lets blocks be painted.
   A parent unit's own figures are shared out among its blocks (atoms) by integer largest-remainder rounding, so
   the atoms of a unit always add back to exactly that unit's data. Everything is computed here in the page from
   the atom geometry + weights built by build_all.py; the parent units themselves are never changed. */
(function(root) {
  'use strict';
  const {History,aggregate,setElectionMargin,copy}=root.CivitasEditor;

  function allocate(total,weights) {
    const n=weights.length;
    if(!n)return [];
    let sum=0;
    for(let i=0;i<n;i++)if(weights[i]>0)sum+=weights[i];
    if(!Number.isInteger(total)){
      const out=new Array(n);
      for(let i=0;i<n;i++)out[i]=sum?(weights[i]>0?weights[i]:0)/sum*total:total/n;
      return out;
    }
    const out=new Array(n).fill(0);
    if(!total)return out;
    if(!sum){
      const base=Math.floor(total/n);let left=total-base*n;
      for(let i=0;i<n;i++)out[i]=base+(i<left?1:0);
      return out;
    }
    const fractions=[];let used=0;
    for(let i=0;i<n;i++){
      if(!(weights[i]>0))continue;
      const exact=weights[i]/sum*total,floor=Math.floor(exact);
      out[i]=floor;used+=floor;fractions.push([exact-floor,i]);
    }
    fractions.sort((a,b)=>b[0]-a[0]||a[1]-b[1]);
    const left=total-used;
    for(let k=0;k<left;k++)out[fractions[k%fractions.length][1]]++;
    return out;
  }

  root.createCivitasBlocks=function(bridge) {
    const BATCH_VERTEX_LIMIT=60000,LOAD_BATCH=8;
    const pending=new Map();let worker=null,workerReady=null,serial=0,workerURL=null,extraWorkers=[];
    let parents=[],index={},manifest=null,manifestPromise=null,opened=null,busy=false,generation=0;
    let merged=new Map(),merging=new Set(),mergeQueue=new Map(),mergeTimer=null,mergesInFlight=0,settledWaiters=[],pendingGeom=false;
    let visibleRecords=[],splitCount=0,history=new History(),before=null,label='';
    const status=document.getElementById('editor-status'),done=document.getElementById('block-done');
    let statusTimer=null;

    function notice(text,error=false,lasting=false) {
      if(!status)return;
      clearTimeout(statusTimer);status.textContent=text;status.classList.toggle('error',error);status.hidden=false;
      if(!lasting)statusTimer=setTimeout(()=>{status.hidden=true;},error?10000:5000);
    }
    function hideNotice(){if(status)status.hidden=true;}
    function updates(){
      if(done){done.hidden=!opened;done.textContent='Close Split Block Group';}
      const undo=document.getElementById('editor-undo'),redo=document.getElementById('editor-redo');
      if(undo){
        const off=busy||bridge.readOnly();
        undo.disabled=off||!history.canUndo;redo.disabled=off||!history.canRedo;
        undo.title=history.canUndo?'Undo '+history.commands[history.cursor-1].label:'Undo';
        redo.title=history.canRedo?'Redo '+history.commands[history.cursor].label:'Redo';
      }
    }
    // ============================================================================
    // Undo and redo
    // Takes a snapshot before and after each edit and keeps only what changed.
    // ============================================================================
    function snapshot() {
      const assignments={};
      for(const p of parents){
        const overrides=overridesOf(p);
        if(p.districtId!==null||Object.keys(overrides).length)assignments[p._id]={district:p.districtId,overrides};
      }
      const meta=bridge.meta();
      return {assignments,meta:{count:meta.count,mode:meta.mode},names:copy(meta.names),locked:copy(meta.locked)};
    }
    function begin(text){if(!before&&!busy&&!bridge.readOnly()){before=snapshot();label=text;}}
    function finish(){
      if(!before)return false;
      const start=before;before=null;
      const changed=history.record(label,start,snapshot());
      if(changed){bridge.changed();bridge.persist();}
      updates();return changed;
    }
    async function applySnapshot(state) {
      const entries=Object.entries(state.assignments).filter(([id,v])=>index[id]&&v.overrides&&Object.keys(v.overrides).length);
      const unchanged=new Set();
      for(const p of parents){
        const saved=state.assignments[p._id]||{district:null,overrides:{}},now=overridesOf(p),want=saved.overrides||{};
        if(p._compact&&!p._children&&(saved.district??null)===p.districtId&&Object.keys(now).length===Object.keys(want).length
          &&Object.keys(want).every(k=>Object.hasOwn(now,k)&&now[k]===want[k])){unchanged.add(p._id);continue;}
        p._version=(p._version||0)+1;p.districtId=saved.district??null;
        if(p._compact){p._compact=null;splitCount--;}
      }
      if(entries.length>COMPACT_AT){
        await placeSplits(entries.filter(([id])=>!index[id]._children&&!unchanged.has(id)).map(([id,v])=>[id,v.overrides]));
      }else await ensure(entries.filter(([id])=>!unchanged.has(id)).map(([id])=>id));
      for(const p of parents){
        const saved=state.assignments[p._id]||{district:null,overrides:{}},overrides=saved.overrides||{};
        if(p._children)for(const a of p._children)a.districtId=Object.hasOwn(overrides,a.id)?overrides[a.id]:p.districtId;
      }
      bridge.setMeta({count:state.meta.count,mode:state.meta.mode,names:copy(state.names),locked:copy(state.locked)});
      sync();bridge.refresh();
    }
    async function undoRedo(direction) {
      if(busy||bridge.readOnly())return;
      finish();const oldCursor=history.cursor;
      const next=direction==='undo'?history.undo(snapshot()):history.redo(snapshot());
      if(!next)return;
      busy=true;updates();
      try{await applySnapshot(next);bridge.changed();bridge.persist();notice(direction==='undo'?'Undone':'Redone');}
      catch(error){history.cursor=oldCursor;notice(error.message,true);}
      finally{busy=false;updates();}
    }

    function startWorker() {
      if(workerReady)return workerReady;
      workerReady=(async()=>{
        const tag=document.querySelector('script[src*="polygon-clipping"]');
        if(!tag)throw new Error('The polygon library is not loaded');
        const lib=await (await fetch(tag.src)).text();
        const parts=[lib,document.getElementById('civitas-union-src').textContent,document.getElementById('civitas-worker-src').textContent];
        workerURL=URL.createObjectURL(new Blob(parts.map(p=>p+'\n'),{type:'text/javascript'}));
        worker=spawnWorker();
      })();
      workerReady.catch(()=>{workerReady=null;});
      return workerReady;
    }
    function spawnWorker() {
      const w=new Worker(workerURL);
      w.onmessage=({data})=>{const p=pending.get(data.id);if(!p)return;pending.delete(data.id);data.error?p.reject(new Error(data.error)):p.resolve(data);};
      w.onerror=()=>{for(const p of pending.values())p.reject(new Error('The geometry worker stopped. Reload the map to continue.'));pending.clear();workerReady=null;worker=null;extraWorkers=[];};
      return w;
    }
    let releaseTimer=null;
    function scheduleRelease() {
      clearTimeout(releaseTimer);
      releaseTimer=setTimeout(()=>{if(worker)worker.postMessage({operation:'release'});for(const w of extraWorkers)w.postMessage({operation:'release'});},30000);
    }
    async function request(data,target) {
      await startWorker();
      if(data.operation!=='union')scheduleRelease();
      const w=target||worker;
      return new Promise((resolve,reject)=>{const id=++serial;pending.set(id,{resolve,reject});w.postMessage({...data,id});});
    }
    async function workerPool() {
      await startWorker();
      const mem=navigator.deviceMemory||4,byMemory=mem>=8?3:mem>=4?2:1;
      const wanted=Math.max(1,Math.min(byMemory,(navigator.hardwareConcurrency||2)-1));
      while(extraWorkers.length+1<wanted)extraWorkers.push(spawnWorker());
      return [worker,...extraWorkers.slice(0,wanted-1)];
    }
    function releasePool() {
      for(const w of extraWorkers)w.terminate();
      extraWorkers=[];
    }

    function bbox(rings) {
      const b=[Infinity,Infinity,-Infinity,-Infinity];
      for(const ring of rings)for(const p of ring){b[0]=Math.min(b[0],p[0]);b[1]=Math.min(b[1],p[1]);b[2]=Math.max(b[2],p[0]);b[3]=Math.max(b[3],p[1]);}
      return b;
    }

    function loadManifest() {
      if(manifestPromise)return manifestPromise;
      manifestPromise=fetch(bridge.dataDir()+'blocks/manifest.json').then(r=>{
        if(!r.ok)throw new Error('Block data has not been built for this map yet. Run build_all.py to create it.');
        return r.json();
      }).then(m=>{manifest=m;for(const p of parents){const s=m.parents[p._id];if(s!==undefined)p.atomFile=bridge.dataDir()+'blocks/'+m.shards[s];}return m;});
      manifestPromise.catch(()=>{manifestPromise=null;});
      return manifestPromise;
    }

    // ============================================================================
    // Sharing a unit's figures among its atoms
    // Splits a unit's figures among its blocks so they always add back to the unit.
    // ============================================================================
    function weightsFor(recs,kind) {
      let arr=recs.map(r=>r[kind]||0),sum=arr.reduce((s,v)=>s+v,0);
      if(sum>0)return arr;
      if(kind==='v'){arr=recs.map(r=>r.w||0);sum=arr.reduce((s,v)=>s+v,0);if(sum>0)return arr;}
      return recs.map(r=>r.a||0);
    }
    function buildChildren(parent,recs) {
      const w=weightsFor(recs,'w'),v=weightsFor(recs,'v');
      const known=parent._compact?new Map(parent._compact.ids.map((id,i)=>[id,parent._compact.dist[i]])):null;
      const atoms=recs.map((rec,i)=>{
        const polygons=rec.p,rings=polygons.flat();
        return {id:rec.id,_parent:parent,_polygons:polygons,rings,paths:[null,null,null],bbox:bbox(rings),districtId:known&&known.has(rec.id)?known.get(rec.id):parent.districtId,
          county:parent.county,city:parent.city,precinct:'Block '+String(rec.id).slice(-4),fill:'#e3e5e9',_w:w[i],_v:v[i],estimated:true};
      });
      for(const key of bridge.staticKeys()){
        if(key==='inc_medw'||key==='inc_medw_20'||key==='hv_medw'||key==='hv_medw_20')continue;
        const total=Number(parent[key])||0,kind=bridge.voteWeighted(key)?v:w;
        const parts=allocate(total,kind);
        for(let i=0;i<atoms.length;i++)atoms[i][key]=parts[i];
      }
      const hh=Number(parent.inc_medhh)||0,mw=Number(parent.inc_medw)||0;
      for(const a of atoms)a.inc_medw=hh>0?mw*(a.inc_medhh||0)/hh:0;
      const hh20=Number(parent.inc_medhh_20)||0,mw20=Number(parent.inc_medw_20)||0;
      for(const a of atoms)a.inc_medw_20=hh20>0?mw20*(a.inc_medhh_20||0)/hh20:0;
      const hv=Number(parent.hv_medhh)||0,hvw=Number(parent.hv_medw)||0,hv20=Number(parent.hv_medhh_20)||0,hvw20=Number(parent.hv_medw_20)||0;
      for(const a of atoms){a.hv_medw=hv>0?hvw*(a.hv_medhh||0)/hv:0;a.hv_medw_20=hv20>0?hvw20*(a.hv_medhh_20||0)/hv20:0;}
      for(const a of atoms){a.bboxArea=(a.bbox[2]-a.bbox[0])*(a.bbox[3]-a.bbox[1]);a._atoms=[a];}
      parent._children=atoms;parent._v=v;parent._dyn=null;
      if(parent._compact)parent._compact=null;else splitCount++;
      return atoms;
    }

    // ============================================================================
    // Lightweight split units
    // Keeps maps with thousands of split units light by not building a full object per block.
    // ============================================================================
    const COMPACT_AT=40;
    function overridesOf(p) {
      const out={};
      if(p._children){for(const a of p._children)if(a.districtId!==p.districtId)out[a.id]=a.districtId;}
      else if(p._compact){const c=p._compact;for(let i=0;i<c.ids.length;i++)if(c.dist[i]!==p.districtId)out[c.ids[i]]=c.dist[i];}
      return out;
    }
    function applyCompact(p,unit) {
      p._version=(p._version||0)+1;
      const keys=Object.keys(unit.groups);
      if(keys.length===1){
        p.districtId=keys[0]==='null'?null:Number(keys[0]);
        if(p._compact){p._compact=null;splitCount--;}
        return;
      }
      const recs=unit.ids.map((id,i)=>({w:unit.w[i],v:unit.v[i],a:unit.a[i]}));
      if(!p._compact)splitCount++;
      p._compact={ids:unit.ids,w:weightsFor(recs,'w'),v:weightsFor(recs,'v'),dist:unit.dist,groups:new Map(keys.map(k=>[k,unit.groups[k]])),shapes:null,sig:null,version:-1};
    }
    function compactShapes(p) {
      const c=p._compact,dynamic=bridge.dynamicKeys(),sig=dynamic.map(k=>p[k]||0).join(',');
      if(c.shapes&&c.sig===sig&&c.version===(p._version||0))return c.shapes;
      const names=[...c.groups.keys()],slot=new Map(names.map((k,g)=>[k,g]));
      const W=names.map(()=>0),V=names.map(()=>0);
      for(let i=0;i<c.ids.length;i++){const g=slot.get(String(c.dist[i]));W[g]+=c.w[i];V[g]+=c.v[i];}
      const values=names.map(()=>({}));
      for(const key of bridge.staticKeys()){
        if(key==='inc_medw'||key==='inc_medw_20'||key==='hv_medw'||key==='hv_medw_20')continue;
        const parts=allocate(Number(p[key])||0,bridge.voteWeighted(key)?V:W);
        for(let g=0;g<names.length;g++)values[g][key]=parts[g];
      }
      for(const key of dynamic){
        const parts=allocate(Number(p[key])||0,V);
        for(let g=0;g<names.length;g++)values[g][key]=parts[g];
      }
      const hh=Number(p.inc_medhh)||0,mw=Number(p.inc_medw)||0,hh20=Number(p.inc_medhh_20)||0,mw20=Number(p.inc_medw_20)||0;
      const hvh=Number(p.hv_medhh)||0,hvw=Number(p.hv_medw)||0,hvh20=Number(p.hv_medhh_20)||0,hvw20=Number(p.hv_medw_20)||0;
      const shapes=names.map((k,g)=>{
        const f=values[g],district=k==='null'?null:Number(k),polygons=c.groups.get(k),rings=polygons.flat();
        f.inc_medw=hh>0?mw*(f.inc_medhh||0)/hh:0;f.inc_medw_20=hh20>0?mw20*(f.inc_medhh_20||0)/hh20:0;
        f.hv_medw=hvh>0?hvw*(f.hv_medhh||0)/hvh:0;f.hv_medw_20=hvh20>0?hvw20*(f.hv_medhh_20||0)/hvh20:0;
        setElectionMargin(f);
        f.inc_med=f.inc_medhh>0?f.inc_medw/f.inc_medhh:0;f.age_avg=f.age_total>0?f.age_sum/f.age_total:0;f.hv_med=f.hv_medhh>0?f.hv_medw/f.hv_medhh:0;f.yb_avg=f.yb_total>0?f.yb_sum/f.yb_total:0;
        const s={...f,county:p.county,city:p.city,precinct:p.precinct+' · '+(district===null?'unassigned':'District '+district),districtId:district,
          _polygons:polygons,rings,displayRings:rings,_merged:polygons,paths:[null,null,null],_parent:p,_atoms:[],_signature:'c|'+p._id+'|'+k,
          blockId:null,estimated:true,fill:'#e3e5e9'};
        s.bbox=bbox(rings);s.bboxArea=(s.bbox[2]-s.bbox[0])*(s.bbox[3]-s.bbox[1]);
        return s;
      });
      if(c.shapes)for(const s of c.shapes)bridge.markDirty(s.districtId);
      for(const s of shapes)bridge.markDirty(s.districtId);
      c.shapes=shapes;c.sig=sig;c.version=p._version||0;
      return shapes;
    }
    function unionPolygons(list) {
      try{return globalThis.polygonClipping.union(...list);}catch(error){return list.flat();}
    }
    function remapCompact(p,fn) {
      const c=p._compact;let changed=false;
      const lists=new Map();
      for(const [k,polygons] of c.groups){
        const d=k==='null'?null:Number(k),nd=fn(d);
        if(nd!==d){changed=true;bridge.markDirty(d);bridge.markDirty(nd);}
        const nk=String(nd);
        if(!lists.has(nk))lists.set(nk,[]);
        lists.get(nk).push(polygons);
      }
      if(!changed)return false;
      for(let i=0;i<c.dist.length;i++)c.dist[i]=fn(c.dist[i]);
      p._version=(p._version||0)+1;
      if(lists.size===1){
        p.districtId=lists.keys().next().value==='null'?null:Number(lists.keys().next().value);
        p._compact=null;splitCount--;
        return true;
      }
      c.groups=new Map([...lists].map(([nk,l])=>[nk,l.length===1?l[0]:unionPolygons(l)]));
      c.shapes=null;c.trimmed=false;
      if(!c.groups.has(String(p.districtId))){
        const weight=new Map();
        for(let i=0;i<c.ids.length;i++)weight.set(c.dist[i],(weight.get(c.dist[i])||0)+c.v[i]);
        let best=null,most=-1;
        for(const [d,x] of weight)if(x>most){most=x;best=d;}
        p.districtId=best;
      }
      return true;
    }
    async function placeSplits(entries,progress) {
      await loadManifest();
      const token=generation,byFile=new Map();
      for(const [id,ov] of entries){
        const p=index[id];
        if(!p)continue;
        if(!p.atomFile)throw new Error('Block data is unavailable for '+p.precinct);
        if(!byFile.has(p.atomFile))byFile.set(p.atomFile,[]);
        byFile.get(p.atomFile).push([id,ov]);
      }
      const files=[...byFile].sort((a,b)=>b[1].length-a[1].length),pool=await workerPool();
      let done=0,next=0;
      try{
      await Promise.all(pool.map(async w=>{
        while(next<files.length){
          const [file,list]=files[next++];
          for(let o=0;o<list.length;o+=25){
            const slice=list.slice(o,o+25),units={};
            for(const [id,ov] of slice)units[id]={home:index[id].districtId,ov,subject:index[id].rings};
            const data=await request({operation:'fragments',url:new URL(file,location.href).href,units},w);
            if(token!==generation)throw new Error('The map changed while loading blocks.');
            for(const [id,unit] of Object.entries(data.units))if(unit)applyCompact(index[id],unit);
            done+=slice.length;
            if(progress)progress(done,entries.length);
            await new Promise(resolve=>setTimeout(resolve,0));
          }
        }
      }));
      }finally{releasePool();}
    }
    function refreshDynamic(parent) {
      const keys=bridge.dynamicKeys();
      const sig=keys.map(k=>parent[k]||0).join(',');
      if(parent._dyn===sig)return;
      parent._dyn=sig;
      for(const key of keys){
        const parts=allocate(Number(parent[key])||0,parent._v);
        for(let i=0;i<parent._children.length;i++)parent._children[i][key]=parts[i];
      }
      for(const a of parent._children){
        setElectionMargin(a);
        a.inc_med=a.inc_medhh>0?a.inc_medw/a.inc_medhh:0;a.age_avg=a.age_total>0?a.age_sum/a.age_total:0;a.hv_med=a.hv_medhh>0?a.hv_medw/a.hv_medhh:0;a.yb_avg=a.yb_total>0?a.yb_sum/a.yb_total:0;
      }
      parent._version=(parent._version||0)+1;
    }

    async function ensure(ids) {
      await loadManifest();
      const token=generation,batches=new Map();
      for(const id of ids){
        const p=index[id];
        if(!p)throw new Error('This map refers to an unknown '+bridge.unit()+': '+id);
        if(p._children)continue;
        if(!p.atomFile)throw new Error('Block data is unavailable for '+p.precinct);
        if(!batches.has(p.atomFile))batches.set(p.atomFile,[]);
        batches.get(p.atomFile).push(id);
      }
      for(const [file,keys] of batches){
        for(let offset=0;offset<keys.length;offset+=LOAD_BATCH){
          const data=await request({url:new URL(file,location.href).href,parents:keys.slice(offset,offset+LOAD_BATCH)});
          if(token!==generation)throw new Error('The map changed while loading blocks.');
          for(const [id,recs] of Object.entries(data.parents)){
            const parent=index[id];
            if(parent._children)continue;
            buildChildren(parent,recs);
            parent._version=(parent._version||0)+1;
          }
          await new Promise(resolve=>setTimeout(resolve,0));
        }
      }
    }

    // ============================================================================
    // Visible shapes
    // Chooses which shapes are shown and builds them.
    // ============================================================================
    function groupShape(p,atoms,key,blockId,difference) {
      if(atoms.length===1&&opened===p)return atoms[0];
      const values=aggregate(atoms,bridge.allKeys()),rings=atoms.flatMap(a=>a.rings),signature=atoms.map(a=>a.id).join(',')+'@'+p._id;
      const cached=merged.get(signature);
      const g={...values,county:p.county,city:p.city,precinct:blockId?'Block '+String(blockId).slice(-4):p.precinct+' · '+(key==='null'?'unassigned':'District '+key),
        districtId:atoms[0].districtId,_polygons:atoms.flatMap(a=>a._polygons),rings,displayRings:cached?cached.flat():null,_merged:cached||null,paths:[null,null,null],
        _parent:p,_atoms:atoms,_signature:signature,blockId,estimated:true,fill:'#e3e5e9'};
      g.bbox=bbox(g.rings);g.bboxArea=(g.bbox[2]-g.bbox[0])*(g.bbox[3]-g.bbox[1]);
      if(!merged.has(signature)&&!merging.has(signature)){
        const vertices=rings.reduce((n,r)=>n+r.length,0);
        merging.add(signature);mergeQueue.set(signature,{parent:p,vertices,polygons:atoms.map(a=>a._polygons),difference});
        if(!mergeTimer)mergeTimer=setTimeout(flushMerges,0);
      }
      return g;
    }
    function settleMerges() {
      if(mergeQueue.size||mergesInFlight)return;
      const waiters=settledWaiters;settledWaiters=[];for(const resolve of waiters)resolve();
    }
    function flushMerges() {
      mergeTimer=null;if(!mergeQueue.size)return;
      const items=[...mergeQueue].sort((a,b)=>a[1].vertices-b[1].vertices);mergeQueue=new Map();
      for(let i=0;i<items.length;){
        const batch=new Map();let vertices=0;
        while(i<items.length&&(!batch.size||vertices+items[i][1].vertices<=BATCH_VERTEX_LIMIT)){batch.set(items[i][0],items[i][1]);vertices+=items[i][1].vertices;i++;}
        sendMerges(batch);
      }
    }
    function sendMerges(batch) {
      const token=generation,groups={};let settled=false;
      for(const [signature,item] of batch)groups[signature]=item.difference?{polygons:item.polygons,difference:item.difference}:item.polygons;
      mergesInFlight+=batch.size;
      const settle=()=>{if(settled)return;settled=true;mergesInFlight-=batch.size;if(token===generation)for(const signature of batch.keys())merging.delete(signature);settleMerges();};
      request({operation:'union',groups}).then(data=>{
        settle();
        if(token!==generation)return;
        for(const [signature,polygons] of Object.entries(data.groups)){merged.set(signature,polygons);if(merged.size>20000)merged.delete(merged.keys().next().value);}
        for(const [signature] of Object.entries(data.errors||{}))merged.set(signature,null);
        let changed=false;
        for(const current of visibleRecords){
          const polygons=Object.hasOwn(data.groups,current._signature)?data.groups[current._signature]:null;
          if(!polygons)continue;
          current.displayRings=polygons.flat();current.displayPaths=null;current._merged=polygons;current._snapped=null;changed=true;
          bridge.markDirty(current.districtId);
        }
        if(changed)pendingGeom=true;
        if(pendingGeom&&!mergeQueue.size&&!mergesInFlight){pendingGeom=false;bridge.geometryChanged();}
      }).catch(error=>{settle();if(token===generation)notice('Block outlines could not merge: '+error.message,true);});
    }
    function parentShapes(p) {
      if(!p._children||!p._children.length)return p._compact?compactShapes(p):[p];
      refreshDynamic(p);
      const cache=p._viewCache;
      if(cache&&cache.version===(p._version||0)&&cache.open===(opened===p))return cache.shapes;
      const groups=new Map();
      for(const a of p._children){
        const key=opened===p?a.id+'|'+a.districtId:String(a.districtId);
        if(!groups.has(key))groups.set(key,[]);
        groups.get(key).push(a);
      }
      let shapes;
      if(opened!==p&&groups.size===1){
        p.districtId=p._children[0].districtId;shapes=[p];
      }else{
        const ranked=[...groups.values()].map(atoms=>({atoms,vertices:atoms.reduce((n,a)=>n+a.rings.reduce((m,r)=>m+r.length,0),0)}));
        const total=ranked.reduce((n,g)=>n+g.vertices,0);
        let members=null;shapes=[];
        for(const {atoms,vertices} of ranked){
          let difference=null;
          if(opened!==p&&p.rings&&p.rings.length&&vertices*2>total){
            members??=new Set(atoms);
            difference={subject:p.rings,clips:[p._children.filter(a=>!members.has(a)).map(a=>a._polygons)]};
          }
          shapes.push(groupShape(p,atoms,String(atoms[0].districtId),opened===p?atoms[0].id:null,difference));
        }
      }
      if(cache)for(const s of cache.shapes)bridge.markDirty(s.districtId);
      for(const s of shapes)bridge.markDirty(s.districtId);
      p._viewCache={version:p._version||0,open:opened===p,shapes};
      return shapes;
    }
    function sync() {
      const visible=[];
      for(const p of parents){
        if((!p._children||!p._children.length)&&!p._compact)visible.push(p);
        else for(const s of parentShapes(p))visible.push(s);
      }
      visibleRecords=visible;
      bridge.shapes(visible);
      updates();
    }

    // ============================================================================
    // Opening and painting
    // Opens a unit into its blocks and paints blocks into districts.
    // ============================================================================
    function releaseIfUniform(p) {
      if(!p||p===opened||!p._children||!p._children.length)return;
      const d=p._children[0].districtId;
      for(const a of p._children)if(a.districtId!==d)return;
      p.districtId=d;p._children=null;p._v=null;p._dyn=null;p._viewCache=null;p._version=(p._version||0)+1;splitCount--;
    }
    function closeBlocks(){if(!opened)return;const was=opened;opened=null;was._version=(was._version||0)+1;releaseIfUniform(was);sync();bridge.refresh();}
    async function openBlocks(p) {
      if(busy)return;
      busy=true;updates();notice('Loading blocks…',false,true);
      try{
        const previous=opened;
        await ensure([p._id]);
        if(previous){previous._version=(previous._version||0)+1;}
        opened=p;p._version=(p._version||0)+1;releaseIfUniform(previous);sync();bridge.zoom(p.bbox);bridge.refresh();
        notice('Paint individual blocks. Close Split Block Group returns to the full map.');
      }catch(error){notice(error.message,true);}finally{busy=false;updates();}
    }
    function assignAtoms(atoms,district,locks) {
      const changed=[];
      for(const a of atoms){
        if(a.districtId!==null&&locks[a.districtId])continue;
        if(a.districtId===district)continue;
        bridge.markDirty(a.districtId);bridge.markDirty(district);
        a.districtId=district;a._parent._version=(a._parent._version||0)+1;changed.push(a);
      }
      return changed;
    }
    function cityKind(x,name) {
      const rings=x.rings;
      if(!rings||!rings.length)return x.city===name?'in':'out';
      let n=0;for(const r of rings)n+=r.length;
      const step=Math.max(1,Math.floor(n/24));
      let inside=0,total=0,k=0;
      for(const r of rings)for(const pt of r){
        if(k++%step)continue;
        total++;if(bridge.inCity(name,pt[0],pt[1]))inside++;
      }
      if(!total)return 'out';
      if(inside===total)return 'in';
      if(inside===0)return cityInsideUnit(rings,name)?'mixed':'out';
      return 'mixed';
    }
    function cityInsideUnit(rings,name) {
      const cityRings=bridge.cityRings(name);
      if(!cityRings)return false;
      for(const cr of cityRings){
        if(!cr.length)continue;
        const px=cr[0][0],py=cr[0][1];
        let inside=false;
        for(const r of rings)if(ringHas(r,px,py))inside=!inside;
        if(inside)return true;
      }
      return false;
    }
    function ringHas(ring,x,y) {
      let inside=false;
      for(let i=0,j=ring.length-1;i<ring.length;j=i++){
        const xi=ring[i][0],yi=ring[i][1],xj=ring[j][0],yj=ring[j][1];
        if((yi>y)!==(yj>y)&&x<(xj-xi)*(y-yi)/(yj-yi)+xi)inside=!inside;
      }
      return inside;
    }
    function polysInCity(polygons,name) {
      if(!polygons||!polygons.length||!polygons[0].length)return false;
      const inPoly=(x,y)=>polygons.some(poly=>ringHas(poly[0],x,y)&&!poly.slice(1).some(h=>ringHas(h,x,y)));
      let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity,sx=0,sy=0;
      const first=polygons[0][0];
      for(const poly of polygons)for(const pt of poly[0]){x0=Math.min(x0,pt[0]);y0=Math.min(y0,pt[1]);x1=Math.max(x1,pt[0]);y1=Math.max(y1,pt[1]);}
      for(const pt of first){sx+=pt[0];sy+=pt[1];}
      const pts=[],mx=sx/first.length,my=sy/first.length;
      if(inPoly(mx,my))pts.push([mx,my]);
      for(const fx of [0.25,0.75])for(const fy of [0.25,0.75]){
        const x=x0+(x1-x0)*fx,y=y0+(y1-y0)*fy;
        if(inPoly(x,y))pts.push([x,y]);
      }
      if(!pts.length){
        const step=Math.max(1,Math.floor(first.length/12));
        let inside=0,total=0;
        for(let i=0;i<first.length;i+=step){total++;if(bridge.inCity(name,first[i][0],first[i][1]))inside++;}
        return total>0&&inside*2>total;
      }
      let hit=0;
      for(const pt of pts)if(bridge.inCity(name,pt[0],pt[1]))hit++;
      return hit*2>pts.length||(hit*2===pts.length&&bridge.inCity(name,pts[0][0],pts[0][1]));
    }
    function atomInCity(a,name) { return polysInCity(a._polygons,name); }
    function cityFraction(polygons,name) {
      if(!polygons||!polygons.length||!polygons[0].length)return 0;
      const inPoly=(x,y)=>polygons.some(poly=>ringHas(poly[0],x,y)&&!poly.slice(1).some(h=>ringHas(h,x,y)));
      let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
      for(const poly of polygons)for(const pt of poly[0]){x0=Math.min(x0,pt[0]);y0=Math.min(y0,pt[1]);x1=Math.max(x1,pt[0]);y1=Math.max(y1,pt[1]);}
      const N=6;let total=0,hit=0;
      for(let i=0;i<N;i++)for(let j=0;j<N;j++){
        const x=x0+(x1-x0)*(i+0.5)/N,y=y0+(y1-y0)*(j+0.5)/N;
        if(!inPoly(x,y))continue;
        total++;if(bridge.inCity(name,x,y))hit++;
      }
      return total?hit/total:(polysInCity(polygons,name)?1:0);
    }
    async function cityShares(name) {
      const box=bridge.cityBox(name);
      if(!box)return null;
      const out=[],byFile=new Map();
      for(const x of parents){
        const b=x.bbox;
        if(!b||b[2]<box[0]||b[0]>box[2]||b[3]<box[1]||b[1]>box[3])continue;
        const kind=cityKind(x,name);
        if(kind==='out')continue;
        if(kind==='in'){out.push({unit:x,fw:1,fv:1});continue;}
        await loadManifest();
        if(!x.atomFile){if(x.city===name)out.push({unit:x,fw:1,fv:1});continue;}
        if(!byFile.has(x.atomFile))byFile.set(x.atomFile,[]);
        byFile.get(x.atomFile).push(x._id);
      }
      for(const [file,ids] of byFile){
        for(let o=0;o<ids.length;o+=LOAD_BATCH){
          const data=await request({url:new URL(file,location.href).href,parents:ids.slice(o,o+LOAD_BATCH)});
          for(const [id,recs] of Object.entries(data.parents)){
            const w=weightsFor(recs,'w'),v=weightsFor(recs,'v');
            let tw=0,iw=0,tv=0,iv=0;
            recs.forEach((rec,i)=>{
              tw+=w[i];tv+=v[i];
              const f=cityFraction(rec.p,name);iw+=w[i]*f;iv+=v[i]*f;
            });
            if(index[id])out.push({unit:index[id],fw:tw?iw/tw:0,fv:tv?iv/tv:0});
          }
          await new Promise(resolve=>setTimeout(resolve,0));
        }
      }
      return out;
    }
    function applyCity(name,target,locks) {
      const box=bridge.cityBox(name),changed=[],crossing=[];
      const moveCompact=x=>remapCompact(x,d=>(d!==null&&locks[d])?d:target);
      for(const x of parents){
        const b=x.bbox;
        if(!b||b[2]<box[0]||b[0]>box[2]||b[3]<box[1]||b[1]>box[3])continue;
        const kind=cityKind(x,name);
        if(kind==='out')continue;
        if(kind==='mixed'){crossing.push(x);continue;}
        if(x._children)changed.push(...assignAtoms(x._children,target,locks));
        else if(x._compact){if(moveCompact(x))changed.push(x);}
        else if((x.districtId===null||!locks[x.districtId])&&x.districtId!==target){bridge.markDirty(x.districtId);bridge.markDirty(target);x.districtId=target;changed.push(x);}
      }
      if(crossing.length){
        const start=before;before=null;
        busy=true;updates();notice('Cutting '+crossing.length+' units along the city line…',false,true);
        (async()=>{
          try{
            if(crossing.length>COMPACT_AT){
              await loadManifest();
              const entries=[],byFile=new Map();
              for(const x of crossing){
                if(x._children){assignAtoms(x._children.filter(a=>atomInCity(a,name)),target,locks);if(x!==opened)releaseIfUniform(x);continue;}
                if(!x.atomFile)continue;
                if(!byFile.has(x.atomFile))byFile.set(x.atomFile,[]);
                byFile.get(x.atomFile).push(x._id);
              }
              for(const [file,ids] of byFile){
                for(let o=0;o<ids.length;o+=LOAD_BATCH){
                  const data=await request({url:new URL(file,location.href).href,parents:ids.slice(o,o+LOAD_BATCH)});
                  for(const [id,recs] of Object.entries(data.parents)){
                    const x=index[id];if(!x)continue;
                    const ov=overridesOf(x);
                    for(const rec of recs){
                      if(!polysInCity(rec.p,name))continue;
                      const cur=Object.hasOwn(ov,rec.id)?ov[rec.id]:x.districtId;
                      if(cur!==null&&locks[cur])continue;
                      if(target===x.districtId)delete ov[rec.id];else ov[rec.id]=target;
                    }
                    entries.push([id,ov]);
                  }
                  await new Promise(resolve=>setTimeout(resolve,0));
                }
              }
              if(entries.length)await placeSplits(entries);
            }else{
              await ensure(crossing.map(x=>x._id));
              for(const x of crossing){
                if(!x._children)continue;
                assignAtoms(x._children.filter(a=>atomInCity(a,name)),target,locks);
                if(x!==opened)releaseIfUniform(x);
              }
            }
            hideNotice();
          }catch(error){notice(error.message,true);}
          finally{
            busy=false;
            if(start){const did=history.record(label,start,snapshot());if(did){bridge.changed();bridge.persist();}}
            updates();sync();bridge.refresh();
          }
        })();
      }
      return changed;
    }
    function apply(s,tool,paintBy,district,locks,isStroke) {
      if(busy||bridge.readOnly())return [];
      const p=s._parent||s;
      const target=tool==='eraser'?null:district;
      if(paintBy==='block'){
        if(opened!==p){
          if(isStroke&&opened)return [];
          if(!p.atomFile&&!manifest&&!manifestPromise){/* first use: loadManifest runs inside openBlocks */}
          openBlocks(p);return [];
        }
        const changed=assignAtoms(s._atoms||[s],target,locks);
        return changed;
      }
      const split=x=>!!x._children||!!x._compact;
      const moveCompact=x=>remapCompact(x,d=>(d!==null&&locks[d])?d:target);
      if(paintBy==='city'&&p.city&&bridge.cityBox(p.city))return applyCity(p.city,target,locks);
      if(paintBy==='county'||(paintBy==='city'&&p.city)){
        if(!splitCount)return null;
        const list=paintBy==='city'?parents.filter(x=>x.city===p.city):parents.filter(x=>x.county===p.county);
        if(!list.some(split))return null;
        const changed=[];
        for(const x of list){
          if(x._children)changed.push(...assignAtoms(x._children,target,locks));
          else if(x._compact){if(moveCompact(x))changed.push(x);}
          else if((x.districtId===null||!locks[x.districtId])&&x.districtId!==target){bridge.markDirty(x.districtId);bridge.markDirty(target);x.districtId=target;changed.push(x);}
        }
        return changed;
      }
      if(p._compact&&!p._children)return moveCompact(p)?[p]:[];
      if(!p._children)return null;
      return assignAtoms(s._atoms||p._children,target,locks);
    }

    // ============================================================================
    // Saving and restoring
    // Stores the split units with a map and rebuilds them when it is reopened.
    // ============================================================================
    function exportState() {
      const blockOverrides={};
      for(const p of parents){
        if(!p._children&&!p._compact)continue;
        const overrides=overridesOf(p);
        if(Object.keys(overrides).length)blockOverrides[p._id]=overrides;
      }
      const out=Object.keys(blockOverrides).length?{blockOverrides}:{};
      if(history.commands.length)out.history=history.persistent();
      return out;
    }
    async function restore(source,progress) {
      source=source&&typeof source==='object'?source:{};
      let overrides=source.blockOverrides;
      history=new History(source.history&&Array.isArray(source.history.commands)?source.history:null);before=null;
      overrides=overrides&&typeof overrides==='object'&&!Array.isArray(overrides)?overrides:{};
      for(const p of parents){
        p._version=(p._version||0)+1;
        if(p._compact){p._compact=null;splitCount--;}
        if(p._children)for(const a of p._children)a.districtId=p.districtId;
      }
      opened=null;
      const ids=Object.keys(overrides).filter(id=>index[id]);
      if(ids.length){
        busy=true;updates();
        try{
          if(ids.length>COMPACT_AT){
            await placeSplits(ids.filter(id=>!index[id]._children).map(id=>[id,overrides[id]]),progress);
            for(const id of ids){
              const p=index[id],saved=overrides[id];
              if(!p._children)continue;
              const valid=new Set(p._children.map(a=>a.id));
              for(const a of p._children)if(Object.hasOwn(saved,a.id)&&valid.has(a.id)){const d=saved[a.id];a.districtId=d===null||Number.isInteger(d)?d:p.districtId;}
              p._version=(p._version||0)+1;
            }
            ids.length=0;
          }else for(let o=0;o<ids.length;o+=100){
            await ensure(ids.slice(o,o+100));
            if(progress)progress(Math.min(o+100,ids.length),ids.length);
          }
          for(const id of ids){
            const p=index[id],saved=overrides[id],valid=new Set(p._children.map(a=>a.id));
            for(const a of p._children)if(Object.hasOwn(saved,a.id)&&valid.has(a.id)){
              const d=saved[a.id];a.districtId=d===null||Number.isInteger(d)?d:p.districtId;
            }
            p._version=(p._version||0)+1;
          }
        }catch(error){notice('Some saved blocks could not be restored: '+error.message,true);}
        finally{busy=false;updates();}
      }
      sync();
    }
    function reduceCount(n) {
      for(const p of parents){
        if(p._compact&&!p._children){remapCompact(p,d=>d!==null&&d>n?null:d);continue;}
        if(!p._children)continue;
        let hit=false;
        for(const a of p._children)if(a.districtId>n){bridge.markDirty(a.districtId);a.districtId=null;hit=true;}
        if(hit)p._version=(p._version||0)+1;
      }
    }
    function clearAssignments() {
      for(const p of parents){
        if(p._compact){p._compact=null;splitCount--;p._version=(p._version||0)+1;}
        if(p._children){for(const a of p._children)a.districtId=null;p._version=(p._version||0)+1;}
      }
      opened=null;history=new History();before=null;updates();
    }

    const api={
      initialize(records){
        generation++;parents=records.slice();index=Object.fromEntries(parents.map(p=>[p._id,p]));
        splitCount=0;opened=null;history=new History();before=null;merged.clear();merging.clear();mergeQueue.clear();settleMerges();visibleRecords=[];
        manifest=null;manifestPromise=null;
        sync();
      },
      apply,cityShares,sync,closeBlocks,openBlocks,notice,restore,exportState,reduceCount,clearAssignments,begin,finish,undoRedo,
      swapStatic(visit){
        for(const p of parents){
          visit(p);
          if(p._children){for(const a of p._children)visit(a);p._dyn=null;p._viewCache=null;}
          if(p._compact){p._compact.shapes=null;p._compact.sig=null;}
          p._version=(p._version||0)+1;
        }
      },
      probe(){return loadManifest().then(()=>true,()=>false);},
      reviewPieces(fn){
        let moved=0;
        for(const p of parents){
          if(!p._compact||p._children)continue;
          const map=new Map();
          for(const [k,polygons] of p._compact.groups){
            const d=k==='null'?null:Number(k),to=fn(d,polygons);
            if(to!==undefined&&to!==null&&to!==d)map.set(d,to);
          }
          if(map.size){remapCompact(p,d=>map.has(d)?map.get(d):d);moved+=map.size;}
        }
        return moved;
      },
      trimPieces(fn){
        let n=0;
        for(const p of parents){
          if(!p._compact||p._children)continue;
          const next=fn(p._compact.groups,p._id,p._compact.dist);
          if(!next)continue;
          for(const k of p._compact.groups.keys())bridge.markDirty(k==='null'?null:Number(k));
          p._compact.groups=next;p._compact.shapes=null;p._compact.trimmed=true;p._version=(p._version||0)+1;n++;
        }
        return n;
      },
      async blockPoints(){
        const m=await loadManifest();
        if(!m.points)return null;
        return Promise.all(Object.values(m.points).map(async name=>{
          const r=await fetch(bridge.dataDir()+'blocks/'+name);
          if(!r.ok)throw new Error('Could not load block points ('+r.status+')');
          return JSON.parse(await new Response(r.body.pipeThrough(new DecompressionStream('gzip'))).text());
        }));
      },
      overlay(ctx,scale){if(opened){ctx.strokeStyle='#24cbd1';ctx.lineWidth=2.5/scale;ctx.stroke(bridge.path(opened));}},
      mergesSettled:()=>mergeQueue.size||mergesInFlight?new Promise(resolve=>settledWaiters.push(resolve)):Promise.resolve(),
      get parents(){return parents;},get opened(){return opened;},get busy(){return busy;},get ready(){return manifestPromise||Promise.resolve();}
    };
    if(done)done.addEventListener('click',closeBlocks);
    const undoButton=document.getElementById('editor-undo'),redoButton=document.getElementById('editor-redo');
    if(undoButton){undoButton.addEventListener('click',()=>undoRedo('undo'));redoButton.addEventListener('click',()=>undoRedo('redo'));}
    document.addEventListener('keydown',event=>{
      if(event.target&&event.target.closest&&event.target.closest('input,textarea,[contenteditable="true"]'))return;
      if(event.key==='Escape'&&opened){closeBlocks();return;}
      if(!(event.metaKey||event.ctrlKey))return;
      const key=event.key.toLowerCase();
      if(key==='z'){event.preventDefault();undoRedo(event.shiftKey?'redo':'undo');}
      else if(key==='y'&&event.ctrlKey){event.preventDefault();undoRedo('redo');}
    });
    updates();return api;
  };
})(globalThis);

</script>
<script>
(function() {
  // ============================================================================
  // Page elements and shared state
  // Looks up the page's elements and holds the state shared by the whole editor.
  // ============================================================================
  var canvas = document.getElementById('map');
  var ctx = canvas.getContext('2d');
  var loading = document.getElementById('loading');
  var placeholder = document.getElementById('placeholder');
  var detail = document.getElementById('detail');
  var elPrecinct = document.getElementById('d-precinct');
  var elCounty = document.getElementById('d-county');
  var fitEpoch = 0, fitWatcher = window.ResizeObserver ? new ResizeObserver(function() { fitEpoch++; }) : null;
  // ============================================================================
  // Detail box and geography labels
  // Fills the detail box and applies the state's names for its geography levels.
  // ============================================================================
  function fitName(el) {
    var key = null;
    if (fitWatcher) {
      if (!el._fitWatched && el.parentNode) { el._fitWatched = true; fitWatcher.observe(el.parentNode); }
      key = fitEpoch + '|' + el.textContent;
      if (el._fitWatched && el._fitKey === key) return;
    }
    el.style.fontSize = '';
    var size = parseFloat(getComputedStyle(el).fontSize);
    while (el.scrollWidth > el.clientWidth && size > 8) { size -= 0.5; el.style.fontSize = size + 'px'; }
    el._fitKey = key;
  }
  var elDemName = document.getElementById('d-dem-name');
  var elRepName = document.getElementById('d-rep-name');
  var elDem = document.getElementById('d-dem');
  var elDemPct = document.getElementById('d-dem-pct');
  var elRep = document.getElementById('d-rep');
  var elRepPct = document.getElementById('d-rep-pct');
  var elOtherRow = document.getElementById('d-other-row');
  var elOther = document.getElementById('d-other');
  var elOtherPct = document.getElementById('d-other-pct');
  var elRestRow = document.getElementById('d-rest-row'), elRest = document.getElementById('d-rest'), elRestPct = document.getElementById('d-rest-pct');
  var elMargin = document.getElementById('d-margin');
  // Shrinks a row's value until it fits beside its label (a long one, like the Tabula America Index class, would be cut off).
  function fitRowValue(el) {
    el.style.fontSize = '';
    var row = el.parentNode, room = row.clientWidth - 80;
    if (room <= 0) return;
    var size = parseFloat(getComputedStyle(el).fontSize), min = size * 0.6;
    while (el.getBoundingClientRect().width > room && size > min) {
      size -= 0.5;
      el.style.fontSize = size + 'px';
    }
  }
  function fillPopRow(prefix, values, isBG) {
    var onLayer = layerMode === 'population';
    var L = popLayerFor(prefix === 'd' ? popBaseline : (onLayer ? popKey : popBaseline));
    document.getElementById(prefix + '-pop-label').textContent = L.rowLabel + (!isBG || L.est ? ' (est.)' : '');
    var popEl = document.getElementById(prefix + '-pop');
    popEl.textContent = layerText(values, L);
    fitRowValue(popEl);
    if (prefix === 'd') {
      var layerRow = document.getElementById('d-layer-row');
      var LL = popLayerFor(popKey);
      layerRow.hidden = !(onLayer && popKey !== popBaseline);
      if (!layerRow.hidden) {
        document.getElementById('d-layer-label').textContent = LL.rowLabel + (!isBG || LL.est ? ' (est.)' : '');
        var layerEl = document.getElementById('d-layer');
        layerEl.textContent = layerText(values, LL);
        fitRowValue(layerEl);
      }
    }
  }
  var legendRepShort = document.getElementById('legend-rep-short');
  var legendDemShort = document.getElementById('legend-dem-short');
  var activeRace = null;

  var STATES = {
__STATES_JS__  };
  var GEO_LABELS = { precinct: 'Precincts (2024)', blockgroup: 'Block Groups' };
  var GEO_UNITS = { precinct: ['precinct', 'precincts'], blockgroup: ['block group', 'block groups'] };
  var LOWER_CHAMBERS = __LOWER_CHAMBERS_JS__;   // what each state calls its lower chamber
  function lowerChamber() { return LOWER_CHAMBERS[currentState ? currentState.base : '__STATE_BASE__'] || 'State House'; }
  var currentState = null;
  var loadedStateKey = null;

  function geoUnit(plural) {
    var g = currentState ? currentState.geo : 'precinct';
    return GEO_UNITS[g][plural ? 1 : 0];
  }
  function capFirst(t) { return t.replace(/(^|\s)\S/g, function(c) { return c.toUpperCase(); }); }
  function fillGeoTemplate(t) {
    return t.replace(/\{Units\}/g, capFirst(geoUnit(true))).replace(/\{Unit\}/g, capFirst(geoUnit(false)))
      .replace(/\{units\}/g, geoUnit(true)).replace(/\{unit\}/g, geoUnit(false));
  }
  function applyGeoLabels() {
    Array.prototype.forEach.call(document.querySelectorAll('[data-geo-text]'), function(el) {
      el.textContent = fillGeoTemplate(el.getAttribute('data-geo-text'));
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-geo-title]'), function(el) {
      el.title = fillGeoTemplate(el.getAttribute('data-geo-title'));
    });
  }
  var racesBootstrapped = false;
  var allRaces = [];
  var selectedRaceKey = null;
  var currentMapId = null;
  var currentSid = null;
  var mapReadOnly = false;
  var IS_DESKTOP = location.protocol === 'civitas:';
  var FILE_SHARING = true;

  // ============================================================================
  // Map ids and drafts
  // Names the unsaved draft of the map being edited and clears it.
  // ============================================================================
  function draftKey(id) { return 'civitas-draft-' + id; }

  // Saved maps and autosaved drafts are large, and the browser's own storage holds only about 5 MB. In the desktop app they are
  // kept as files in the saved-maps folder (see main.js / preload.js) and held in memory while the app runs; everything else
  // (and the website) uses the browser storage as before.
  var CivStore = (function() {
    var files = window.civitasFiles || null, mem = {}, ls = window.localStorage;
    function big(k) { return /^civitas-(districts|draft-)/.test(k); }
    function has(k) { return Object.prototype.hasOwnProperty.call(mem, k); }
    if (files) {
      try { mem = files.readAll() || {}; } catch (err) { mem = {}; }
      try {   // maps the browser storage held before: copy them to files, and only then free the browser storage
        var old = [];
        for (var i = 0; i < ls.length; i++) { var k0 = ls.key(i); if (big(k0)) old.push(k0); }
        old.forEach(function(k) {
          var v = ls.getItem(k);
          if (has(k) || files.writeSync(k, v)) { if (!has(k)) mem[k] = v; ls.removeItem(k); }
        });
      } catch (err) {}
    }
    return {
      getItem: function(k) { if (files && big(k)) return has(k) ? mem[k] : null; return ls.getItem(k); },
      setItem: function(k, v) { if (files && big(k)) { v = String(v); mem[k] = v; files.write(k, v); return; } ls.setItem(k, v); },
      removeItem: function(k) { if (files && big(k)) { delete mem[k]; files.remove(k); return; } ls.removeItem(k); },
      keys: function() {
        var out = [];
        for (var i = 0; i < ls.length; i++) out.push(ls.key(i));
        if (files) Object.keys(mem).forEach(function(k) { if (out.indexOf(k) < 0) out.push(k); });
        return out;
      },
      key: function(i) { return this.keys()[i] === undefined ? null : this.keys()[i]; },
      get length() { return this.keys().length; },
    };
  })();

  function allocateMapId() {
    var n = 0;
    try { n = parseInt(CivStore.getItem('civitas-next-map-id'), 10) || 0; } catch (err) {}
    n += 1;
    try { CivStore.setItem('civitas-next-map-id', String(n)); } catch (err) {}
    return n;
  }

  function clearCurrentDraft() {
    if (currentMapId !== null) {
      try { CivStore.removeItem(draftKey(currentMapId)); } catch (err) {}
    }
    currentMapId = null;
    currentSid = null;
    setReadOnly(false);
    location.hash = '';
  }

  var DEM =[0x13, 0x75, 0xB7];
  var REP = [0xC9, 0x31, 0x35];
  var NODATA_FILL = '#e3e5e9';
  var NODATA_FAINT_FILL = '#6b7280';
  var DEFAULT_DEM_HEX = '#1375B7', DEFAULT_REP_HEX = '#C93135';
  // ============================================================================
  // Colors and color schemes
  // Turns values into colors for races, schemes and gradients.
  // ============================================================================
  function applyRaceColors(race) {
    var dh = (race && race.demColor) || DEFAULT_DEM_HEX, rh = (race && race.repColor) || DEFAULT_REP_HEX;
    DEM = hexToRgb(dh);
    REP = hexToRgb(rh);
    OTHER_RGB = hexToRgb(race && race.threeWay && race.otherColor ? race.otherColor : '#696969');   // the third column's own color on the map
    var root = document.documentElement.style;
    root.setProperty('--dem', dh);
    root.setProperty('--rep', rh);
    root.setProperty('--dem-mid', lerpColor(0.57, DEM));
    root.setProperty('--rep-mid', lerpColor(0.57, REP));
  }

  function lerpColor(t, target) {
    var r = Math.round(255 + (target[0] - 255) * t);
    var g = Math.round(255 + (target[1] - 255) * t);
    var b = Math.round(255 + (target[2] - 255) * t);
    return '#' + [r, g, b].map(function(v) { return v.toString(16).padStart(2, '0'); }).join('');
  }
  var POP_SCHEMES = {
    pg: { label: 'Purple/Green', stops: ['#762a83', '#9970ab', '#c2a5cf', '#e7d4e8', '#f7f7f7', '#d9f0d3', '#a6dba0', '#5aae61', '#1b7837'] },
    inferno: { label: 'Inferno', stops: ['#000004', '#1b0c41', '#4a0c6b', '#781c6d', '#a52c60', '#cf4446', '#ed6925', '#fb9b06', '#f7d13d', '#fcffa4'] },
    spectral: { label: 'Spectral', stops: ['#9e0142', '#d53e4f', '#f46d43', '#fdae61', '#fee08b', '#ffffbf', '#e6f598', '#abdda4', '#66c2a5', '#3288bd', '#5e4fa2'] },
    brbg: { label: 'Brown/Green', stops: ['#543005', '#8c510a', '#bf812d', '#dfc27d', '#f6e8c3', '#f5f5f5', '#c7eae5', '#80cdc1', '#35978f', '#01665e', '#003c30'] },
    rb: { label: 'Red/Blue', stops: ['#b2182b', '#d6604d', '#f4a582', '#fddbc7', '#f7f7f7', '#d1e5f0', '#92c5de', '#4393c3', '#2166ac'] },
    ryg: { label: 'Red/Yellow/Green', stops: ['#d73027', '#f46d43', '#fdae61', '#fee08b', '#ffffbf', '#d9ef8b', '#a6d96a', '#66bd63', '#1a9850'] },
    reds: { label: 'Reds', stops: ['#fff5f0', '#fee0d2', '#fcbba1', '#fc9272', '#fb6a4a', '#ef3b2c', '#cb181d', '#a50f15', '#67000d'] },
    blues: { label: 'Blues', stops: ['#f7fbff', '#deebf7', '#c6dbef', '#9ecae1', '#6baed6', '#4292c6', '#2171b5', '#08519c', '#08306b'] },
    greens: { label: 'Greens', stops: ['#f7fcf5', '#e5f5e0', '#c7e9c0', '#a1d99b', '#74c476', '#41ab5d', '#238b45', '#006d2c', '#00441b'] },
    orange: { label: 'Oranges', stops: ['#fff5eb', '#fee6ce', '#fdd0a2', '#fdae6b', '#fd8d3c', '#f16913', '#d94801', '#a63603', '#7f2704'] },
    grey: { label: 'Greys', stops: ['#ffffff', '#f0f0f0', '#d9d9d9', '#bdbdbd', '#969696', '#737373', '#525252', '#252525', '#000000'] },
  };
  var popSchemeKey = 'spectral';
  function hexToRgb(h) { return [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)]; }
  function schemeColor(t) {
    var stops = POP_SCHEMES[popSchemeKey].stops;
    t = Math.min(1, Math.max(0, t)) * (stops.length - 1);
    var i = Math.min(stops.length - 2, Math.floor(t)), f = t - i;
    var a = hexToRgb(stops[i]), b = hexToRgb(stops[i + 1]);
    return '#' + [0, 1, 2].map(function(c) {
      return Math.round(a[c] + (b[c] - a[c]) * f).toString(16).padStart(2, '0');
    }).join('');
  }
  function schemeGradientCss() {
    return 'linear-gradient(to right, ' + POP_SCHEMES[popSchemeKey].stops.join(', ') + ')';
  }
  var demoYear = '2020';   // starts on the same year as Population (Year) (popBaseline 'pop20'); setDemoYear keeps them together afterwards
  function twinKeys(keys) { return keys.map(function(k) { return k + '_20'; }); }
  // ============================================================================
  // Demographic layers
  // Defines the ethnicity, education, age, origin, language, income and housing layers and reads their values.
  // ============================================================================
  function ethDen() { return demoYear === '2020' ? 'pop20' : 'pop'; }
  function demoSource(cat) {
    if (cat === 'eth' || cat === 'age') return demoYear === '2020' ? 'Census 2020' : 'ACS 2024';
    return demoYear === '2020' ? 'ACS 2021' : 'ACS 2024';
  }
  var layerMode = 'election';
  var POP_LAYERS = [
    { key: 'pop', label: 'ACS (2024)', rowLabel: 'Population (2024)', est: false },
    { key: 'pop20', label: 'Census (2020)', rowLabel: 'Pop. Census (2020)', est: false },
    { key: 'pop10', label: 'Census (2010)', rowLabel: 'Pop. Census (2010)', est: true },
    { key: 'pop00', label: 'Census (2000)', rowLabel: 'Pop. Census (2000)', est: true },
  ];
  var POP_MORE_LAYERS = [
    { key: 'vap', label: 'Voting Age Pop. · ACS (2024)', rowLabel: 'VAP ACS (2024)', est: false },
    { key: 'vap20', label: 'Voting Age Pop. · Census (2020)', rowLabel: 'VAP Census (2020)', est: false },
    { key: 'cvap', label: 'Citizen VAP · ACS (2024)', rowLabel: 'CVAP ACS (2024)', est: false },
  ];
  var POP_CHANGE_KEYS = { '2000': 'pop00', '2010': 'pop10', '2020': 'pop20', '2024': 'pop' };
  var chgFrom = '2010', chgTo = '2024';
  var POP_CHANGE_LAYERS = [
    { key: 'popchg', label: 'Change 2010 → 2024', rowLabel: 'Pop. Change 2010–2024', est: true, chg: true },
  ];
  function syncChgLabels() {
    var C = POP_CHANGE_LAYERS[0];
    C.label = 'Change ' + chgFrom + ' → ' + chgTo;
    C.rowLabel = 'Pop. Change ' + chgFrom + '–' + chgTo;
  }
  var POP_MORE_KEYS = ['vap', 'vap20', 'vap22', 'vap18', 'vap16', 'cvap', 'cvap_20'];
  var ETH_GROUPS = [
    { key: 'eth_white', label: 'White', rowLabel: 'White %', pct: true, est: false, color: '#2b6cb0' },
    { key: 'eth_black', label: 'Black', rowLabel: 'Black %', pct: true, est: false, color: '#2f9e44' },
    { key: 'eth_hisp', label: 'Hispanic', rowLabel: 'Hispanic %', pct: true, est: false, color: '#d6403a' },
    { key: 'eth_asian', label: 'Asian', rowLabel: 'Asian %', pct: true, est: false, color: '#f2c200' },
    { key: 'eth_native', label: 'Native', rowLabel: 'Native %', pct: true, est: false, color: '#8b5a2b' },
    { key: 'eth_pacific', label: 'Pacific', rowLabel: 'Pacific %', pct: true, est: false, color: '#7c4dbd' },
  ];
  var ETH_TOP = { key: 'eth_top', label: 'Most Prevalent', rowLabel: 'Most prevalent', cat: true, est: false };
  var ETH_LAYERS = [ETH_TOP].concat(ETH_GROUPS);
  ETH_GROUPS.forEach(function(g) { g.eth = true; });
  var ETH_BASE = ETH_GROUPS.map(function(g) { return g.key; });
  var ETH_SUM_KEYS = ETH_BASE.concat(twinKeys(ETH_BASE));

  var TABULA_EDU = 48.6667;
  var KM2_PER_UNIT = 0;   // square kilometres in one square map unit; set when the geometry manifest loads
  var TABULA_LAYERS = [{ key: 'tabula', label: 'Class', rowLabel: 'Tabula America Index', est: false, tabula: true }];
  var DENSITY_LAYERS = [{ key: 'dens', label: 'Population Density', rowLabel: 'Pop. Density (per km\u00b2)', est: false, density: true }];
  var TABULA_RACES = [['White', 'eth_white'], ['Black', 'eth_black'], ['Latino', 'eth_hisp'], ['Asian', 'eth_asian'], ['Native', 'eth_native']];
  function shapeKm2(s) {
    if (s._km2 === undefined) {
      var rings = s.rings || [], areas = [], ref = 0, refA = 0, i;
      for (i = 0; i < rings.length; i++) {
        var r = rings[i], a = 0;
        for (var p = 0; p + 1 < r.length; p++) a += r[p][0] * r[p + 1][1] - r[p + 1][0] * r[p][1];
        a /= 2;
        areas.push(a);
        if (Math.abs(a) > Math.abs(refA)) { refA = a; ref = a > 0 ? 1 : -1; }
      }
      var total = 0;
      for (i = 0; i < areas.length; i++) total += (areas[i] * ref > 0 ? 1 : -1) * Math.abs(areas[i]);
      s._km2 = total * KM2_PER_UNIT;
    }
    return s._km2;
  }
  function tabulaClass(o) {
    var pop = o[ethDen()];
    if (!(pop > 0)) return null;
    var best = '', bestPct = -1;
    for (var i = 0; i < TABULA_RACES.length; i++) {
      var pct = (o[TABULA_RACES[i][1]] || 0) / pop * 100;
      if (pct > bestPct) { bestPct = pct; best = TABULA_RACES[i][0]; }
    }
    var race = bestPct > 50 ? best : 'No Majority';
    var e = o.edu_total, idx = e > 0 ? ((100 - (o.edu_lths || 0) / e * 100) + (o.edu_coll || 0) / e * 100 + (o.edu_grad || 0) / e * 100) / 3 : 0;
    var educated = idx >= TABULA_EDU;
    var km2 = o.km2 !== undefined ? o.km2 : (o.rings ? shapeKm2(o) : 0);   // totals carry km2; a single shape works it out from its outline
    var density = km2 > 0 ? pop / km2 : 0;
    var dens = density > 1000 ? 'Urban' : density > 200 ? 'Suburban' : 'Rural';
    return { race: race, educated: educated, dens: dens, label: race + (educated ? ' Educated ' : ' Non-Educated ') + dens };
  }
  var TABULA_COLORS = {
    'White Educated': ['#124e9a', '#4090d0', '#99d6ff'],
    'White Non-Educated': ['#666666', '#cccccc', '#ffffff'],
    'Black': ['#006400', '#4caf50', '#94C58C'],
    'Latino': ['#990000', '#f44336', '#FF7074'],
    'Asian Educated': ['#ffeb3b', '#ffeb3b', '#ffeb3b'],
    'Asian Non-Educated': ['#fff59d', '#fff59d', '#fff59d'],
    'Native': ['#d2a679', '#d2a679', '#d2a679'],
    'No Majority Educated': ['#4b0082', '#7b3aac', '#b39ddb'],
    'No Majority Non-Educated': ['#8e24aa', '#c06bc8', '#dda0dd'],
  };
  function tabulaColor(c) {
    var di = c.dens === 'Urban' ? 0 : c.dens === 'Suburban' ? 1 : 2;
    var key = (c.race === 'Black' || c.race === 'Latino' || c.race === 'Native') ? c.race : c.race + (c.educated ? ' Educated' : ' Non-Educated');
    return TABULA_COLORS[key][di];
  }
  function tabulaShort(c) { return c ? c.label.replace('No Majority', 'No Maj.').replace('Non-Educated', 'Non-Edu.') : '\u2014'; }
  var EDU_BASE = ['edu_total', 'edu_coll', 'edu_noncoll', 'edu_lths', 'edu_hs', 'edu_somecol', 'edu_bach', 'edu_grad'];
  var EDU_KEYS = EDU_BASE.concat(twinKeys(EDU_BASE));
  var EDU_LAYERS = [
    { key: 'edu_noncoll', label: 'Non-College', rowLabel: 'Non-College %', pct: true, est: false, edu: true, den: 'edu_total' },
    { key: 'edu_coll', label: 'College+', rowLabel: 'College+ %', pct: true, est: false, edu: true, den: 'edu_total' },
    { key: 'edu_lths', label: 'Less than High School', rowLabel: 'Less than HS %', pct: true, est: false, edu: true, den: 'edu_total' },
    { key: 'edu_hs', label: 'High School', rowLabel: 'High School %', pct: true, est: false, edu: true, den: 'edu_total' },
    { key: 'edu_somecol', label: 'Some College', rowLabel: 'Some College %', pct: true, est: false, edu: true, den: 'edu_total' },
    { key: 'edu_bach', label: 'Bachelor’s Degree', rowLabel: 'Bachelor’s %', pct: true, est: false, edu: true, den: 'edu_total' },
    { key: 'edu_grad', label: 'Graduate Degree+', rowLabel: 'Graduate+ %', pct: true, est: false, edu: true, den: 'edu_total' },
  ];
  var AGE_BASE = ['age_sum', 'age_total', 'age_u18', 'age_18_29', 'age_30_44', 'age_45_64', 'age_65'];
  var AGE_KEYS = AGE_BASE.concat(twinKeys(AGE_BASE));
  function ageLayer(key, label, rowLabel) {
    return { key: key, label: label, rowLabel: rowLabel, pct: true, est: false, age: true, den: 'age_total' };
  }
  var AGE_LAYERS = [
    { key: 'age_avg', label: 'Average Age', rowLabel: 'Average Age', est: false, age: true, avg: true, decimal: true },
    ageLayer('age_u18', 'Under 18', 'Under 18 %'),
    ageLayer('age_18_29', '18–29', '18–29 %'),
    ageLayer('age_30_44', '30–44', '30–44 %'),
    ageLayer('age_45_64', '45–64', '45–64 %'),
    ageLayer('age_65', '65+', '65+ %'),
  ];
  var ORIGIN_BASE = ['orig_total', 'orig_instate', 'orig_outstate', 'orig_foreign', 'cit_total', 'cit_yes'];
  var ORIGIN_KEYS = ORIGIN_BASE.concat(twinKeys(ORIGIN_BASE));
  function originLayer(key, label, rowLabel, den) {
    return { key: key, label: label, rowLabel: rowLabel, pct: true, est: false, origin: true, den: den };
  }
  var ORIGIN_LAYERS = [
    originLayer('orig_instate', 'Born In-State', 'Born In-State %', 'orig_total'),
    originLayer('orig_outstate', 'Born Out-of-State', 'Born Out-of-State %', 'orig_total'),
    originLayer('orig_foreign', 'Foreign Born', 'Foreign Born %', 'orig_total'),
    originLayer('cit_yes', 'Citizen %', 'Citizen %', 'cit_total'),
  ];
  var LANG_BASE = ['lang_total', 'eng_vw', 'eng_lvw', 'lang_english', 'lang_spanish', 'lang_indo', 'lang_asian', 'lang_other'];
  var LANG_KEYS = LANG_BASE.concat(twinKeys(LANG_BASE));
  function langLayer(key, label, title) {
    return { key: key, label: label, rowLabel: label + ' %', pct: true, est: false, pop5: true, title: title, den: 'lang_total' };
  }
  var ENG_LAYERS = [
    langLayer('eng_vw', 'English Very Well +', 'English proficiency'),
    langLayer('eng_lvw', 'English Less Than Very Well', 'English proficiency'),
  ];
  var LANG_LAYERS = [
    langLayer('lang_english', 'English', 'Language at home'),
    langLayer('lang_spanish', 'Spanish', 'Language at home'),
    langLayer('lang_indo', 'Other Indo-European', 'Language at home'),
    langLayer('lang_asian', 'Asian / Pacific Island', 'Language at home'),
    langLayer('lang_other', 'Other Language', 'Language at home'),
  ];
  var INC_BASE = ['inc_medw', 'inc_medhh', 'inc_total', 'inc_lt50k', 'inc_50_100k', 'inc_gt100k', 'inc_lt30k', 'inc_30_50k', 'inc_50_75k', 'inc_75_100k', 'inc_100_200k', 'inc_gt200k'];
  var INC_KEYS = INC_BASE.concat(twinKeys(INC_BASE));
  function incLayer(key, label, rowLabel) {
    return { key: key, label: label, rowLabel: rowLabel, pct: true, est: false, inc: true, den: 'inc_total' };
  }
  var INC_TOP_LAYERS = [
    incLayer('inc_lt50k', 'Under $50K', 'Under $50K %'),
    incLayer('inc_50_100k', '$50K–$100K', '$50K–$100K %'),
    incLayer('inc_gt100k', '$100K+', '$100K+ %'),
  ];
  var INC_DETAIL_LAYERS = [
    incLayer('inc_lt30k', 'Under $30K', 'Under $30K %'),
    incLayer('inc_30_50k', '$30K–$50K', '$30K–$50K %'),
    incLayer('inc_50_75k', '$50K–$75K', '$50K–$75K %'),
    incLayer('inc_75_100k', '$75K–$100K', '$75K–$100K %'),
    incLayer('inc_100_200k', '$100K–$200K', '$100K–$200K %'),
    incLayer('inc_gt200k', '$200K+', '$200K+ %'),
  ];
  var INC_MEDIAN_LAYER = { key: 'inc_med', label: 'Median Household Income', rowLabel: 'Median HH Income', est: false, inc: true, dollar: true, median: true };
  var INC_LAYERS = [INC_MEDIAN_LAYER].concat(INC_TOP_LAYERS, INC_DETAIL_LAYERS);
  var HOUS_BASE = ['hv_medw', 'hv_medhh', 'own_occ', 'rent_occ', 'ten_total', 'vac', 'hu_total', 'yb_sum', 'yb_total'];
  var HOUS_KEYS = HOUS_BASE.concat(twinKeys(HOUS_BASE));
  function housLayer(key, label, rowLabel, den) {
    return { key: key, label: label, rowLabel: rowLabel, pct: true, est: false, hous: true, den: den };
  }
  var HOUS_LAYERS = [
    { key: 'hv_med', label: 'Median Home Value', rowLabel: 'Median Home Value', est: false, hous: true, dollar: true },
    housLayer('own_occ', 'Owner-Occupied', 'Owner-Occupied %', 'ten_total'),
    housLayer('rent_occ', 'Renter-Occupied', 'Renter-Occupied %', 'ten_total'),
    { key: 'yb_avg', label: 'Average Year Built', rowLabel: 'Average Year Built', est: false, hous: true, year: true },
    housLayer('vac', 'Vacancy Rate', 'Vacancy Rate', 'hu_total'),
  ];
  var DEMO_SWAP_KEYS = ETH_BASE.concat(EDU_BASE, AGE_BASE, ORIGIN_BASE, LANG_BASE, INC_BASE, HOUS_BASE.filter(function(k) { return k !== 'hv_med'; }), ['cvap']);
  function swapDemoValues(o) {
    for (var i = 0; i < DEMO_SWAP_KEYS.length; i++) {
      var k = DEMO_SWAP_KEYS[i], t = o[k + '_20'];
      if (t === undefined) continue;
      o[k + '_20'] = o[k];
      o[k] = t;
    }
    setIncomeMedian(o);
  }
  function setIncomeMedian(o) {
    o.inc_med = o.inc_medhh > 0 ? o.inc_medw / o.inc_medhh : 0;
    o.age_avg = o.age_total > 0 ? o.age_sum / o.age_total : 0;
    o.hv_med = o.hv_medhh > 0 ? o.hv_medw / o.hv_medhh : 0;
    o.yb_avg = o.yb_total > 0 ? o.yb_sum / o.yb_total : 0;
  }
  var popKey = 'pop';
  function popLayerFor(key) {
    if (key === 'tabula') return TABULA_LAYERS[0];
    if (key === 'dens') return DENSITY_LAYERS[0];
    if (key === 'popchg') return POP_CHANGE_LAYERS[0];
    for (var n = 0; n < INC_LAYERS.length; n++) if (INC_LAYERS[n].key === key) return INC_LAYERS[n];
    for (var pm = 0; pm < POP_MORE_LAYERS.length; pm++) if (POP_MORE_LAYERS[pm].key === key) return POP_MORE_LAYERS[pm];
    for (var i = 0; i < POP_LAYERS.length; i++) if (POP_LAYERS[i].key === key) return POP_LAYERS[i];
    for (var j = 0; j < ETH_LAYERS.length; j++) if (ETH_LAYERS[j].key === key) return ETH_LAYERS[j];
    for (var m = 0; m < EDU_LAYERS.length; m++) if (EDU_LAYERS[m].key === key) return EDU_LAYERS[m];
    for (var ag = 0; ag < AGE_LAYERS.length; ag++) if (AGE_LAYERS[ag].key === key) return AGE_LAYERS[ag];
    for (var og = 0; og < ORIGIN_LAYERS.length; og++) if (ORIGIN_LAYERS[og].key === key) return ORIGIN_LAYERS[og];
    for (var en = 0; en < ENG_LAYERS.length; en++) if (ENG_LAYERS[en].key === key) return ENG_LAYERS[en];
    for (var lg = 0; lg < LANG_LAYERS.length; lg++) if (LANG_LAYERS[lg].key === key) return LANG_LAYERS[lg];
    for (var hs = 0; hs < HOUS_LAYERS.length; hs++) if (HOUS_LAYERS[hs].key === key) return HOUS_LAYERS[hs];
    return POP_LAYERS[0];
  }
  function layerValue(o, key) {
    var L = popLayerFor(key);
    if (L.chg) {
      var cf = o[POP_CHANGE_KEYS[chgFrom]], ct = o[POP_CHANGE_KEYS[chgTo]];
      return cf > 0 && ct >= 0 ? (ct - cf) / cf * 100 : null;
    }
    if (L.density) {
      var dpop = o[ethDen()], darea = o.km2 !== undefined ? o.km2 : (o.rings ? shapeKm2(o) : 0);
      return darea > 0 && dpop >= 0 ? dpop / darea : 0;
    }
    if (L.pct) {
      var den = o[L.den || (L.eth ? ethDen() : 'pop')];
      return den > 0 ? (o[key] || 0) / den * 100 : null;
    }
    return o[key] || 0;
  }
  function formatLayerValue(v, L) {
    if (v === null) return '\u2014';
    if (L.chg) return (v > 0 ? '+' : '') + v.toFixed(1) + '%';
    return L.pct ? v.toFixed(1) + '%' : L.decimal ? v.toFixed(1) : L.year ? String(Math.round(v)) : L.density ? densityText(v) : (L.dollar ? '$' : '') + Math.round(v).toLocaleString();
  }
  function mixHex(a, b, t) {
    var x = hexToRgb(a), y = hexToRgb(b);
    return '#' + [0, 1, 2].map(function(c) {
      return Math.round(x[c] + (y[c] - x[c]) * t).toString(16).padStart(2, '0');
    }).join('');
  }
  var CAT_PCT_LO = 30, CAT_PCT_HI = 100;
  function shadeStops(color) { return [mixHex(color, '#ffffff', 0.82), color, mixHex(color, '#000000', 0.5)]; }
  function shadeFor(color, pct) {
    var t = Math.min(1, Math.max(0, (pct - CAT_PCT_LO) / (CAT_PCT_HI - CAT_PCT_LO))), st = shadeStops(color);
    return t < 0.5 ? mixHex(st[0], st[1], t / 0.5) : mixHex(st[1], st[2], (t - 0.5) / 0.5);
  }
  function topEthnicity(o) {
    var ethBase = o[ethDen()];
    if (!(ethBase > 0)) return null;
    var best = null, bestN = 0;
    for (var i = 0; i < ETH_GROUPS.length; i++) {
      var n = o[ETH_GROUPS[i].key] || 0;
      if (n > bestN) { bestN = n; best = ETH_GROUPS[i]; }
    }
    return best ? { group: best, pct: bestN / ethBase * 100 } : null;
  }
  function layerText(o, L) {
    if (L.tabula) {
      var tcl = tabulaClass(o);
      return tcl ? tcl.label : '\u2014';
    }
    if (L.cat) {
      var t = topEthnicity(o);
      return t ? t.group.label + ' ' + t.pct.toFixed(1) + '%' : '\u2014';
    }
    if ((L.median || (L.hous && L.dollar)) && !(o[L.key] > 0)) return 'N/A';
    return formatLayerValue(layerValue(o, L.key), L);
  }
  var POP_PCT_LO = 0.1;
  var POP_PCT_HI = 99.9;
  var popScale = { lo: 0, hi: 1 };
  // ============================================================================
  // Population color scales
  // Works out the color scales for population density and district populations.
  // ============================================================================
  function computePopScale() {
    if (popLayerFor(popKey).pct || popLayerFor(popKey).cat) { popScale = { lo: 0, hi: 100 }; return; }
    if (popLayerFor(popKey).density) {
      var dlo = Infinity, dhi = -Infinity, dsum = 0, dn = 0;
      for (var di = 0; di < shapes.length; di++) {
        var dval = layerValue(shapes[di], popKey);
        if (!(dval > 0)) continue;
        if (dval < dlo) dlo = dval;
        if (dval > dhi) dhi = dval;
        dsum += dval;
        dn++;
      }
      popScale = dn ? { lo: dlo, mid: dsum / dn, hi: dhi } : { lo: 0, hi: 0 };
      return;
    }
    var vals = [];
    var isChg = !!popLayerFor(popKey).chg;
    for (var i = 0; i < shapes.length; i++) { var pv = layerValue(shapes[i], popKey); if (isChg ? pv !== null : pv > 0) vals.push(pv); }
    if (!vals.length) { popScale = { lo: 0, hi: 0 }; return; }
    vals.sort(function(a, b) { return a - b; });
    var last = vals.length - 1;
    if (isChg) {   // block groups: 0 is white, the 1st and 99th percentiles are the full red and full green
      popScale = { lo: Math.min(0, vals[Math.floor(last * 0.01)]), hi: Math.max(0, vals[Math.ceil(last * 0.99)]) };
      return;
    }
    popScale = {
      lo: vals[Math.floor(last * POP_PCT_LO / 100)],
      hi: vals[Math.ceil(last * POP_PCT_HI / 100)],
    };
  }
  var CHG_RED = '#d73027', CHG_GREEN = '#1a9850';
  function chgColor(v, scale) {
    if (v >= 0) return scale.hi > 0 ? mixHex('#ffffff', CHG_GREEN, Math.min(1, v / scale.hi)) : '#ffffff';
    return scale.lo < 0 ? mixHex('#ffffff', CHG_RED, Math.min(1, v / scale.lo)) : '#ffffff';
  }
  function chgGradientCss(scale) {
    // 0% sits in the middle; the red half spans the low cap to 0 and the green half 0 to the high cap
    return 'linear-gradient(to right, ' + (scale.lo < 0 ? CHG_RED : '#ffffff') + ' 0%, #ffffff 50%, ' + (scale.hi > 0 ? CHG_GREEN : '#ffffff') + ' 100%)';
  }
  function scalePos(v, lo, hi) { return hi > lo ? (v - lo) / (hi - lo) : 0.5; }
  function densityText(v) { return Math.round(v).toLocaleString() + ' /km\u00b2'; }
  function popPos(v, scale) {
    if (scale.mid !== undefined) return v <= scale.mid ? 0.5 * scalePos(v, scale.lo, scale.mid) : 0.5 + 0.5 * scalePos(v, scale.mid, scale.hi);
    return scalePos(v, scale.lo, scale.hi);
  }
  var districtPopScale = { lo: 0, hi: 0 };
  function computeDistrictPopScale() {
    if (popLayerFor(popKey).pct || popLayerFor(popKey).cat) { districtPopScale = { lo: 0, hi: 100 }; return; }
    if (popLayerFor(popKey).median) { districtPopScale = { lo: 30000, mid: 100000, hi: 200000 }; return; }
    if (popLayerFor(popKey).density) {
      var xlo = Infinity, xhi = -Infinity, xsum = 0, xn = 0;
      for (var xk = 1; xk <= districtCount; xk++) {
        var xd = districtStats[xk];
        if (!xd || !(xd.count > 0)) continue;
        var xv = layerValue(xd, popKey) || 0;
        if (xv < xlo) xlo = xv;
        if (xv > xhi) xhi = xv;
        xsum += xv;
        xn++;
      }
      districtPopScale = xn ? { lo: xlo, mid: xsum / xn, hi: xhi } : { lo: 0, hi: 0 };
      return;
    }
    var lo = Infinity, hi = -Infinity;
    for (var k = 1; k <= districtCount; k++) {
      var d = districtStats[k];
      if (!d || !(d.count > 0)) continue;
      var v = layerValue(d, popKey) || 0;
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    }
    if (popLayerFor(popKey).chg) { districtPopScale = lo <= hi ? { lo: Math.min(0, lo), hi: Math.max(0, hi) } : { lo: 0, hi: 0 }; return; }   // districts: true min and max, no percentile caps
    districtPopScale = lo <= hi ? { lo: lo, hi: hi } : { lo: 0, hi: 0 };
  }
  var electionView = 'margin';
  var turnoutScale = { lo: 0, hi: 100 };
  // ============================================================================
  // Race turnout and race buttons
  // Computes each race's turnout and keeps the race buttons in step with it.
  // ============================================================================
  function vapKeyFor(race) { return race && race.year === '2022' ? 'vap22' : race && (race.year === '2020' || race.year === '2021') ? 'vap20' : race && race.year === '2018' ? 'vap18' : race && race.year === '2016' ? 'vap16' : 'vap'; }
  function turnoutOf(o) {
    if (!activeRace) return null;
    var vap = o[vapKeyFor(activeRace)];
    var votes = o.dem + o.rep + o.other;
    return vap > 0 && votes > 0 ? votes / vap : null;
  }
  var raceMarginSpans = {};
  var raceButtonEls = {};
  function boxSameParty(race) {   // the selection screen's version (the shift code below has its own sameParty, which counts every race)
    if (race.group !== 'more' || race.moreGroup === 'statewide') return null;
    var a = /\((\w)\)$/.exec(race.demName || ''), b = /\((\w)\)$/.exec(race.repName || '');
    return a && b && a[1] === b[1] && (a[1] === 'D' || a[1] === 'R') ? a[1] : null;
  }
  function raceBoxColor(race) {
    var sp = boxSameParty(race);
    if (sp) return sp === 'D' ? DEFAULT_DEM_HEX : DEFAULT_REP_HEX;
    if (race.group === 'more' && race.moreGroup !== 'statewide' && race.winner && (race.demColor || race.repColor || race.otherColor)) {
      // a district race drawn with its own colors (several candidates of one party, a third column): its box is just the winner's party
      // color (blue for a Democrat, red for a Republican, gray for anyone else), not the map's color for that candidate
      var wname = race.winner === 'dem' ? race.demName : race.winner === 'rep' ? race.repName : race.otherName;
      var wl = /\((\w)\)$/.exec(wname || '');
      return wl && wl[1] === 'D' ? DEFAULT_DEM_HEX : wl && wl[1] === 'R' ? DEFAULT_REP_HEX : OTHER_HEX;
    }
    var m = race.margin;
    if (m == null) {
      var found = /(\d+)$/.exec(race.marginText || '');
      if (found && race.winner) m = (race.winner === 'dem' ? 1 : -1) * parseInt(found[1], 10) / 100;
    }
    if (m == null) return '';
    var side = hexToRgb(race.winner === 'other' ? (race.otherColor || OTHER_HEX) : m > 0 ? (race.demColor || DEFAULT_DEM_HEX) : (race.repColor || DEFAULT_REP_HEX));
    return lerpColor(Math.min(Math.abs(m) / DISTRICT_LEAN_SCALE, 1), side);
  }
  function updateRaceButtons() {
    var turnoutView = electionView === 'turnout';
    allRaces.forEach(function(race) {
      var span = raceMarginSpans[race.key], btn = raceButtonEls[race.key];
      if (!span || !btn) return;
      var t = turnoutView && race.turnout != null ? race.turnout : null;
      span.textContent = t !== null ? (t * 100).toFixed(1) + '%' : race.marginText;
      var col = t !== null ? layerFillTurnout(t) : raceBoxColor(race);
      var isActive = btn.classList.contains('active');
      btn.style.borderColor = col;
      btn.style.background = isActive ? col : '';
      if (isActive && col) {
        var rgb = hexToRgb(col);
        btn.style.color = (rgb[0] * 0.299 + rgb[1] * 0.587 + rgb[2] * 0.114) > 150 ? '#1a1305' : '#ffffff';
        span.style.color = 'inherit';
      } else {
        btn.style.color = '';
        span.style.color = col;
      }
    });
  }
  function layerFillTurnout(t) {
    return t === null ? NODATA_FILL : schemeColor(scalePos(t * 100, turnoutScale.lo, turnoutScale.hi));
  }
  var raceTurnoutsPromise = null;
  function ensureRaceTurnouts() {
    if (raceTurnoutsPromise) return raceTurnoutsPromise;
    var main = allRaces.filter(function(r) { return r.group !== 'more'; });
    raceTurnoutsPromise = loadGeometry().then(function() {
      return Promise.all(main.map(function(race) {
        return fetchRaceRecords(race).then(function(records) {
          var key = vapKeyFor(race), votes = 0, vap = 0;
          for (var i = 0; i < records.length; i++) votes += records[i].dem + records[i].rep + records[i].other;
          for (var j = 0; j < shapes.length; j++) vap += shapes[j][key];
          race.turnout = vap > 0 ? votes / vap : null;
        });
      }));
    }).then(updateRaceButtons).catch(function() { raceTurnoutsPromise = null; });
    return raceTurnoutsPromise;
  }

  // ============================================================================
  // Election shift
  // Shows the change between two elections (To minus From) in both the Margin and Turnout views.
  // ============================================================================
  var SHIFT_KEYS = ['shAd', 'shAr', 'shAo', 'shBd', 'shBr', 'shBo', 'csvD', 'csvR', 'csvO'];
  var shiftMode = false, shiftReady = false, shiftFromKey = null, shiftToKey = null, shiftToken = 0;
  var SHIFT_MARGIN_SCALE = { precinct: 0.4, district: 0.15 };
  var SHIFT_TURNOUT_SCALE = { precinct: 0.3, district: 0.1 };
  var TSHIFT_NEG = [0xD7, 0x30, 0x27], TSHIFT_POS = [0x1A, 0x98, 0x50];
  var shiftBox = document.getElementById('shift-box');
  var shiftPanel = document.getElementById('shift-panel');
  var shiftFromSel = document.getElementById('shift-from');
  var shiftToSel = document.getElementById('shift-to');
  function shiftActive() { return shiftMode && shiftReady && !!shiftFromKey && !!shiftToKey; }
  function marginAt(d, r, x) { var all = d + r + (x || 0); return all > 0 ? (d - r) / all : null; }   // the lead over the second place, as a share of all the votes
  // Two candidates of one party (Washington's top two: D vs D or R vs R): the whole race is that party's, so on the shift map it is D+100
  // or R+100 (all its votes on that party's side, none on the other).
  function sameParty(race) {
    if (!race) return null;
    var a = /\(([A-Za-z])\)\s*$/.exec(race.demName || ''), b = /\(([A-Za-z])\)\s*$/.exec(race.repName || '');
    return a && b && a[1].toUpperCase() === b[1].toUpperCase() ? a[1].toUpperCase() : null;
  }
  function sidesFor(dv, rv, race) {
    var party = sameParty(race);
    return party === 'D' ? [dv + rv, 0] : party === 'R' ? [0, dv + rv] : [dv, rv];
  }
  function marginFor(dv, rv, xv, race) { var s = sidesFor(dv, rv, race); return marginAt(s[0], s[1], xv); }
  // The margin shift between a two-way race and a three-way one (a third party that matters has its own column) is not measured: the
  // map has no shift colours and the number is a dash. The From → To margins, the raw margins and the turnout shift still work.
  function shiftMarginOff() {
    var a = raceByKey(shiftFromKey), b = raceByKey(shiftToKey);
    return !!a && !!b && !!a.threeWay !== !!b.threeWay;
  }
  function shiftParts(o) {
    var raceA = raceByKey(shiftFromKey), raceB = raceByKey(shiftToKey);
    var vapA = o[vapKeyFor(raceA)], vapB = o[vapKeyFor(raceB)];
    var votesA = o.shAd + o.shAr + o.shAo, votesB = o.shBd + o.shBr + o.shBo;
    var p = {
      mA: marginFor(o.shAd, o.shAr, o.shAo, raceA), mB: marginFor(o.shBd, o.shBr, o.shBo, raceB),
      tA: vapA > 0 && votesA > 0 ? votesA / vapA : null, tB: vapB > 0 && votesB > 0 ? votesB / vapB : null
    };
    p.margin = !shiftMarginOff() && p.mA !== null && p.mB !== null ? p.mB - p.mA : null;
    p.turnout = p.tA !== null && p.tB !== null ? p.tB - p.tA : null;
    return p;
  }
  function shiftFill(o, isDistrict) {
    var p = shiftParts(o), k = isDistrict ? 'district' : 'precinct';
    if (electionView === 'turnout') {
      if (p.turnout === null) return NODATA_FILL;
      if (shotBinned) return lerpColor(shotBinT(p.turnout * 2), p.turnout > 0 ? TSHIFT_POS : TSHIFT_NEG);   // simplified screenshot colors: the same five steps in half-size bins (2.5 points)
      return lerpColor(Math.min(Math.abs(p.turnout) / SHIFT_TURNOUT_SCALE[k], 1), p.turnout > 0 ? TSHIFT_POS : TSHIFT_NEG);
    }
    if (p.margin === null) return NODATA_FILL;
    if (shotBinned) return lerpColor(shotBinT(p.margin * 2), p.margin > 0 ? DEM : REP);
    return colorFor(p.margin, SHIFT_MARGIN_SCALE[k]);
  }
  // A race's left ("dem") and right ("rep") columns are usually Democratic and Republican, but a race can put an independent on the left
  // (Idaho's 2026 U.S. Senate: Achilles (I) vs. Risch (R)) or two candidates of one party on the two sides (Washington's top two). The
  // shift labels name the side each race really has: its party letter taken from the candidate's name (a same-party race is D+100 or R+100).
  function slotTag(race, side) {
    if (!race) return side === 'dem' ? 'D' : 'R';
    var party = sameParty(race);
    if (party === 'D' || party === 'R') return side === 'dem' ? 'D' : 'R';
    var m = /\(([A-Za-z])\)\s*$/.exec(race[side + 'Name'] || '');
    return m ? m[1].toUpperCase() : (side === 'dem' ? 'D' : 'R');
  }
  var SIDE_WORDS = { D: 'Dem', R: 'Rep', I: 'Ind', L: 'Lib', C: 'Con', G: 'Grn' };
  function shiftSideWord(side) {   // 'Dem', or 'Dem/Ind' when the two races' left columns are different parties
    var words = [];
    [raceByKey(shiftFromKey), raceByKey(shiftToKey)].forEach(function(r) {
      var tag = slotTag(r, side), w = SIDE_WORDS[tag] || tag;
      if (words.indexOf(w) < 0) words.push(w);
    });
    return words.join('/');
  }
  function fmtMarginAt(m, race) { return m === null ? 'n/a' : (m >= 0 ? slotTag(race, 'dem') : slotTag(race, 'rep')) + '+' + Math.abs(m * 100).toFixed(1); }
  function fmtTurnoutAt(t) { return t === null ? 'n/a' : (t * 100).toFixed(1) + '%'; }
  function updateShiftRows(i, o) {
    var on = shiftActive() && layerMode === 'election';
    ['shift', 'shiftft', 'shiftA', 'shiftAr', 'shiftB', 'shiftBr'].forEach(function(r) { document.getElementById(i + '-' + r + '-row').hidden = !on; });
    ['dem', 'rep', 'other'].forEach(function(r) { document.getElementById(i + '-' + r + '-row').style.display = on ? 'none' : ''; });
    ['shiftft', 'shiftAr', 'shiftBr'].forEach(function(r) { document.getElementById(i + '-' + r + '-row').classList.toggle('shift-gap', on); });
    if (!on) return;
    var raceA = raceByKey(shiftFromKey), raceB = raceByKey(shiftToKey);
    function rawMargin(dv, rv, race) {
      var s = sidesFor(dv, rv, race), df = s[0] - s[1];
      return s[0] + s[1] === 0 ? 'n/a' : (df >= 0 ? slotTag(race, 'dem') : slotTag(race, 'rep')) + '+' + Math.abs(df).toLocaleString();
    }
    document.getElementById(i + '-shiftA-label').textContent = shiftRaceName(shiftFromKey) + ' Margin';
    document.getElementById(i + '-shiftA').textContent = fmtMarginAt(marginFor(o.shAd, o.shAr, o.shAo, raceA), raceA);
    document.getElementById(i + '-shiftAr').textContent = rawMargin(o.shAd, o.shAr, raceA);
    document.getElementById(i + '-shiftB-label').textContent = shiftRaceName(shiftToKey) + ' Margin';
    document.getElementById(i + '-shiftB').textContent = fmtMarginAt(marginFor(o.shBd, o.shBr, o.shBo, raceB), raceB);
    document.getElementById(i + '-shiftBr').textContent = rawMargin(o.shBd, o.shBr, raceB);
    function leadClass(dv, rv, race) { var s = sidesFor(dv, rv, race); return 'n' + (s[0] + s[1] === 0 || s[0] === s[1] ? '' : s[0] > s[1] ? ' dem-text' : ' rep-text'); }
    document.getElementById(i + '-shiftA').className = document.getElementById(i + '-shiftAr').className = leadClass(o.shAd, o.shAr, raceA);
    document.getElementById(i + '-shiftB').className = document.getElementById(i + '-shiftBr').className = leadClass(o.shBd, o.shBr, raceB);
    var p = shiftParts(o), t = electionView === 'turnout', v = t ? p.turnout : p.margin;
    document.getElementById(i + '-shift-label').textContent = t ? 'Turnout Shift' : 'Margin Shift';
    document.getElementById(i + '-shift').textContent = v === null ? (!t && shiftMarginOff() ? '-' : 'no data')
      : t ? (v >= 0 ? '+' : '−') + Math.abs(v * 100).toFixed(1) + ' pts'
          : (v >= 0 ? shiftSideWord('dem') : shiftSideWord('rep')) + ' +' + Math.abs(v * 100).toFixed(1) + ' pts';
    var shiftEl = document.getElementById(i + '-shift'), ftEl = document.getElementById(i + '-shiftft');
    shiftEl.className = 'n' + (t || v === null || v === 0 ? '' : v > 0 ? ' dem-text' : ' rep-text');
    ftEl.textContent = '';
    function ftPart(text, m) {
      var sp = document.createElement('span');
      sp.textContent = text;
      if (!t && m !== null && m !== 0) sp.className = m > 0 ? 'dem-text' : 'rep-text';
      ftEl.appendChild(sp);
    }
    ftPart(t ? fmtTurnoutAt(p.tA) : fmtMarginAt(p.mA, raceA), p.mA);
    ftEl.appendChild(document.createTextNode(' → '));
    ftPart(t ? fmtTurnoutAt(p.tB) : fmtMarginAt(p.mB, raceB), p.mB);
  }
  // Short names of the races for the shift title and labels ("Shift From 2022 Gov → 2026 Gov"), so they stay on one line
  var SHIFT_ABBREV = {
    'President': 'Pres', 'U.S. Senate': 'Sen', 'Senate': 'Sen', 'Senate (Special)': 'Sen (Special)', 'Senate (Full Term)': 'Sen (Full Term)',
    'U.S. House': 'House', 'Governor': 'Gov', 'Lieutenant Governor': 'Lt. Gov', 'Attorney General': 'AG', 'Secretary of State': 'SoS',
    'Treasurer': 'Treas', 'State Treasurer': 'Treas', 'Auditor': 'Aud', 'Controller': 'Cont', 'Comptroller General': 'Comp',
    'Superintendent': 'Supt.', 'State Superintendent of Education': 'Supt.', 'Public Lands': 'Pub. Lands', 'School and Public Lands': 'SPL',
    'Public Utilities Commission': 'PUC', 'Insurance Commissioner': 'Ins. Comm.', 'Commissioner of Agriculture': 'Ag. Comm.'
  };
  function shiftLabel(label) {
    if (SHIFT_ABBREV[label]) return SHIFT_ABBREV[label];
    var m = label.match(/^(\S+) Congressional District$/);
    if (m) return m[1] + ' CD';
    // legislative seats: "St. Sen (12th)", "St. House (12th)", and with a seat "St. House (12.1)" or "St. House (12A)"
    if ((m = label.match(/^(\d+)(\S*) (Senate|House|Assembly) District(?:, (?:Seat|Pos\.) (\w+))?$/))) {
      var chamber = m[3] === 'Senate' ? 'St. Sen' : m[3] === 'Assembly' ? 'St. Asm' : 'St. House';
      return chamber + ' (' + (m[4] ? m[1] + (/^\d+$/.test(m[4]) ? '.' : '') + m[4] : m[1] + m[2]) + ')';
    }
    return label;
  }
  function shiftRaceName(key) { var r = raceByKey(key); return r ? r.year + ' ' + shiftLabel(r.label) : ''; }
  // The title of the shift map. `short`: with the short race names ("Shift From 2022 Gov → 2026 Gov"), used only when the full one does not fit
  function shiftTitle(short) {
    var ra = raceByKey(shiftFromKey), rb = raceByKey(shiftToKey), head = electionView === 'turnout' ? 'Turnout Shift From ' : 'Shift From ';
    if (!ra || !rb) return head;
    function nm(r) { return r.year + ' ' + (short ? shiftLabel(r.label) : r.label); }
    if (ra.label === rb.label) return head + ra.year + ' → ' + rb.year + ' ' + (short ? shiftLabel(ra.label) : ra.label);   // the same race in two years: "2020 → 2024 President"
    return head + nm(ra) + ' → ' + nm(rb);
  }
  function renderShiftLegend() {
    var t = electionView === 'turnout', sc = t ? SHIFT_TURNOUT_SCALE : SHIFT_MARGIN_SCALE;
    function block(label, v) {
      var hi = Math.round(v * 100), mid = Math.round(v * 500) / 10;
      return '<div class="legend-scale-label">' + label + '</div>' +
        '<div class="legend-bar"' + (t ? ' style="background:linear-gradient(to right, #d73027, #ffffff, #1a9850)"' : '') + '></div>' +
        '<div class="legend-ticks"><span>-' + hi + '</span><span>-' + mid + '</span><span>0</span><span>+' + mid + '</span><span>+' + hi + '</span></div>';
    }
    document.getElementById('legend-shift').innerHTML =
      block(capFirst(geoUnit(false)) + (t ? ' Turnout Shift' : ' Margin Shift'), sc.precinct) +
      block('District ' + (t ? 'Turnout' : 'Margin') + ' Shift', sc.district) +
      '<div class="legend-names">' + (t ? '<span>Lower turnout</span><span>Higher turnout</span>' : '<span>Toward ' + shiftSideWord('rep') + '</span><span>Toward ' + shiftSideWord('dem') + '</span>') + '</div>';
  }
  function refreshShift() {
    shiftReady = false;
    if (!shiftMode || !shiftFromKey || !shiftToKey) return;
    var token = ++shiftToken;
    loading.hidden = false;
    loading.textContent = 'Loading shift…';
    Promise.all([loadGeometry(), fetchRaceRecords(raceByKey(shiftFromKey)), fetchRaceRecords(raceByKey(shiftToKey))]).then(function(res) {
      if (token !== shiftToken) return;
      var shiftUnits = editor ? editor.parents : shapes;
      for (var i = 0; i < shiftUnits.length; i++) for (var k = 0; k < SHIFT_KEYS.length; k++) shiftUnits[i][SHIFT_KEYS[k]] = 0;
      [['shAd', 'shAr', 'shAo', res[1]], ['shBd', 'shBr', 'shBo', res[2]]].forEach(function(spec) {
        var recs = spec[3];
        for (var j = 0; j < recs.length; j++) {
          var s = shapesIndex[recs[j].county + '|' + recs[j].precinct];
          if (!s) continue;
          s[spec[0]] = recs[j].dem;
          s[spec[1]] = recs[j].rep;
          s[spec[2]] = recs[j].other;
        }
      });
      shiftReady = true;
      countyAggCache = {};
      loading.hidden = true;
      applyRaceColors(raceByKey(shiftToKey));
      recomputeDistricts();
    }).catch(function(err) {
      if (token === shiftToken) loading.textContent = 'Could not load shift: ' + err.message;
    });
  }
  function setShiftMode(on) {
    shiftMode = on;
    shiftPanel.hidden = !on;
    shiftBox.classList.toggle('active', on);
    if (on) {
      Array.prototype.forEach.call(document.querySelectorAll('#race-list .race-box'), function(b) { b.classList.remove('active'); });
      layerMode = 'election';
      refreshShift();
      syncLayerUI();
    } else {
      shiftToken++;
      shiftReady = false;
      if (activeRace) applyRaceColors(activeRace);
      if (selectedRaceKey && raceButtonEls[selectedRaceKey]) raceButtonEls[selectedRaceKey].classList.add('active');
      recomputeDistricts();
    }
  }
  function populateShiftSelects(races) {
    [shiftFromSel, shiftToSel].forEach(function(sel) {
      sel.innerHTML = '';
      races.forEach(function(r) {
        var opt = document.createElement('option');
        opt.value = r.key;
        opt.textContent = r.year + ' ' + r.label;
        sel.appendChild(opt);
      });
    });
    var to = races[0], from = races[1] || races[0];
    for (var i = 1; i < races.length; i++) if (races[i].label === to.label && races[i].year !== to.year) { from = races[i]; break; }
    // the shift map opens on 2020 President -> 2024 President when the state has both (otherwise the newest race against its previous election)
    var pres20 = null, pres24 = null;
    races.forEach(function(r) {
      if (r.label === 'President' && r.year === '2020') pres20 = r;
      if (r.label === 'President' && r.year === '2024') pres24 = r;
    });
    if (pres20 && pres24) { from = pres20; to = pres24; }
    shiftToKey = to.key;
    shiftFromKey = from.key;
    shiftToSel.value = shiftToKey;
    shiftFromSel.value = shiftFromKey;
  }
  shiftBox.addEventListener('click', function() { setShiftMode(!shiftMode); });
  shiftFromSel.addEventListener('change', function() { shiftFromKey = shiftFromSel.value; refreshShift(); });
  shiftToSel.addEventListener('change', function() { shiftToKey = shiftToSel.value; refreshShift(); });
  var adjCache = null;
  // ============================================================================
  // Unit fill colors
  // Chooses the fill color of each unit and district and keeps the margin legend.
  // ============================================================================
  function buildAdjacency() {
    var n = shapes.length, owner = new Map(), nbrs = new Array(n), free = new Uint8Array(n), i, r, p;
    for (i = 0; i < n; i++) nbrs[i] = [];
    function edgeKey(a, b) {
      var ka = a[0] + ',' + a[1], kb = b[0] + ',' + b[1];
      return ka < kb ? ka + '|' + kb : kb + '|' + ka;
    }
    for (i = 0; i < n; i++) {
      for (r = 0; r < shapes[i].rings.length; r++) {
        var ring = shapes[i].rings[r];
        for (p = 0; p < ring.length - 1; p++) {
          if (ring[p][0] === ring[p + 1][0] && ring[p][1] === ring[p + 1][1]) continue;
          var k = edgeKey(ring[p], ring[p + 1]), o = owner.get(k);
          if (o === undefined) owner.set(k, i);
          else if (o >= 0 && o !== i) { nbrs[i].push(o); nbrs[o].push(i); owner.set(k, -1); }
        }
      }
    }
    for (i = 0; i < n; i++) {
      for (r = 0; r < shapes[i].rings.length && !free[i]; r++) {
        var rg = shapes[i].rings[r];
        for (p = 0; p < rg.length - 1; p++) {
          if (rg[p][0] === rg[p + 1][0] && rg[p][1] === rg[p + 1][1]) continue;
          if (owner.get(edgeKey(rg[p], rg[p + 1])) >= 0) { free[i] = 1; break; }
        }
      }
    }
    return { nbrs: nbrs, free: free };
  }
  var raceCoveredCounties = {};
  function inCoveredCounty(s) {
    return !!(activeRace && activeRace.provisional && (activeRace.group !== 'more' || activeRace.moreGroup === 'statewide') &&
              raceCoveredCounties[s.county]);
  }
  function markEnclosedUnits() {
    var n = shapes.length, i;
    for (i = 0; i < n; i++) shapes[i].enclosed = false;
    if (!adjCache || adjCache.nbrs.length !== n) adjCache = buildAdjacency();
    var nbrs = adjCache.nbrs, free = adjCache.free, seen = new Uint8Array(n);
    function hasVotes(s) { return s.dem + s.rep + s.other > 0; }
    for (i = 0; i < n; i++) {
      if (seen[i] || hasVotes(shapes[i])) continue;
      var stack = [i], comp = [], open = false;
      seen[i] = 1;
      while (stack.length) {
        var cur = stack.pop();
        comp.push(cur);
        if (free[cur]) open = true;
        var nb = nbrs[cur];
        for (var q = 0; q < nb.length; q++) {
          var m = nb[q];
          if (!seen[m] && !hasVotes(shapes[m])) { seen[m] = 1; stack.push(m); }
        }
      }
      if (!open) for (var c = 0; c < comp.length; c++) shapes[comp[c]].enclosed = true;
    }
  }
  function layerFill(s) {
    if (layerMode === 'population') {
      if (popLayerFor(popKey).tabula) {
        var tcs = tabulaClass(s);
        return tcs ? tabulaColor(tcs) : NODATA_FILL;
      }
      if (popLayerFor(popKey).cat) {
        var top = topEthnicity(s);
        return top ? shadeFor(top.group.color, top.pct) : NODATA_FILL;
      }
      var v = layerValue(s, popKey);
      if (v === null || (!popLayerFor(popKey).pct && !popLayerFor(popKey).chg && !(v > 0))) return NODATA_FILL;
      if (popLayerFor(popKey).chg) return chgColor(v, popScale);
      return schemeColor(popPos(v, popScale));
    }
    if (shiftActive()) return shiftFill(s, false);
    if (activeRace && activeRace.sparse && !(s.dem + s.rep + s.other > 0) && !s.enclosed && !inCoveredCounty(s)) return NODATA_FAINT_FILL;
    if (electionView === 'turnout') {
      return layerFillTurnout(turnoutOf(s));
    }
    return colorFor(s.margin, undefined, s.lead);
  }
  var DISTRICT_LEAN_SCALE = 0.3;
  function districtLayerFill(stats) {
    if (!stats) return NODATA_FILL;
    if (layerMode === 'population') {
      if (!(stats.count > 0)) return NODATA_FILL;
      if (popLayerFor(popKey).tabula) {
        var tcd = tabulaClass(stats);
        return tcd ? tabulaColor(tcd) : NODATA_FILL;
      }
      if (popLayerFor(popKey).cat) {
        var dtop = topEthnicity(stats);
        return dtop ? shadeFor(dtop.group.color, dtop.pct) : NODATA_FILL;
      }
      var dv = layerValue(stats, popKey);
      if (dv === null) return NODATA_FILL;
      if (popLayerFor(popKey).chg) return chgColor(dv, districtPopScale);
      if (districtPopScale.mid !== undefined) {
        var dm = districtPopScale.mid;
        return schemeColor(dv <= dm ? 0.5 * scalePos(dv, districtPopScale.lo, dm) : 0.5 + 0.5 * scalePos(dv, dm, districtPopScale.hi));
      }
      return schemeColor(scalePos(dv, districtPopScale.lo, districtPopScale.hi));
    }
    if (shiftActive() && stats.count > 0) return shiftFill(stats, true);
    if (electionView === 'turnout') {
      return layerFillTurnout(turnoutOf(stats));
    }
    return colorFor(stats.margin, DISTRICT_LEAN_SCALE, stats.lead);
  }
  // Screenshot option "5 shades per candidate": a margin falls into one of five steps (0-4.99, 5-9.99, 10-14.99, 15-19.99, 20+ points).
  var shotBinned = false;
  var SHOT_BIN_T = [0.25, 0.45, 0.65, 0.82, 1.0];
  function shotBinT(margin) { return SHOT_BIN_T[Math.min(4, Math.floor(Math.abs(margin) * 100 / 5))]; }
  function colorFor(margin, maxMargin, lead) {
    if (margin === null) return NODATA_FILL;
    var t = shotBinned ? shotBinT(margin) : Math.min(Math.abs(margin) / (maxMargin || 1.0), 1.0);
    return lerpColor(t, lead === 'x' ? OTHER_RGB : (margin > 0 ? DEM : REP));
  }
  var OTHER_RGB = [0x69, 0x69, 0x69];
  function setMargin(o) {
    var d = o.dem, r = o.rep, allOther = o.other, x = allOther;
    if (activeRace && activeRace.threeWay) x = Math.min(o.third || 0, allOther);
    o.lead = null;
    if (!(d + r + allOther > 0)) { o.margin = null; return; }
    var order = [['d', d], ['r', r], ['x', x]].sort(function(a, b) { return b[1] - a[1]; });
    if (activeRace && activeRace.threeWay) {
      var gap = (order[0][1] - order[1][1]) / (d + r + allOther);
      o.lead = order[0][0];
      o.margin = order[0][0] === 'r' ? -gap : gap;
      return;
    }
    if (order[0][0] !== 'x' && order[1][0] !== 'x') {
      o.margin = (d - r) / (d + r + allOther);   // the first place's lead over the second, as a share of all the votes (the other candidates count in the total)
      o.lead = o.margin >= 0 ? 'd' : 'r';
      return;
    }
    var top = order[0], second = order[1], mag = (top[1] - second[1]) / (d + r + allOther);
    o.lead = top[0];
    o.margin = top[0] === 'r' ? -mag : mag;
  }
  function leaderName(o, race) {
    return o.lead === 'x' ? (race.threeWay ? race.otherShort : 'Other') : (o.margin >= 0 ? race.demShort : race.repShort);
  }
  function setOtherLabel(row, race) {
    var label = row.querySelector('.other-text');
    if (!label) return;
    label.textContent = race && race.threeWay ? race.otherName : 'Other';
    label.style.color = race && race.threeWay ? (race.otherColor || OTHER_HEX) : '';
  }
  var OTHER_HEX = '#8a8f98';
  function setMarginLegend(race) {
    var three = !!(race && race.threeWay);
    document.body.classList.toggle('three-way', three);   // compact side panel: a three-way race has more rows to fit
    document.getElementById('legend-margin-two').hidden = three;
    var box = document.getElementById('legend-margin-three');
    box.hidden = !three;
    if (!three) { box.innerHTML = ''; return; }
    var items = [[race.demShort, race.demColor || DEFAULT_DEM_HEX], [race.repShort, race.repColor || DEFAULT_REP_HEX],
                 [race.otherShort, race.otherColor || '#696969']];
    var html = '';
    [['Precinct lead', ['Even', '+50', '+100']], ['District lead', ['Even', '+15', '+30']]].forEach(function(scale) {
      html += '<div class="legend-scale-label">' + (scale[0] === 'Precinct lead' ? capFirst(geoUnit(false)) + ' lead' : scale[0]) + '</div>';
      items.forEach(function(it) {
        html += '<div class="legend-scale-label" style="color:' + it[1] + '">' + it[0] + '</div>' +
          '<div class="legend-bar" style="background:linear-gradient(to right, #ffffff, ' + it[1] + ')"></div>' +
          '<div class="legend-ticks"><span>' + scale[1][0] + '</span><span>' + scale[1][1] + '</span><span>' + scale[1][2] + '</span></div>';
      });
    });
    box.innerHTML = html;
  }
  var base = { x: 0, y: 0, w: 1, h: 1 };
  // ============================================================================
  // Shape paths and geometry helpers
  // Holds the view, builds drawable paths from shape data and provides ring and polygon math.
  // ============================================================================
  var view = { x: 0, y: 0, w: 1, h: 1 };
  var minScale = 0.55, maxScale = 20000, defaultScale = 0.85;
  var borderBase = 0.15;
  var SEAM_PLUG_WIDTH = 1.5;
  var DISTRICT_PLUG_WIDTH = 2;
  var districtBorderBase = 1;
  var countyBorderBase = 0.5;
  var borderColor = '#000000';
  var districtBorderColor = '#000000';
  var countyBorderColor = '#000000';
  var COUNTY_BORDER_ALPHA = 0.85;
  var cityBorderBase = 0.5, cityBorderColor = '#000000', CITY_BORDER_ALPHA = 0.85;
  function hexToRgba(hex, a) {
    var c = hexToRgb(hex);
    return 'rgba(' + c[0] + ', ' + c[1] + ', ' + c[2] + ', ' + a + ')';
  }
  var showDistrictLabels = false;
  var showUnitsInDistrict = false;
  var showCountyBorders = false;
  var showCityBorders = false;
  var highlightDistrict = false;
  function isDimmed(s) {
    return highlightDistrict && activeDistrictId !== null && s.districtId !== null && s.districtId !== activeDistrictId;
  }
  function showsUnit(s) {
    return showUnitsInDistrict && activeDistrictId !== null && s.districtId === activeDistrictId;
  }
  var countyBorderPath = null;
  var cityBorderPath = null;   // every city outline in one Path2D (cities.json)
  var cityPathByName = {};     // city name -> its outline (all of its pieces), for the Color By City hover
  var cityBoxByName = {};      // city name -> [minX, minY, maxX, maxY] of its outline
  var cityRingsByName = {};    // city name -> its outline rings ([[x, y], ...] each)
  var cityBandsByName = {};    // city name -> its edges sorted into horizontal bands, so a point test only looks at a few edges
  function cityContains(name, x, y) {
    var idx = cityBandsByName[name];
    if (!idx) {
      var rings = cityRingsByName[name], box = cityBoxByName[name];
      if (!rings || !box) return false;
      var total = 0, r, i;
      for (r = 0; r < rings.length; r++) total += rings[r].length;
      var n = Math.max(16, Math.min(1024, Math.ceil(total / 12)));
      var h = (box[3] - box[1]) / n || 1, bands = [];
      for (i = 0; i < n; i++) bands.push([]);
      for (r = 0; r < rings.length; r++) {
        var ring = rings[r];
        for (i = 0; i < ring.length; i++) {
          var p = ring[i], q = ring[(i + 1) % ring.length];
          if (p[1] === q[1]) continue;
          var lo = Math.max(0, Math.floor((Math.min(p[1], q[1]) - box[1]) / h));
          var hi = Math.min(n - 1, Math.floor((Math.max(p[1], q[1]) - box[1]) / h));
          for (var b = lo; b <= hi; b++) bands[b].push(p[0], p[1], q[0], q[1]);
        }
      }
      idx = cityBandsByName[name] = { y0: box[1], h: h, n: n, bands: bands };
    }
    var bi = Math.floor((y - idx.y0) / idx.h);
    if (bi === idx.n && y === idx.y0 + idx.n * idx.h) bi = idx.n - 1;
    if (bi < 0 || bi >= idx.n) return false;
    var e = idx.bands[bi], inside = false;
    for (var k = 0; k < e.length; k += 4) {
      var y1 = e[k + 1], y2 = e[k + 3];
      if ((y1 > y) !== (y2 > y) && x < (e[k + 2] - e[k]) * (y - y1) / (y2 - y1) + e[k]) inside = !inside;
    }
    return inside;
  }
  function cityShown(name) { return !!name && (showCdpPlaces || !cdpNames[name]); }   // false for a census-designated place the map view hides
  var cityData = null, cdpNames = {}, showCdpPlaces = false;   // cities.json as fetched; the names in it that are census-designated places; whether those are drawn
  function applyCityLayer() {
    var c = cityData;
    if (!c) return;
    var lineSet = !showCdpPlaces && c.cityLines ? c.cityLines : c.lines;
    {
        cityBorderPath = new Path2D();
        cityPathByName = {};
        cityBoxByName = {};
        cityRingsByName = {};
        cityBandsByName = {};
        c.records.forEach(function(rec) {
          if (rec.cdp && !showCdpPlaces) return;
          var cp = new Path2D(rec.d);
          var cbox = cityBoxByName[rec.name] || (cityBoxByName[rec.name] = [Infinity, Infinity, -Infinity, -Infinity]);
          var crings = cityRingsByName[rec.name] || (cityRingsByName[rec.name] = []);
          rec.d.split('M').forEach(function(chunk) {
            var pairs = chunk.match(/-?\d+\.?\d*,-?\d+\.?\d*/g);
            if (!pairs || pairs.length < 3) return;
            var ring = [];
            for (var pi = 0; pi < pairs.length; pi++) {
              var comma = pairs[pi].indexOf(','), px = +pairs[pi].slice(0, comma), py = +pairs[pi].slice(comma + 1);
              ring.push([px, py]);
              if (px < cbox[0]) cbox[0] = px;
              if (py < cbox[1]) cbox[1] = py;
              if (px > cbox[2]) cbox[2] = px;
              if (py > cbox[3]) cbox[3] = py;
            }
            crings.push(ring);
          });
          if (!(lineSet && lineSet.length)) cityBorderPath.addPath(cp);
          if (!cityPathByName[rec.name]) cityPathByName[rec.name] = new Path2D();
          cityPathByName[rec.name].addPath(cp);
        });
        // A build that wrote "lines" (every border two cities share once) is stroked from those.
        cityLineRuns = null;
        if (lineSet && lineSet.length) {
          cityLineRuns = [];
          lineSet.forEach(function(d) { cityBorderPath.addPath(new Path2D(d)); parseRings(d).forEach(function(r) { cityLineRuns.push(r); }); });
        }
    }
  }

  var overlayColor = '#000000', overlayWidth = 1;   // boundary overlay line style (px)
  var overlayLines = null, overlayPath = null, overlayLabel = '';   // uploaded GeoJSON boundary overlay (view only)
  var overlayPolys = null, countyLineRings = null;   // the overlay's and the county outlines' points, for the GPU lines
  var countyLinesOpen = false;   // countyLineRings are counties.json "lines" (open runs, each shared border once), not closed outlines
  var cityLineRuns = null;       // cities.json "lines" (each shared border once), when the build wrote them: drawn instead of the outlines
  var countyRecordPaths = [];   // one Path2D per county outline, in the same order as counties.json
  var countyOutlineCache = {};  // county name -> the matching outline Path2D (or false when none matched)
  var districtBorderSegments = [];
  var districtFillPaths = {};
  var LOD_EPS = [0, 0.25, 0.5];   // finer than before (was 0.4 / 1.2): the coarse level merged Puget Sound's small islands and channels into blobs
  var districtFillLod = [{}, {}, {}];
  var districtBorderLod = [[], [], []];
  var districtExactLod = [[], [], []];   // the same, for the districts drawing a stored border only
  function lodForScale(cssScale) { return cssScale <= 0.65 ? 2 : (cssScale <= 2 ? 1 : 0); }
  // A ring (or line) thinned for a coarser detail level: every point is snapped to an eps grid and repeats (and
  // there-and-back spikes) are dropped. A point lands on the same grid point whichever shape's ring it is in and wherever
  // that ring starts, so an edge two neighbours share stays one identical line at every level: no hairline gaps,
  // slivers of overlap or doubled borders between them when zoomed out. (Thinning by "at least eps from the last point
  // kept" walked each ring from its own start and direction, so neighbours kept different points along the same edge.)
  // The GPU triangulation worker's readRing() does exactly the same; keep the two in step.
  function decimateRing(ring, eps) {
    var n = ring.length;
    if (n < 4 || !(eps > 0)) return ring;
    var out = [], px = NaN, py = NaN;
    for (var i = 0; i < n; i++) {
      var x = Math.round(ring[i][0] / eps) * eps, y = Math.round(ring[i][1] / eps) * eps;
      if (x === px && y === py) continue;
      px = x; py = y;
      var m = out.length;
      if (m >= 2 && out[m - 2][0] === x && out[m - 2][1] === y) { out.pop(); continue; }
      out.push([x, y]);
    }
    if (out.length < 4) return ring;
    // A ring about as small as the grid (a block group of a big state's city, zoomed far out) can collapse to a sliver or a line
    // and vanish: such a ring keeps its full outline when the thinned one lost most of its area.
    var a0 = 0, a1 = 0, q;
    for (q = 0; q + 1 < n; q++) a0 += ring[q][0] * ring[q + 1][1] - ring[q + 1][0] * ring[q][1];
    for (q = 0; q + 1 < out.length; q++) a1 += out[q][0] * out[q + 1][1] - out[q + 1][0] * out[q][1];
    if (Math.abs(a1) < 0.5 * Math.abs(a0)) return ring;
    return out;
  }
  function addRingToPath(path, ring) {
    path.moveTo(ring[0][0], ring[0][1]);
    for (var p = 1; p < ring.length; p++) path.lineTo(ring[p][0], ring[p][1]);
    path.closePath();
  }
  function shapePath(s, lod) {
    var p = s.paths[lod];
    if (p) return p;
    p = new Path2D();
    for (var r = 0; r < s.rings.length; r++) addRingToPath(p, lod ? decimateRing(s.rings[r], LOD_EPS[lod]) : s.rings[r]);
    s.paths[lod] = p;
    return p;
  }
  function orientedShapePath(s, lod) {
    s._oriented = s._oriented || [null, null, null];
    if (s._oriented[lod]) return s._oriented[lod];
    var path = new Path2D();
    function area(r) { var a = 0; for (var i = 0; i + 1 < r.length; i++) a += r[i][0] * r[i + 1][1] - r[i + 1][0] * r[i][1]; return a / 2; }
    function put(ring, outer) {
      var r = lod ? decimateRing(ring, LOD_EPS[lod]) : ring;
      addRingToPath(path, (area(r) > 0) === outer ? r : r.slice().reverse());
    }
    if (s._polygons) {
      s._polygons.forEach(function(poly) { poly.forEach(function(ring, i) { put(ring, i === 0); }); });
    } else {
      var ref = 0, refArea = 0;
      s.rings.forEach(function(r) { var a = area(r); if (Math.abs(a) > Math.abs(refArea)) { refArea = a; ref = a > 0 ? 1 : -1; } });
      s.rings.forEach(function(r) { put(r, area(r) * ref > 0); });
    }
    s._oriented[lod] = path;
    return path;
  }
  var districtLabelPoints = {};
  var shapes = [];
  var editor = null;   // block-splitting controller (created at the end of this script)
  function displayPath(s, lod, scale) {
    if (!s._atoms) return shapePath(s, lod);
    s.displayPaths = s.displayPaths || [null, null, null];
    s.displayScales = s.displayScales || [null, null, null];
    var bucket = scale > 0 ? Math.pow(2, Math.floor(Math.log2(scale))) : null;
    if (s.displayPaths[lod] && s.displayScales[lod] === bucket) return s.displayPaths[lod];
    var path = new Path2D();
    var rings = s.displayRings || s.rings;
    for (var r = 0; r < rings.length; r++) {
      var ring = rings[r];
      if (!CivitasEditor.displayRing(ring, lod, bucket)) continue;
      var use = lod ? decimateRing(ring, LOD_EPS[lod]) : ring;
      if (use.length >= 4) addRingToPath(path, use);
    }
    s.displayScales[lod] = bucket;
    s.displayPaths[lod] = path;
    return path;
  }
  var strokeShapes = [];

  var RING_POW10 = [1, 10, 100, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15];
  function parseRings(d) {
    var rings = [], ring = [], n = d.length, i = 0, c, x = 0, haveX = false;
    while (i < n) {
      c = d.charCodeAt(i);
      if (c === 32) { i++; continue; }
      if (c === 77) {                       // M: a new ring (the one before must have been closed)
        if (haveX || ring.length) return parseRingsSlow(d);
        i++; continue;
      }
      if (c === 90) {                       // Z: the ring is complete
        if (haveX) return parseRingsSlow(d);
        if (ring.length) { rings.push(ring); ring = []; }
        i++; continue;
      }
      var neg = false, mant = 0, digits = 0, frac = 0;
      if (c === 45) { neg = true; i++; }
      for (; i < n; i++) { c = d.charCodeAt(i); if (c < 48 || c > 57) break; mant = mant * 10 + (c - 48); digits++; }
      if (i < n && d.charCodeAt(i) === 46) {
        i++;
        for (; i < n; i++) { c = d.charCodeAt(i); if (c < 48 || c > 57) break; mant = mant * 10 + (c - 48); digits++; frac++; }
      }
      if (!digits || digits > 15) return parseRingsSlow(d);
      var v = frac ? mant / RING_POW10[frac] : mant;
      if (neg) v = -v;
      c = i < n ? d.charCodeAt(i) : 32;
      if (!haveX) {
        if (c !== 44) return parseRingsSlow(d);
        x = v; haveX = true; i++;
      } else {
        if (c !== 32) return parseRingsSlow(d);
        ring.push([x, v]); haveX = false;
      }
    }
    if (haveX) return parseRingsSlow(d);
    if (ring.length) rings.push(ring);
    return rings;
  }
  function parseRingsSlow(d) {
    var rings = [];
    var ringStrs = d.split(' Z');
    for (var i = 0; i < ringStrs.length; i++) {
      var s = ringStrs[i].trim();
      if (!s) continue;
      if (s.charAt(0) === 'M') s = s.slice(1).trim();
      var parts = s.split(' ');
      var ring = [];
      for (var j = 0; j < parts.length; j++) {
        var xy = parts[j].split(',');
        if (xy.length !== 2) continue;
        ring.push([parseFloat(xy[0]), parseFloat(xy[1])]);
      }
      if (ring.length) rings.push(ring);
    }
    return rings;
  }

  var MIN_RING_AREA = 1;

  function ringArea(ring) {
    var area = 0;
    for (var i = 0; i < ring.length - 1; i++) {
      area += ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1];
    }
    return Math.abs(area) / 2;
  }

  function ringCentroid(ring) {
    var a = 0, cx = 0, cy = 0;
    for (var i = 0; i < ring.length - 1; i++) {
      var x0 = ring[i][0], y0 = ring[i][1];
      var x1 = ring[i + 1][0], y1 = ring[i + 1][1];
      var cross = x0 * y1 - x1 * y0;
      a += cross;
      cx += (x0 + x1) * cross;
      cy += (y0 + y1) * cross;
    }
    a *= 0.5;
    if (Math.abs(a) < 1e-9) {
      var sx = 0, sy = 0, n = ring.length - 1;
      for (var i = 0; i < n; i++) { sx += ring[i][0]; sy += ring[i][1]; }
      return { x: sx / n, y: sy / n };
    }
    return { x: cx / (6 * a), y: cy / (6 * a) };
  }

  var UNION_CHUNK = 256;
  function unionItems(items, failed) {
    if (!items.length) return null;
    if (items.length === 1) return items[0].mp;
    if (items.length <= UNION_CHUNK) {
      try { return polygonClipping.union.apply(null, items.map(function(i) { return i.mp; })); } catch (err) {}
      for (var gi = 0; gi < UNION_RETRY_GRIDS.length; gi++) {
        try { return polygonClipping.union.apply(null, items.map(function(i) { return snapMultiPolygon(i.mp, UNION_RETRY_GRIDS[gi]); })); } catch (err) {}
      }
      if (items.length === 2) { failed.push(items[1].shape); return items[0].mp; }
    }
    var mid = items.length >> 1;
    var a = unionItems(items.slice(0, mid), failed);
    var b = unionItems(items.slice(mid), failed);
    if (!a) return b;
    if (!b) return a;
    try { return polygonClipping.union(a, b); } catch (err) {}
    for (var gj = 0; gj < UNION_RETRY_GRIDS.length; gj++) {
      try { return polygonClipping.union(snapMultiPolygon(a, UNION_RETRY_GRIDS[gj]), snapMultiPolygon(b, UNION_RETRY_GRIDS[gj])); } catch (err) {}
    }
    items.slice(mid).forEach(function(i) { failed.push(i.shape); });
    return a;
  }
  var UNION_RETRY_GRIDS = [1e-6, 1e-5, 1e-4];

  function pointInRing(x, y, ring) {
    var inside = false;
    for (var i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      var xi = ring[i][0], yi = ring[i][1], xj = ring[j][0], yj = ring[j][1];
      if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) inside = !inside;
    }
    return inside;
  }

  var unassignedPoints = null;
  function holeHoldsUnassignedShape(ring) {
    var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (var i = 0; i < ring.length; i++) {
      if (ring[i][0] < minX) minX = ring[i][0];
      if (ring[i][0] > maxX) maxX = ring[i][0];
      if (ring[i][1] < minY) minY = ring[i][1];
      if (ring[i][1] > maxY) maxY = ring[i][1];
    }
    for (var p = 0; p < unassignedPoints.length; p++) {
      var pt = unassignedPoints[p];
      if (pt.x < minX || pt.x > maxX || pt.y < minY || pt.y > maxY) continue;
      if (pointInRing(pt.x, pt.y, ring)) return true;
    }
    return false;
  }

  var BORDERS_BY_UNIT = false;
  var DRAW_SPLIT_PIECES = false;
  var mapView = { borders: true, pieces: false };
  function setMapView(v) {
    mapView = { borders: !(v && v.borders === false), pieces: !!(v && v.pieces) };
  }
  function mapViewForSave() { return mapView.borders && !mapView.pieces ? undefined : { borders: mapView.borders, pieces: mapView.pieces }; }
  var overlayPieces = [];   // pieces of split units lying in another district than their unit's home: fill only
  var districtGeomCache = {};
  var dirtyDistricts = {};
  var anyBordersDirty = true;
  var allBordersDirty = true;
  function markDistrictDirty(id) {
    if (id === null || id === undefined) return;
    dirtyDistricts[id] = true;
    anyBordersDirty = true;
    districtExtentVersion++;
  }
  function markAllBordersDirty() { allBordersDirty = true; anyBordersDirty = true; districtExtentVersion++; }
  // The bounding box of every district's units ({ id: [x0, y0, x1, y1] }), worked out once per change instead of once per frame.
  // Kept until the districts are recomputed, the borders are all marked dirty or the shape list itself changes.
  var districtExtentVersion = 0, districtExtentCache = null;
  function districtExtents() {
    var c = districtExtentCache;
    if (c && c.shapes === shapes && c.len === shapes.length && c.version === districtExtentVersion) return c.extent;
    var extent = {};
    for (var i = 0; i < shapes.length; i++) {
      var s = shapes[i], k = s.districtId;
      if (k === null) continue;
      var b = s.bbox, ex = extent[k];
      if (!ex) extent[k] = [b[0], b[1], b[2], b[3]];
      else {
        if (b[0] < ex[0]) ex[0] = b[0];
        if (b[1] < ex[1]) ex[1] = b[1];
        if (b[2] > ex[2]) ex[2] = b[2];
        if (b[3] > ex[3]) ex[3] = b[3];
      }
    }
    districtExtentCache = { shapes: shapes, len: shapes.length, version: districtExtentVersion, extent: extent };
    return extent;
  }

  function shapeCenter(s) {
    if (s.center) return s.center;
    var big = s.rings[0], bigArea = ringArea(big);
    for (var r = 1; r < s.rings.length; r++) {
      var a = ringArea(s.rings[r]);
      if (a > bigArea) { big = s.rings[r]; bigArea = a; }
    }
    s.center = ringCentroid(big);
    return s.center;
  }

  // ============================================================================
  // District borders
  // Builds each district's outline from its units.
  // ============================================================================
  function snapMultiPolygon(mp, q) {
    var out = [];
    mp.forEach(function(poly) {
      var rings = [];
      poly.forEach(function(ring) {
        var pts = [];
        for (var i = 0; i < ring.length; i++) {
          var x = Math.round(ring[i][0] / q) * q, y = Math.round(ring[i][1] / q) * q;
          var last = pts[pts.length - 1];
          if (!last || last[0] !== x || last[1] !== y) pts.push([x, y]);
        }
        if (pts.length > 1 && (pts[0][0] !== pts[pts.length - 1][0] || pts[0][1] !== pts[pts.length - 1][1])) pts.push([pts[0][0], pts[0][1]]);
        if (pts.length >= 4) rings.push(pts);
      });
      if (rings.length) out.push(rings);
    });
    return out;
  }

  var MERGE_SNAP_GRIDS = [0.04, 0.1];   // map units, finest first (seams left by the coverage simplify are under 0.02 wide)
  function buildDistrictGeom(k, list) {
    var items = [];
    var hasBlockPieces = false;
    var unmergedPolys = 0;
    for (var c = 0; c < list.length; c++) if (list[c]._atoms && !list[c]._merged) unmergedPolys += list[c]._polygons.length;
    for (var m = 0; m < list.length; m++) {
      var sh = list[m];
      if (BORDERS_BY_UNIT && (sh._compact || sh._children)) hasBlockPieces = true;
      if (sh._atoms) {
        hasBlockPieces = true;
        var pieceBiggest = 0, pieceArea = 0, piecePerimeter = 0;
        for (var pj = 0; pj < sh.rings.length; pj++) {
          var pring = sh.rings[pj], parea = ringArea(pring);
          pieceBiggest = Math.max(pieceBiggest, parea);
          pieceArea += parea;
          for (var pq = 0; pq + 1 < pring.length; pq++) piecePerimeter += Math.hypot(pring[pq + 1][0] - pring[pq][0], pring[pq + 1][1] - pring[pq][1]);
        }
        var pieceHairline = pieceArea < 0.05 && piecePerimeter > 0 && 2 * pieceArea / piecePerimeter < 0.012;
        sh.drawSelf = !!sh._merged && pieceBiggest < MIN_RING_AREA && !pieceHairline;
        if (sh._merged && !sh._snapped) sh._snapped = snapMultiPolygon(sh._merged, 1e-7);
        items.push({ shape: sh, mp: sh._snapped || (unmergedPolys > 2000 && sh._parent && sh._parent.rings ? sh._parent.rings.map(function(ring) { return [ring]; }) : sh._polygons) });
        continue;
      }
      var biggest = 0, smallest = Infinity;
      for (var r = 0; r < sh.rings.length; r++) {
        var ra = ringArea(sh.rings[r]);
        biggest = Math.max(biggest, ra);
        smallest = Math.min(smallest, ra);
      }
      // A shape in several pieces (a block group of islands) is drawn by itself when any piece is too small for the merged outline,
      // which drops rings under MIN_RING_AREA; otherwise only its big piece would be colored.
      sh.drawSelf = smallest < MIN_RING_AREA;
      items.push({ shape: sh, mp: sh.rings.map(function(ring) { return [ring]; }) });
    }
    var failedShapes = [];
    var result = unionItems(items, failedShapes);
    // Pieces that should be one (split by a hairline seam) are merged by snapping every point to a grid. The snap moves the
    // whole outline off its neighbours' copy of the same edge (they are not snapped), so a shared border shows doubled when
    // zoomed in: the fine grid is tried first, and the coarse one only while pieces are still apart after it.
    for (var sg = 0; result && result.length > 1 && !hasBlockPieces && sg < MERGE_SNAP_GRIDS.length; sg++) {
      var snapped = items.map(function(it) { return { shape: it.shape, mp: snapMultiPolygon(it.mp, MERGE_SNAP_GRIDS[sg]) }; })
        .filter(function(it) { return it.mp.length; });
      var snapFailed = [];
      var result2 = snapped.length ? unionItems(snapped, snapFailed) : null;
      if (result2 && !snapFailed.length && result2.length < result.length) result = result2;
    }
    failedShapes.forEach(function(f) { f.drawSelf = true; });
    if (failedShapes.length && window.console) console.warn('district ' + k + ': ' + failedShapes.length + ' shape(s) could not be merged into the outline');
    if (!result) return null;
    return geomFromUnion(result, hasBlockPieces, false);
  }

  var THIN_HOLE_WIDTH = 0.6;      // map units: a hole thinner than this on average (2 * area / perimeter) is a seam, not land left out
  var THIN_HOLE_MAX_AREA = 400;   // and never one bigger than this, however thin
  function geomFromUnion(result, hasBlockPieces, exact) {
    var paths = [new Path2D(), new Path2D(), new Path2D()];
    var rings = [];
    var bestArea = -1, label = null;
    result.forEach(function(poly) {
      poly.forEach(function(ring, ringIdx) {
        var area = ringArea(ring);
        if (!exact && ringIdx === 0 && area < MIN_RING_AREA) return;   // holes are kept unless thin and empty (below): a tiny one may hold an unpainted shape
        // A thin hole is a seam between two units whose edges don't quite meet (shapes from two sources). Kept, it shows the
        // dark map through the district fill as a stray dashed line, so it is filled over unless an unpainted shape is in it.
        if (!exact && ringIdx > 0 && area < THIN_HOLE_MAX_AREA) {
          var holePerimeter = 0;
          for (var hp = 0; hp + 1 < ring.length; hp++) holePerimeter += Math.hypot(ring[hp + 1][0] - ring[hp][0], ring[hp + 1][1] - ring[hp][1]);
          if (holePerimeter > 0 && 2 * area / holePerimeter < THIN_HOLE_WIDTH && !(unassignedPoints && unassignedPoints.length && holeHoldsUnassignedShape(ring))) return;
        }
        if (!exact && hasBlockPieces && area < 0.05) {
          var perimeter = 0;
          for (var pr = 0; pr + 1 < ring.length; pr++) perimeter += Math.hypot(ring[pr + 1][0] - ring[pr][0], ring[pr + 1][1] - ring[pr][1]);
          if (perimeter > 0 && 2 * area / perimeter < 0.012) return;
        }
        var lods = [hasBlockPieces ? decimateRing(ring, 0.003) : ring, decimateRing(ring, LOD_EPS[1]), decimateRing(ring, LOD_EPS[2])];
        for (var l = 0; l < 3; l++) addRingToPath(paths[l], lods[l]);
        rings.push({ outer: ringIdx === 0, lods: lods });
        if (ringIdx === 0 && area > bestArea) {
          bestArea = area;
          label = ringCentroid(ring);
        }
      });
    });
    return rings.length ? { paths: paths, rings: rings, label: label, exact: !!exact } : null;
  }

  // ============================================================================
  // Stored borders of imported maps
  // Keeps the exact borders that came with an imported map and draws them while a district still holds the same shapes.
  // ============================================================================
  var importedBorders = null;
  var bordersAllExact = false;
  var bordersCheap = false;   // some district has no merged outline: borders then come from the picture at every zoom
  function setImportedBorders(raw) {
    importedBorders = raw && raw.d ? { raw: raw, geom: {} } : null;
    markAllBordersDirty();
  }
  function fnv32(str) {
    var h = 2166136261;
    for (var i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); }
    return h >>> 0;
  }
  function districtSignature(list) {
    var sum = 0, xr = 0;
    for (var i = 0; i < list.length; i++) {
      var s = list[i], h = fnv32(s._signature || (s.county + '|' + s.precinct));
      sum = (sum + h) >>> 0;
      xr = (xr ^ h) >>> 0;
    }
    return list.length + '.' + sum + '.' + xr;
  }
  function decodeBorderLines(encoded) {
    return encoded.map(function(flat) {
      var line = [], x = flat[0], y = flat[1];
      line.push([x / 1000, y / 1000]);
      for (var i = 2; i + 1 < flat.length; i += 2) { x += flat[i]; y += flat[i + 1]; line.push([x / 1000, y / 1000]); }
      return line;
    });
  }
  function storedBorderLines(k) {
    var entry = importedBorders && importedBorders.raw.d[k];
    if (!entry) return null;
    if (!Object.prototype.hasOwnProperty.call(importedBorders.geom, k)) {
      importedBorders.geom[k] = decodeBorderLines(entry.l).map(function(line) {
        return [line, decimateRing(line, LOD_EPS[1]), decimateRing(line, LOD_EPS[2])];
      });
    }
    return importedBorders.geom[k];
  }
  function isHairlinePiece(s) {
    if (!s._atoms) return false;
    var area = 0, perimeter = 0;
    for (var r = 0; r < s.rings.length; r++) {
      var ring = s.rings[r];
      area += ringArea(ring);
      for (var i = 0; i + 1 < ring.length; i++) perimeter += Math.hypot(ring[i + 1][0] - ring[i][0], ring[i + 1][1] - ring[i][1]);
    }
    return area < 0.05 && perimeter > 0 && 2 * area / perimeter < 0.012;
  }
  function storedDistrictGeom(k, list, entry) {
    var paths = [new Path2D(), new Path2D(), new Path2D()];
    for (var i = 0; i < list.length; i++) {
      var s = list[i];
      s.drawSelf = false;
      if (isHairlinePiece(s)) continue;
      for (var l = 0; l < 3; l++) paths[l].addPath(orientedShapePath(s, l));
    }
    return { paths: paths, rings: [], label: entry.c ? { x: entry.c[0] / 1000, y: entry.c[1] / 1000 } : null,
             lines: k === null ? null : storedBorderLines(k), exact: true };
  }
  var CHEAP_MIN_VERTICES = 250000;
  function pieceVertexCount(list) {
    var n = 0;
    for (var i = 0; i < list.length; i++) {
      if (!list[i]._atoms) continue;
      for (var r = 0; r < list[i].rings.length; r++) n += list[i].rings[r].length;
      if (n > CHEAP_MIN_VERTICES) return n;
    }
    return n;
  }
  function cheapDistrictGeom(list) {
    var geom = storedDistrictGeom(null, list, { c: null });
    var big = null;
    for (var i = 0; i < list.length; i++) if (list[i].rings.length && (!big || list[i].bboxArea > big.bboxArea)) big = list[i];
    geom.label = big ? shapeCenter(big) : null;
    geom.lines = null;
    geom.exact = false;
    geom.cheap = true;
    return geom;
  }
  function encodeBorderLines(lines) {
    function thin(line, tol) {
      var n = line.length;
      if (n < 4) return line;
      var keep = new Uint8Array(n), stack = [[0, n - 1]];
      keep[0] = keep[n - 1] = 1;
      while (stack.length) {
        var seg = stack.pop(), a = line[seg[0]], b = line[seg[1]], far = -1, farD = tol;
        var dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy);
        for (var i = seg[0] + 1; i < seg[1]; i++) {
          var d = len > 0 ? Math.abs((line[i][0] - a[0]) * dy - (line[i][1] - a[1]) * dx) / len : Math.hypot(line[i][0] - a[0], line[i][1] - a[1]);
          if (d > farD) { farD = d; far = i; }
        }
        if (far > 0) { keep[far] = 1; stack.push([seg[0], far], [far, seg[1]]); }
      }
      var out = [];
      for (var j = 0; j < n; j++) if (keep[j]) out.push(line[j]);
      return out;
    }
    return lines.map(function(line) {
      var pts = thin(line, 0.005), flat = [], px = 0, py = 0;
      for (var i = 0; i < pts.length; i++) {
        var x = Math.round(pts[i][0] * 1000), y = Math.round(pts[i][1] * 1000);
        if (i === 0) flat.push(x, y); else flat.push(x - px, y - py);
        px = x; py = y;
      }
      return flat;
    }).filter(function(flat) { return flat.length >= 4; });
  }
  function landTester(unitShapes) {
    var CELL = 2, index = {}, big = [];
    unitShapes.forEach(function(s) {
      var b = s.bbox, cx0 = Math.floor(b[0] / CELL), cx1 = Math.floor(b[2] / CELL), cy0 = Math.floor(b[1] / CELL), cy1 = Math.floor(b[3] / CELL);
      if ((cx1 - cx0 + 1) * (cy1 - cy0 + 1) > 64) { big.push(s); return; }
      for (var x = cx0; x <= cx1; x++) for (var y = cy0; y <= cy1; y++) (index[x * 100000 + y] = index[x * 100000 + y] || []).push(s);
    });
    function insideShape(s, x, y) {
      var b = s.bbox;
      if (x < b[0] || x > b[2] || y < b[1] || y > b[3]) return false;
      var inside = false;
      for (var r = 0; r < s.rings.length; r++) if (pointInRing(x, y, s.rings[r])) inside = !inside;
      return inside;
    }
    return function onLand(x, y) {
      var list = index[Math.floor(x / CELL) * 100000 + Math.floor(y / CELL)];
      if (list) for (var i = 0; i < list.length; i++) if (insideShape(list[i], x, y)) return true;
      for (var j = 0; j < big.length; j++) if (insideShape(big[j], x, y)) return true;
      return false;
    };
  }
  function borderLinesOnLand(polygons, onLand) {
    var lines = [], off = 0.01;
    polygons.forEach(function(poly) {
      poly.forEach(function(ring) {
        var run = null, kept = 0, total = ring.length - 1;
        for (var i = 0; i < total; i++) {
          var a = ring[i], b = ring[i + 1], mx = (a[0] + b[0]) / 2, my = (a[1] + b[1]) / 2;
          var dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy) || 1, nx = -dy / len * off, ny = dx / len * off;
          var land = onLand(mx + nx, my + ny) || onLand(mx - nx, my - ny);
          if (land) {
            kept++;
            if (!run) run = [a];
            run.push(b);
          } else if (run) { lines.push(run); run = null; }
        }
        if (run) lines.push(run);
      });
    });
    return lines;
  }

  function computeDistrictBorders() {
    borderCache = null;
    if (typeof polygonClipping === 'undefined') {
      districtBorderSegments = [];
      districtFillPaths = {};
      districtFillLod = [districtFillPaths, {}, {}];
      districtBorderLod = [districtBorderSegments, [], []];
      districtLabelPoints = {};
      return;
    }
    if (!anyBordersDirty) return;
    var rebuildAll = allBordersDirty;
    var dirty = dirtyDistricts;
    dirtyDistricts = {};
    anyBordersDirty = false;
    allBordersDirty = false;
    if (rebuildAll) districtGeomCache = {};

    unassignedPoints = [];
    var byDistrict = {};
    var unitDone = new Set();
    overlayPieces = [];
    var pieceMode = mapView.pieces && !mapView.borders;
    for (var i = 0; i < shapes.length; i++) {
      var s = shapes[i];
      if (s.districtId === null) {
        if (s.rings.length) unassignedPoints.push(shapeCenter(s));
        continue;
      }
      if (BORDERS_BY_UNIT && !pieceMode && s._atoms && s._parent && s._parent.districtId !== null && s._parent.districtId !== undefined) {
        var unit = s._parent;
        if (unit._bigUnit === undefined) {
          var biggestRing = 0;
          for (var ur = 0; ur < unit.rings.length; ur++) biggestRing = Math.max(biggestRing, ringArea(unit.rings[ur]));
          unit._bigUnit = biggestRing >= MIN_RING_AREA;
        }
        if (unit._bigUnit) {
          if (!unitDone.has(unit)) {
            unitDone.add(unit);
            (byDistrict[unit.districtId] = byDistrict[unit.districtId] || []).push(unit);
          }
          s.drawSelf = false;
          if (s.districtId !== unit.districtId) overlayPieces.push(s);
          continue;
        }
      }
      (byDistrict[s.districtId] = byDistrict[s.districtId] || []).push(s);
    }
    Object.keys(districtGeomCache).forEach(function(k) {
      if (!byDistrict[k]) delete districtGeomCache[k];
    });
    Object.keys(byDistrict).forEach(function(k) {
      if (!rebuildAll && !dirty[k] && Object.prototype.hasOwnProperty.call(districtGeomCache, k)) return;
      var stored = !BORDERS_BY_UNIT && importedBorders && importedBorders.raw.d[k];
      if (stored && stored.s === districtSignature(byDistrict[k])) {
        districtGeomCache[k] = storedDistrictGeom(k, byDistrict[k], stored);
        return;
      }
      if (pieceMode || (!BORDERS_BY_UNIT && pieceVertexCount(byDistrict[k]) > CHEAP_MIN_VERTICES)) {
        districtGeomCache[k] = cheapDistrictGeom(byDistrict[k]);
        return;
      }
      districtGeomCache[k] = buildDistrictGeom(k, byDistrict[k]);
    });
    bordersCheap = Object.keys(districtGeomCache).some(function(k) { return districtGeomCache[k] && districtGeomCache[k].cheap; });
    bordersAllExact = Object.keys(districtGeomCache).length > 0 && Object.keys(districtGeomCache).every(function(k) { return !districtGeomCache[k] || districtGeomCache[k].lines; });

    districtBorderSegments = [];
    districtFillPaths = {};
    districtFillLod = [districtFillPaths, {}, {}];
    districtBorderLod = [districtBorderSegments, [], []];
    districtExactLod = [[], [], []];
    districtLabelPoints = {};
    Object.keys(districtGeomCache).forEach(function(k) {
      var g = districtGeomCache[k];
      if (!g) return;
      for (var l = 0; l < 3; l++) districtFillLod[l][k] = g.paths[l];
      if (g.label) districtLabelPoints[k] = g.label;
      if (g.lines) {
        g.lines.forEach(function(line) {
          for (var l = 0; l < 3; l++) {
            var lr = line[l];
            for (var p = 0; p < lr.length - 1; p++) { districtBorderLod[l].push([lr[p], lr[p + 1]]); districtExactLod[l].push([lr[p], lr[p + 1]]); }
          }
        });
        return;
      }
      g.rings.forEach(function(r) {
        if (!r.outer && !holeHoldsUnassignedShape(r.lods[0])) return;
        for (var l = 0; l < 3; l++) {
          var lr = r.lods[l];
          for (var p = 0; p < lr.length - 1; p++) districtBorderLod[l].push([lr[p], lr[p + 1]]);
        }
      });
    });
  }
  var dpr = Math.max(1, window.devicePixelRatio || 1);

  var shotMinBorderPx = 0;   // while a screenshot is drawn: units smaller than this many device pixels (both ways) get no outline
  var shotBusy = false;   // a screenshot is being rendered on a canvas of its own: the on-screen canvas must not be resized meanwhile
  // ============================================================================
  // Canvas, hover and view
  // Sizes the canvas, outlines the hovered shape and fits the map to the window.
  // ============================================================================
  function resizeCanvas() {
    if (shotBusy) return;
    var rect = canvas.getBoundingClientRect();
    canvas.width = Math.max(1, Math.round(rect.width * dpr));
    canvas.height = Math.max(1, Math.round(rect.height * dpr));
    hoverCanvas.width = canvas.width;
    hoverCanvas.height = canvas.height;
    drawHoverOutline();
  }

  var hoverCanvas = document.getElementById('hover-overlay');
  var hoverCtx = hoverCanvas.getContext('2d');
  var hoverShape = null;
  var brushRadius = 0, brushCursor = null;   // radius in screen pixels; 0 = single-shape tool
  function brushActive() { return brushRadius > 0 && (activeTool === 'paint' || activeTool === 'eraser') && !(paintBy === 'block' && !(editor && editor.opened)); }
  function setHoverShape(s) {
    if (s === hoverShape) return;
    hoverShape = s;
    drawHoverOutline();
  }
  function countyOutlineFor(county) {
    if (countyOutlineCache[county] !== undefined) return countyOutlineCache[county] || null;
    var list = shapesByCounty[county];
    if (!list || !countyRecordPaths.length) return null;   // not loaded yet: not cached, so it is retried
    var votes = [], sampled = 0, step = Math.max(1, Math.floor(list.length / 40)), i, j, k;
    for (j = 0; j < countyRecordPaths.length; j++) votes.push(0);
    hoverCtx.setTransform(1, 0, 0, 1, 0, 0);
    for (i = 0; i < list.length; i += step) {
      var ring = list[i].rings[0];
      if (!ring || !ring.length) continue;
      var cx = 0, cy = 0;
      for (k = 0; k < ring.length; k++) { cx += ring[k][0]; cy += ring[k][1]; }
      var px = (ring[0][0] + cx / ring.length) / 2, py = (ring[0][1] + cy / ring.length) / 2;
      sampled++;
      for (j = 0; j < countyRecordPaths.length; j++) {
        if (hoverCtx.isPointInPath(countyRecordPaths[j], px, py, 'evenodd')) votes[j]++;
      }
    }
    var best = -1, bestVotes = 0;
    for (j = 0; j < votes.length; j++) if (votes[j] > bestVotes) { bestVotes = votes[j]; best = j; }
    countyOutlineCache[county] = best >= 0 && bestVotes > sampled / 2 ? countyRecordPaths[best] : false;
    return countyOutlineCache[county] || null;
  }
  function despikeRing(ring, maxLen) {
    var pts = ring.slice(0, ring[0][0] === ring[ring.length - 1][0] && ring[0][1] === ring[ring.length - 1][1] ? -1 : ring.length);
    for (var pass = 0; pass < 6 && pts.length > 4; pass++) {
      var kept = [], changed = false;
      for (var i = 0; i < pts.length; i++) {
        var a = kept.length ? kept[kept.length - 1] : pts[pts.length - 1], b = pts[i], c = pts[(i + 1) % pts.length];
        var ax = a[0] - b[0], ay = a[1] - b[1], cx = c[0] - b[0], cy = c[1] - b[1];
        var la = Math.hypot(ax, ay), lc = Math.hypot(cx, cy);
        if (la > 0 && lc > 0 && Math.min(la, lc) < maxLen && (ax * cx + ay * cy) / (la * lc) > 0.966) { changed = true; continue; }
        kept.push(b);
      }
      if (!changed || kept.length < 4) break;
      pts = kept;
    }
    pts.push(pts[0]);
    return pts;
  }
  function hoverOutlinePath(s, lod, scale) {
    if (!s._atoms) return displayPath(s, lod, scale);
    var rings = s.displayRings || s.rings;
    var bucket = scale > 0 ? Math.pow(2, Math.floor(Math.log2(scale))) : 1;
    var c = s._hoverPath;
    if (c && c.rings === rings && c.lod === lod && c.bucket === bucket) return c.path;
    var path = new Path2D();
    var minWidth = 2 / bucket;
    for (var r = 0; r < rings.length; r++) {
      var use = lod ? decimateRing(rings[r], LOD_EPS[lod]) : rings[r];
      if (use.length < 4) continue;
      var perim = 0;
      for (var q = 0; q < use.length - 1; q++) perim += Math.hypot(use[q + 1][0] - use[q][0], use[q + 1][1] - use[q][1]);
      if (perim > 0 && 2 * ringArea(use) / perim < minWidth) continue;
      addRingToPath(path, despikeRing(use, 8 / bucket));
    }
    s._hoverPath = { rings: rings, lod: lod, bucket: bucket, path: path };
    return path;
  }
  function drawHoverOutline() {
    hoverCtx.setTransform(1, 0, 0, 1, 0, 0);
    hoverCtx.clearRect(0, 0, hoverCanvas.width, hoverCanvas.height);
    if (brushActive()) {
      if (!brushCursor) return;
      var bRel = base.w / view.w, bCss = baseScale * bRel, bTotal = dpr * bCss;
      var bLod = lodForScale(bCss);
      var bShapes = shapesUnderBrush(brushCursor.x, brushCursor.y);
      var bPaths = bShapes.map(function(x) { return shapePath(x, bLod); });
      hoverCtx.setTransform(bTotal, 0, 0, bTotal, dpr * offX - view.x * bTotal, dpr * offY - view.y * bTotal);
      hoverCtx.lineJoin = 'round';
      hoverCtx.strokeStyle = '#ffffff';
      hoverCtx.lineWidth = 3.5 / bCss;
      bPaths.forEach(function(p) { hoverCtx.stroke(p); });
      hoverCtx.strokeStyle = '#000000';
      hoverCtx.lineWidth = 1.5 / bCss;
      bPaths.forEach(function(p) { hoverCtx.stroke(p); });
      var brect = canvasRect();
      hoverCtx.setTransform(1, 0, 0, 1, 0, 0);
      hoverCtx.beginPath();
      hoverCtx.arc((brushCursor.x - brect.left) * dpr, (brushCursor.y - brect.top) * dpr, brushRadius * dpr, 0, Math.PI * 2);
      hoverCtx.strokeStyle = 'rgba(255, 255, 255, 0.8)';
      hoverCtx.lineWidth = 1 * dpr;
      hoverCtx.stroke();
      return;
    }
    if (!hoverShape || activeTool === 'cursor') return;
    var relScale = base.w / view.w;
    var total = dpr * baseScale * relScale;
    var cssScale = baseScale * relScale;
    var p = null;
    if (paintBy === 'county' && (activeTool === 'paint' || activeTool === 'eraser')) p = countyOutlineFor(hoverShape.county);
    else if (paintBy === 'city' && hoverShape.city && (activeTool === 'paint' || activeTool === 'eraser')) p = cityPathByName[hoverShape.city] || null;
    if (!p) p = hoverOutlinePath(hoverShape, lodForScale(cssScale), cssScale);
    hoverCtx.setTransform(total, 0, 0, total, dpr * offX - view.x * total, dpr * offY - view.y * total);
    hoverCtx.lineJoin = 'round';
    hoverCtx.strokeStyle = '#ffffff';
    hoverCtx.lineWidth = 3.5 / cssScale;
    hoverCtx.stroke(p);
    hoverCtx.strokeStyle = '#000000';
    hoverCtx.lineWidth = 1.5 / cssScale;
    hoverCtx.stroke(p);
  }

  var baseScale = 1, offX = 0, offY = 0;
  function computeFit() {
    if (shotBusy) return;
    canvasRectCache = null;   // the canvas may have moved or changed size
    var rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    baseScale = Math.min(rect.width / base.w, rect.height / base.h);
    offX = (rect.width - base.w * baseScale) / 2;
    offY = (rect.height - base.h * baseScale) / 2;
  }
  var stageEl = document.getElementById('stage');
  if (window.ResizeObserver) {
    new ResizeObserver(function() { resizeCanvas(); computeFit(); draw(); }).observe(stageEl);
  } else {
    window.addEventListener('resize', function() { resizeCanvas(); computeFit(); draw(); });
  }

  // The canvas's place on the page, read once per frame: a drag stroke converts many points per event, and reading it
  // after the info panel has changed text would make the browser lay the page out again each time.
  var canvasRectCache = null, canvasRectFor = null;
  function canvasRect() {
    if (canvasRectCache && canvasRectFor === canvas) return canvasRectCache;
    canvasRectCache = canvas.getBoundingClientRect();
    canvasRectFor = canvas;
    requestAnimationFrame(function() { canvasRectCache = null; });
    return canvasRectCache;
  }
  function screenToWorld(clientX, clientY) {
    var rect = canvasRect();
    var relScale = base.w / view.w;
    var cssScale = baseScale * relScale;
    return {
      x: view.x + (clientX - rect.left - offX) / cssScale,
      y: view.y + (clientY - rect.top - offY) / cssScale,
    };
  }

  var BASEMAP_TILEJSON = 'https://tiles.openfreemap.org/planet';
  var placeLabelsOn = true;
  var placeLabelsBehind = true;
  var basemapOn = true;
  var shapeAlpha = 0.8;
  var geoProj = null;
  var basemapTemplate = null;
  var basemapMaxZoom = 14;
  var basemapMetaState = 'idle';
  var basemapDrawn = [];
  var basemapZc = 0;
  var basemapBusy = false;
  var tileCache = {};
  var tileQueue = [];
  var tilesInFlight = 0;
  var tileClock = 0;
  var TILE_MAX_INFLIGHT = 6;
  var TILE_CACHE_MAX = 400;

  var BM = {
    bg: '#1c1c1c', water: '#000000', park: '#242424', boundary: '#7a7a7a', rail: '#555555',
    landcover: { wood: '#212121', forest: '#212121', grass: '#232323', farmland: '#1e1e1e', wetland: '#202020', sand: '#222222', rock: '#262626', ice: '#2a2a2a' },
    landuse: { residential: '#1f1f1f', suburb: '#1f1f1f', commercial: '#252525', retail: '#252525', industrial: '#292929', cemetery: '#222222', hospital: '#262626', school: '#242424', university: '#242424', stadium: '#242424', pitch: '#222222', playground: '#222222', railway: '#262626', military: '#272727' },
  };
  var FILL_LAYERS = ['landcover', 'landuse', 'park', 'water'];
  var ROAD_ORDER = ['minor', 'tertiary', 'secondary', 'primary', 'trunk', 'motorway'];
  var BUSY_ROADS = { minor: true, tertiary: true, secondary: true, primary: true, trunk: true, motorway: true };   // the basemap is cheap (a few ms), so no class vanishes while moving
  var ROAD_STYLE = {
    minor: { w: 1.2, fill: '#444444', casing: null, minZc: 13 },
    tertiary: { w: 1.5, fill: '#4f4f4f', casing: null, minZc: 11 },
    secondary: { w: 1.9, fill: '#5c5c5c', casing: null, minZc: 9 },
    primary: { w: 2.3, fill: '#686868', casing: null, minZc: 0 },
    trunk: { w: 2.7, fill: '#737373', casing: null, minZc: 0 },
    motorway: { w: 3.0, fill: '#808080', casing: null, minZc: 0 },
  };
  var PLACE_STYLE = {
    country: { size: 15, weight: '600', color: '#bbbbbb', pri: 0, minZc: 0, upper: true },
    city: { size: 14, weight: '600', color: '#f5f5f5', pri: 10, minZc: 0 },
    town: { size: 12, weight: '500', color: '#e6e6e6', pri: 30, minZc: 9 },
    village: { size: 10.5, weight: '400', color: '#d4d4d4', pri: 40, minZc: 11 },
    suburb: { size: 10, weight: '400', color: '#c2c2c2', pri: 50, minZc: 12.5 },
    hamlet: { size: 9.5, weight: '400', color: '#c2c2c2', pri: 55, minZc: 12.5 },
    neighbourhood: { size: 9, weight: '400', color: '#adadad', pri: 60, minZc: 14 },
    quarter: { size: 9, weight: '400', color: '#adadad', pri: 60, minZc: 14 },
    island: { size: 10, weight: '400', color: '#c2c2c2', pri: 45, minZc: 9 },
  };
  var WATER_LABEL_STYLE = { size: 11, weight: '400', color: '#8a8a8a', pri: 70, minZc: 8, italic: true };

  // ============================================================================
  // Basemap
  // Loads vector tiles and draws the roads, water and labels under the map.
  // ============================================================================
  function makeProjection(p) {
    var D = Math.PI / 180;
    var phi1 = p.lat1 * D, phi2 = p.lat2 * D, phi0 = p.lat0 * D, lam0 = p.lon0 * D;
    var n = (Math.sin(phi1) + Math.sin(phi2)) / 2;
    var C = Math.cos(phi1) * Math.cos(phi1) + 2 * n * Math.sin(phi1);
    var rho0 = Math.sqrt(C - 2 * n * Math.sin(phi0)) / n;
    return {
      fwd: function(lon, lat) {
        var rho = Math.sqrt(C - 2 * n * Math.sin(lat * D)) / n;
        var dl = lon - p.lon0; if (dl > 180) dl -= 360; else if (dl < -180) dl += 360;   // wrap across the 180th meridian (Alaska's western Aleutians come as lon > 0)
        var th = n * dl * D;
        return [(rho * Math.sin(th) - p.xmin) * p.scale, (p.ymax - (rho0 - rho * Math.cos(th))) * p.scale];
      },
      inv: function(X, Y) {
        var x = X / p.scale + p.xmin, y = p.ymax - Y / p.scale;
        var dy = rho0 - y, rho = Math.sqrt(x * x + dy * dy);
        var th = Math.atan2(x, dy);
        var s = (C - rho * rho * n * n) / (2 * n);
        return [(lam0 + th / n) / D, Math.asin(Math.max(-1, Math.min(1, s))) / D];
      },
    };
  }

  function tileLonLat(z, x, y, fx, fy) {
    var n = Math.pow(2, z);
    return [(x + fx) / n * 360 - 180, Math.atan(Math.sinh(Math.PI * (1 - 2 * (y + fy) / n))) * 180 / Math.PI];
  }
  function lonLatToTile(lon, lat, z) {
    var n = Math.pow(2, z);
    var r = Math.max(-85.05, Math.min(85.05, lat)) * Math.PI / 180;
    return [(lon + 180) / 360 * n, (1 - Math.log(Math.tan(r) + 1 / Math.cos(r)) / Math.PI) / 2 * n];
  }

  function decodeMvt(buffer) {
    var u8 = new Uint8Array(buffer), dv = new DataView(buffer), pos = 0, td = new TextDecoder();
    function varint() {
      var r = 0, m = 1, b;
      do { b = u8[pos++]; r += (b & 0x7f) * m; m *= 128; } while (b & 0x80);
      return r;
    }
    function skip(w) {
      if (w === 0) varint();
      else if (w === 1) pos += 8;
      else if (w === 2) pos += varint();
      else if (w === 5) pos += 4;
      else throw new Error('bad wire type');
    }
    function readString(len) { var s = td.decode(u8.subarray(pos, pos + len)); pos += len; return s; }
    function readValue(end) {
      var v = null;
      while (pos < end) {
        var tag = varint(), fn = tag >> 3, w = tag & 7;
        if (fn === 1) { var n = varint(); v = readString(n); }
        else if (fn === 2) { v = dv.getFloat32(pos, true); pos += 4; }
        else if (fn === 3) { v = dv.getFloat64(pos, true); pos += 8; }
        else if (fn === 4 || fn === 5) v = varint();
        else if (fn === 6) { var z = varint(); v = (z % 2) ? -(z + 1) / 2 : z / 2; }
        else if (fn === 7) v = varint() !== 0;
        else skip(w);
      }
      return v;
    }
    function readFeature(start, end) {
      pos = start;
      var f = { type: 0, tags: [], geom: [] };
      while (pos < end) {
        var tag = varint(), fn = tag >> 3, w = tag & 7;
        if (fn === 2 && w === 2) { var e = varint() + pos; while (pos < e) f.tags.push(varint()); }
        else if (fn === 3) f.type = varint();
        else if (fn === 4 && w === 2) { var e2 = varint() + pos; while (pos < e2) f.geom.push(varint()); }
        else skip(w);
      }
      return f;
    }
    function readLayer(end) {
      var layer = { name: '', extent: 4096, features: [] }, keys = [], values = [], ranges = [];
      while (pos < end) {
        var tag = varint(), fn = tag >> 3, w = tag & 7;
        if (fn === 1) { var n1 = varint(); layer.name = readString(n1); }
        else if (fn === 2) { var n2 = varint(); ranges.push([pos, pos + n2]); pos += n2; }
        else if (fn === 3) { var n3 = varint(); keys.push(readString(n3)); }
        else if (fn === 4) { var n4 = varint(); values.push(readValue(pos + n4)); }
        else if (fn === 5) layer.extent = varint();
        else skip(w);
      }
      ranges.forEach(function(r) {
        var f = readFeature(r[0], r[1]);
        f.props = {};
        for (var i = 0; i + 1 < f.tags.length; i += 2) f.props[keys[f.tags[i]]] = values[f.tags[i + 1]];
        layer.features.push(f);
      });
      pos = end;
      return layer;
    }
    var layers = {};
    while (pos < u8.length) {
      var tag = varint(), fn = tag >> 3, w = tag & 7;
      if (fn === 3 && w === 2) { var len = varint(); var L = readLayer(pos + len); layers[L.name] = L; }
      else skip(w);
    }
    return layers;
  }

  var scratchPath = new Path2D();
  function buildTile(t, layers) {
    t.fills = {};
    t.roads = {};
    t.waterways = null;
    t.rail = null;
    t.boundary = null;
    t.labels = [];
    if (!layers) return;
    function addGeom(path, f, ext) {
      var g = f.geom, i = 0, x = 0, y = 0, first = null, lx = 0, ly = 0;
      while (i < g.length) {
        var cmd = g[i++], id = cmd & 7, count = cmd >> 3;
        if (id === 7) { path.closePath(); continue; }
        for (var k = 0; k < count; k++) {
          var dx = g[i++], dy = g[i++];
          x += (dx >>> 1) ^ -(dx & 1);
          y += (dy >>> 1) ^ -(dy & 1);
          if (id === 2 && k > 0 && k < count - 1 && Math.abs(x - lx) + Math.abs(y - ly) < 3) continue;
          lx = x;
          ly = y;
          var ll = tileLonLat(t.z, t.x, t.y, x / ext, y / ext);
          var p = geoProj.fwd(ll[0], ll[1]);
          if (!first) first = p;
          if (id === 1) path.moveTo(p[0], p[1]); else path.lineTo(p[0], p[1]);
        }
      }
      return first;
    }
    function each(name, fn) {
      var L = layers[name];
      if (L) L.features.forEach(function(f) { fn(f, L.extent); });
    }
    function fillPath(layer, color) {
      var m = t.fills[layer] || (t.fills[layer] = {});
      return m[color] || (m[color] = new Path2D());
    }
    each('landcover', function(f, ext) {
      var c = BM.landcover[f.props.class];
      if (c && f.type === 3) addGeom(fillPath('landcover', c), f, ext);
    });
    each('landuse', function(f, ext) {
      var c = BM.landuse[f.props.class];
      if (c && f.type === 3) addGeom(fillPath('landuse', c), f, ext);
    });
    each('park', function(f, ext) {
      if (f.type === 3) addGeom(fillPath('park', BM.park), f, ext);
    });
    each('water', function(f, ext) {
      if (f.type === 3 && f.props.class !== 'swimming_pool') addGeom(fillPath('water', BM.water), f, ext);
    });
    each('waterway', function(f, ext) {
      var c = f.props.class;
      if (f.type === 2 && (c === 'river' || c === 'canal' || c === 'stream')) addGeom(t.waterways || (t.waterways = new Path2D()), f, ext);
    });
    each('transportation', function(f, ext) {
      if (f.type !== 2) return;
      var c = f.props.class;
      if (c === 'rail') { addGeom(t.rail || (t.rail = new Path2D()), f, ext); return; }
      if (ROAD_STYLE[c]) addGeom(t.roads[c] || (t.roads[c] = new Path2D()), f, ext);
    });
    each('boundary', function(f, ext) {
      if (f.type === 2 && f.props.admin_level <= 4 && !f.props.maritime) addGeom(t.boundary || (t.boundary = new Path2D()), f, ext);
    });
    each('place', function(f, ext) {
      if (f.type !== 1 || !f.props.name || !PLACE_STYLE[f.props.class]) return;
      var p = addGeom(scratchPath, f, ext);
      if (p) t.labels.push({ text: f.props.name, x: p[0], y: p[1], style: PLACE_STYLE[f.props.class], rank: f.props.rank || 0 });
    });
    each('water_name', function(f, ext) {
      if (f.type !== 1 || !f.props.name) return;
      var p = addGeom(scratchPath, f, ext);
      if (p) t.labels.push({ text: f.props.name, x: p[0], y: p[1], style: WATER_LABEL_STYLE, rank: 0 });
    });
  }

  function loadBasemapMeta() {
    if (basemapMetaState === 'loading' || basemapMetaState === 'ready') return;
    basemapMetaState = 'loading';
    fetch(BASEMAP_TILEJSON)
      .then(function(r) { return r.json(); })
      .then(function(tj) {
        basemapTemplate = tj.tiles && tj.tiles[0];
        basemapMaxZoom = tj.maxzoom || 14;
        basemapMetaState = basemapTemplate ? 'ready' : 'failed';
        updateBasemapHint();
        paintPending = true;
        queueFrame();
      })
      .catch(function() { basemapMetaState = 'failed'; updateBasemapHint(); });
  }

  function fetchTileBytes(url) {
    return fetch(url).then(function(r) {
      if (r.status === 404 || r.status === 204) return null;
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.arrayBuffer();
    }).then(function(buf) {
      if (!buf) return null;
      var u = new Uint8Array(buf);
      if (u.length > 2 && u[0] === 0x1f && u[1] === 0x8b && typeof DecompressionStream !== 'undefined') {
        return new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
      }
      return buf;
    });
  }

  function requestTile(z, x, y) {
    var k = z + '/' + x + '/' + y, t = tileCache[k];
    if (t) { t.used = ++tileClock; return t; }
    t = { key: k, z: z, x: x, y: y, status: 'queued', used: ++tileClock };
    tileCache[k] = t;
    tileQueue.push(t);
    return t;
  }

  function trimTileCache() {
    var keys = Object.keys(tileCache);
    if (keys.length <= TILE_CACHE_MAX) return;
    keys.sort(function(a, b) { return tileCache[a].used - tileCache[b].used; });
    for (var i = 0; i < keys.length - TILE_CACHE_MAX + 80; i++) {
      var st = tileCache[keys[i]].status;
      if (st !== 'loading' && st !== 'fetched') delete tileCache[keys[i]];
    }
  }

  function pumpTiles() {
    while (tilesInFlight < TILE_MAX_INFLIGHT && tileQueue.length) {
      var t = tileQueue.pop();
      if (t.status !== 'queued') continue;
      if (t.used < tileClock - 60) { delete tileCache[t.key]; continue; }
      t.status = 'loading';
      tilesInFlight++;
      (function(t) {
        fetchTileBytes(basemapTemplate.replace('{z}', t.z).replace('{x}', t.x).replace('{y}', t.y))
          .then(function(buf) {
            t.buf = buf;
            t.status = 'fetched';
            buildQueue.push(t);
          })
          .catch(function(err) {
            t.status = 'error';
            if (window.console) console.warn('background map tile ' + t.key + ': ' + err.message);
          })
          .then(function() {
            tilesInFlight--;
            pumpTiles();
            scheduleBuild();
          });
      })(t);
    }
  }

  var buildQueue = [];
  var buildTimer = null;
  function scheduleBuild() {
    if (buildTimer !== null || !buildQueue.length) return;
    buildTimer = setTimeout(buildNext, performance.now() < basemapBusyUntil ? 60 : 0);
  }
  function buildNext() {
    buildTimer = null;
    var t = buildQueue.pop();
    if (!t) return;
    try {
      if (geoProj !== null && tileCache[t.key] === t) {
        buildTile(t, t.buf ? decodeMvt(t.buf) : null);
        t.status = 'ready';
      } else {
        t.status = 'error';
      }
    } catch (err) {
      t.status = 'error';
      if (window.console) console.warn('background map tile ' + t.key + ': ' + err.message);
    }
    t.buf = null;
    trimTileCache();
    paintPending = true;
    queueFrame();
    scheduleBuild();
  }

  var basemapBusyUntil = 0;
  var basemapIdleTimer = null;
  function markBasemapBusy() {
    if (!basemapOn) return;
    basemapBusyUntil = performance.now() + 160;
    if (basemapIdleTimer !== null) clearTimeout(basemapIdleTimer);
    basemapIdleTimer = setTimeout(function() {
      basemapIdleTimer = null;
      paintPending = true;
      queueFrame();
    }, 180);
  }

  function updateBasemapHint() {
    var el = document.getElementById('basemap-hint');
    if (!el) return;
    if (!geoProj) el.textContent = 'This map’s data has no projection info. Rebuild the data to enable the background map.';
    else if (basemapMetaState === 'failed') el.textContent = 'Could not reach the map tile server (needs an internet connection).';
    else el.textContent = '';
  }

  function wrapTileX(x, n) { return ((x % n) + n) % n; }

  function basemapTiles(cssScale, vx0, vx1, vy0, vy1) {
    var cx = (vx0 + vx1) / 2, cy = (vy0 + vy1) / 2;
    var c = geoProj.inv(cx, cy);
    var q = geoProj.fwd(c[0] + 0.05, c[1]);
    var pxPerDeg = Math.hypot(q[0] - cx, q[1] - cy) / 0.05 * cssScale;
    var zc = Math.log(360 * pxPerDeg / 256) / Math.LN2;
    var z = Math.max(2, Math.min(basemapMaxZoom, Math.round(zc - 0.58)));
    var list;
    for (;;) {
      var n = Math.pow(2, z), minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
      for (var i = 0; i <= 8; i++) {
        for (var j = 0; j <= 8; j++) {
          var ll = geoProj.inv(vx0 + (vx1 - vx0) * i / 8, vy0 + (vy1 - vy0) * j / 8);
          var tp = lonLatToTile(ll[0], ll[1], z);
          if (tp[0] < minX) minX = tp[0];
          if (tp[0] > maxX) maxX = tp[0];
          if (tp[1] < minY) minY = tp[1];
          if (tp[1] > maxY) maxY = tp[1];
        }
      }
      var x0 = Math.floor(minX), x1 = Math.floor(maxX);   // not clamped: west of the 180th meridian (Alaska's Aleutians) the columns run past the world's edge and wrap (see wrapTileX)
      var y0 = Math.max(0, Math.floor(minY)), y1 = Math.min(n - 1, Math.floor(maxY));
      if ((x1 - x0 + 1) * (y1 - y0 + 1) <= 40 || z <= 2) {
        list = [];
        for (var tx = x0; tx <= x1; tx++) for (var ty = y0; ty <= y1; ty++) list.push([tx, ty]);
        break;
      }
      z--;
    }
    return { zc: zc, z: z, list: list };
  }

  function tileOutline(z, x, y) {
    var p = new Path2D(), N = 6, first = true;
    function add(fx, fy) {
      var ll = tileLonLat(z, x, y, fx, fy), w = geoProj.fwd(ll[0], ll[1]);
      if (first) { p.moveTo(w[0], w[1]); first = false; } else p.lineTo(w[0], w[1]);
    }
    var i;
    for (i = 0; i <= N; i++) add(i / N, 0);
    for (i = 1; i <= N; i++) add(1, i / N);
    for (i = N - 1; i >= 0; i--) add(i / N, 1);
    for (i = N - 1; i > 0; i--) add(0, i / N);
    p.closePath();
    return p;
  }

  function ancestorTile(z, x, y) {
    for (var dz = 1; dz <= 6 && z - dz >= 0; dz++) {
      var a = tileCache[(z - dz) + '/' + (x >> dz) + '/' + (y >> dz)];
      if (a && a.status === 'ready') return a;
    }
    return null;
  }

  function drawBasemap(cssScale, vx0, vx1, vy0, vy1) {
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = BM.bg;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.restore();
    basemapDrawn = [];
    if (basemapMetaState === 'idle' || basemapMetaState === 'failed') loadBasemapMeta();
    if (basemapMetaState !== 'ready') return;
    var v = basemapTiles(cssScale, vx0, vx1, vy0, vy1);
    var zc = v.zc;
    basemapZc = zc;
    var drawn = [];
    if (v.list.length) {
      var rx0 = Infinity, rx1 = -Infinity, ry0 = Infinity, ry1 = -Infinity, rn = Math.pow(2, v.z);
      v.list.forEach(function(xy) {
        if (xy[0] < rx0) rx0 = xy[0];
        if (xy[0] > rx1) rx1 = xy[0];
        if (xy[1] < ry0) ry0 = xy[1];
        if (xy[1] > ry1) ry1 = xy[1];
      });
      for (var ptx = rx0 - 1; ptx <= rx1 + 1; ptx++) {
        for (var pty = ry0 - 1; pty <= ry1 + 1; pty++) {
          if (ptx >= rx0 && ptx <= rx1 && pty >= ry0 && pty <= ry1) continue;
          if (pty < 0 || pty >= rn) continue;
          requestTile(v.z, wrapTileX(ptx, rn), pty);
        }
      }
    }
    var seenCols = {};
    v.list.forEach(function(xy) {
      var wx = wrapTileX(xy[0], rn), dk = wx + '/' + xy[1];
      if (seenCols[dk]) return;
      seenCols[dk] = true;
      var t = requestTile(v.z, wx, xy[1]);
      if (t.status === 'ready') drawn.push({ t: t, clip: null });
      else {
        var a = ancestorTile(v.z, wx, xy[1]);
        if (a) drawn.push({ t: a, clip: tileOutline(v.z, wx, xy[1]) });
      }
    });
    pumpTiles();
    basemapDrawn = drawn;
    function each(fn) {
      for (var i = 0; i < drawn.length; i++) {
        var d = drawn[i];
        if (d.clip) { ctx.save(); ctx.clip(d.clip); fn(d.t); ctx.restore(); } else fn(d.t);
      }
    }
    var busy = performance.now() < basemapBusyUntil;
    basemapBusy = busy;
    if (BASEMAP_TILE_PICTURES && !shotBusy) {
      var totalNow = dpr * cssScale, moving = busy || performance.now() < motionUntil, renders = 0;
      for (var di = 0; di < drawn.length; di++) {
        var d = drawn[di];
        // While moving, at most 6 tiles are drawn anew per frame (the rest keep a stretched picture for a moment).
        var im = basemapTilePicture(d.t, zc, totalNow, moving, !moving || renders < 6);
        if (!im) continue;
        if (im.fresh) renders++;
        if (d.clip) { ctx.save(); ctx.clip(d.clip); }
        ctx.drawImage(im.cv, im.x0, im.y0, im.ww, im.hh);
        if (d.clip) ctx.restore();
      }
      basemapTrimPictures();
      return;
    }
    ctx.lineJoin = 'bevel';
    ctx.lineCap = 'butt';
    FILL_LAYERS.forEach(function(layer) {
      each(function(t) {
        var m = t.fills[layer];
        if (!m) return;
        for (var color in m) { ctx.fillStyle = color; ctx.fill(m[color]); }
      });
    });
    var k = Math.min(4, Math.max(0.35, Math.pow(1.45, zc - 11)));
    if (!busy) {
      ctx.strokeStyle = BM.water;
      ctx.lineWidth = Math.max(0.6, 1.1 * k) / cssScale;
      each(function(t) { if (t.waterways) ctx.stroke(t.waterways); });
    }
    ROAD_ORDER.forEach(function(cls) {
      var st = ROAD_STYLE[cls];
      if (zc < st.minZc || (busy && !BUSY_ROADS[cls])) return;
      var w = st.w * k;
      if (st.casing) {
        ctx.strokeStyle = st.casing;
        ctx.lineWidth = (w + (w > 2 ? 1.6 : 1)) / cssScale;
        each(function(t) { if (t.roads[cls]) ctx.stroke(t.roads[cls]); });
      }
      ctx.strokeStyle = st.fill;
      ctx.lineWidth = w / cssScale;
      each(function(t) { if (t.roads[cls]) ctx.stroke(t.roads[cls]); });
    });
    if (zc >= 10 && !busy) {
      ctx.strokeStyle = BM.rail;
      ctx.lineWidth = 0.8 / cssScale;
      ctx.setLineDash([4 / cssScale, 3 / cssScale]);
      each(function(t) { if (t.rail) ctx.stroke(t.rail); });
    }
    ctx.strokeStyle = BM.boundary;
    ctx.lineWidth = 1.1 / cssScale;
    ctx.setLineDash([5 / cssScale, 3 / cssScale]);
    each(function(t) { if (t.boundary) ctx.stroke(t.boundary); });
    ctx.setLineDash([]);
    ctx.lineJoin = 'miter';
  }

  // ---- background map tile pictures ----
  // Each tile is drawn once into a picture of its own (at the zoom it is seen at) and then only placed, a fast image
  // copy, on every frame. While zooming the pictures are stretched; once the map settles they are drawn afresh at the
  // new zoom, so at rest they look as the tiles drawn directly did. Screenshots still draw the tiles directly.
  var BASEMAP_TILE_PICTURES = true;
  var BASEMAP_PICTURES_MAX = 100;     // pictures kept (the least recently shown go first)
  var basemapPicTiles = new Set(), basemapPicClock = 0;
  function tilePolygon(z, x, y) {
    var pts = [], N = 6, i;
    function add(fx, fy) { var ll = tileLonLat(z, x, y, fx, fy); pts.push(geoProj.fwd(ll[0], ll[1])); }
    for (i = 0; i <= N; i++) add(i / N, 0);
    for (i = 1; i <= N; i++) add(1, i / N);
    for (i = N - 1; i >= 0; i--) add(i / N, 1);
    for (i = N - 1; i > 0; i--) add(0, i / N);
    return pts;
  }
  // One tile's streets, water and the rest, in the same order and styles as the direct drawing in drawBasemap().
  function drawTileContent(c, t, cssScale, zc) {
    c.lineJoin = 'bevel';
    c.lineCap = 'butt';
    FILL_LAYERS.forEach(function(layer) {
      var m = t.fills[layer];
      if (!m) return;
      for (var color in m) { c.fillStyle = color; c.fill(m[color]); }
    });
    var k = Math.min(4, Math.max(0.35, Math.pow(1.45, zc - 11)));
    if (t.waterways) { c.strokeStyle = BM.water; c.lineWidth = Math.max(0.6, 1.1 * k) / cssScale; c.stroke(t.waterways); }
    ROAD_ORDER.forEach(function(cls) {
      var st = ROAD_STYLE[cls], path = t.roads[cls];
      if (!path || zc < st.minZc) return;
      var w = st.w * k;
      if (st.casing) { c.strokeStyle = st.casing; c.lineWidth = (w + (w > 2 ? 1.6 : 1)) / cssScale; c.stroke(path); }
      c.strokeStyle = st.fill;
      c.lineWidth = w / cssScale;
      c.stroke(path);
    });
    if (zc >= 10 && t.rail) {
      c.strokeStyle = BM.rail;
      c.lineWidth = 0.8 / cssScale;
      c.setLineDash([4 / cssScale, 3 / cssScale]);
      c.stroke(t.rail);
    }
    if (t.boundary) {
      c.strokeStyle = BM.boundary;
      c.lineWidth = 1.1 / cssScale;
      c.setLineDash([5 / cssScale, 3 / cssScale]);
      c.stroke(t.boundary);
    }
    c.setLineDash([]);
  }
  function renderTilePicture(t, zc, total) {
    var poly = t.poly || (t.poly = tilePolygon(t.z, t.x, t.y)), i;
    var bx = t.pbox;
    if (!bx) {
      bx = t.pbox = [Infinity, Infinity, -Infinity, -Infinity];
      for (i = 0; i < poly.length; i++) {
        if (poly[i][0] < bx[0]) bx[0] = poly[i][0];
        if (poly[i][1] < bx[1]) bx[1] = poly[i][1];
        if (poly[i][0] > bx[2]) bx[2] = poly[i][0];
        if (poly[i][1] > bx[3]) bx[3] = poly[i][1];
      }
    }
    var S = total, pad = 2, MAX = 2048;
    var w = Math.ceil((bx[2] - bx[0]) * S) + 2 * pad, h = Math.ceil((bx[3] - bx[1]) * S) + 2 * pad;
    if (w > MAX || h > MAX) {   // a big parent tile shown while its children load: a coarser picture will do
      S *= (MAX - 2 * pad) / Math.max(w, h);
      w = Math.ceil((bx[2] - bx[0]) * S) + 2 * pad; h = Math.ceil((bx[3] - bx[1]) * S) + 2 * pad;
    }
    if (!(w >= 1 && h >= 1 && w <= MAX && h <= MAX)) return null;
    var cv = document.createElement('canvas');
    cv.width = w; cv.height = h;
    var c = cv.getContext('2d');
    var ox = bx[0] - pad / S, oy = bx[1] - pad / S;
    c.setTransform(S, 0, 0, S, -ox * S, -oy * S);
    // The tile's own outline, grown by 1.5 px so the pictures of neighbouring tiles overlap a little: no seam between them.
    var g = 1.5 / S, cx = (bx[0] + bx[2]) / 2, cy = (bx[1] + bx[3]) / 2, clip = new Path2D();
    for (i = 0; i < poly.length; i++) {
      var dx = poly[i][0] - cx, dy = poly[i][1] - cy, len = Math.hypot(dx, dy) || 1;
      var qx = poly[i][0] + dx / len * g, qy = poly[i][1] + dy / len * g;
      if (i) clip.lineTo(qx, qy); else clip.moveTo(qx, qy);
    }
    clip.closePath();
    c.clip(clip);
    drawTileContent(c, t, S / dpr, zc);
    return { cv: cv, total: total, zcKey: zc, x0: ox, y0: oy, ww: w / S, hh: h / S, used: 0, fresh: true };
  }
  // The tile's picture for this frame: kept when it matches the zoom (or, while moving, is within 2x of it), else drawn
  // anew (mayRender false: none is drawn now, so a stretched or missing one is used).
  function basemapTilePicture(t, zc, total, moving, mayRender) {
    var zcKey = Math.round(zc * 8) / 8, im = t.pic;
    if (im && !(im.total === total && im.zcKey === zcKey) && !(moving && im.total / total > 0.5 && im.total / total < 2)) {
      if (mayRender) im = null;
    }
    if (!im) {
      if (!mayRender) return null;
      im = renderTilePicture(t, zcKey, total);
      t.pic = im;
      if (!im) return null;
      basemapPicTiles.add(t);
    } else im.fresh = false;
    im.used = ++basemapPicClock;
    return im;
  }
  function basemapTrimPictures() {
    if (basemapPicTiles.size <= BASEMAP_PICTURES_MAX) return;
    var list = [];
    basemapPicTiles.forEach(function(t) {
      if (!t.pic || tileCache[t.key] !== t) { t.pic = null; basemapPicTiles.delete(t); }
      else list.push(t);
    });
    list.sort(function(a, b) { return a.pic.used - b.pic.used; });
    for (var i = 0; i < list.length - BASEMAP_PICTURES_MAX; i++) { list[i].pic = null; basemapPicTiles.delete(list[i]); }
  }

  var labelWidthCache = {};
  function drawBasemapLabels(cssScale) {
    if (!basemapDrawn.length) return;
    var cands = [], seen = {};
    var cw = canvas.width / dpr, ch = canvas.height / dpr;
    basemapDrawn.forEach(function(d) {
      if (d.clip) return;
      d.t.labels.forEach(function(L) {
        if (basemapZc < L.style.minZc) return;
        var sx = offX + (L.x - view.x) * cssScale, sy = offY + (L.y - view.y) * cssScale;
        if (sx < -60 || sy < -20 || sx > cw + 60 || sy > ch + 20) return;
        var key = L.text + '|' + Math.round(sx / 4) + '|' + Math.round(sy / 4);
        if (seen[key]) return;
        seen[key] = true;
        cands.push({ L: L, sx: sx, sy: sy, pri: L.style.pri + L.rank * 0.1 });
      });
    });
    cands.sort(function(a, b) { return a.pri - b.pri; });
    var maxLabels = shotBusy ? SHOT_MAX_LABELS : (basemapBusy ? 60 : 200);
    if (cands.length > maxLabels) cands.length = maxLabels;
    var labelK = shotBusy ? SHOT_LABEL_SCALE : 1;   // a screenshot has smaller, fainter names so they do not hide the units
    ctx.save();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (shotBusy) ctx.globalAlpha = 0.7;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.lineJoin = 'round';
    ctx.lineWidth = 3 * labelK;
    ctx.strokeStyle = 'rgba(0, 0, 0, 0.85)';
    var placed = [];
    for (var i = 0; i < cands.length; i++) {
      var c = cands[i], st = c.L.style;
      var text = st.upper ? c.L.text.toUpperCase() : c.L.text;
      var sz = st.size * labelK;
      var font = (st.italic ? 'italic ' : '') + st.weight + ' ' + sz + 'px "IBM Plex Sans", sans-serif';
      ctx.font = font;
      var wk = font + '|' + text;
      var w = labelWidthCache[wk];
      if (w === undefined) w = labelWidthCache[wk] = ctx.measureText(text).width;
      var x0 = c.sx - w / 2 - 3, x1 = c.sx + w / 2 + 3, y0 = c.sy - sz / 2 - 2, y1 = c.sy + sz / 2 + 2;
      var clash = false;
      for (var j = 0; j < placed.length; j++) {
        var b = placed[j];
        if (x0 < b[2] && x1 > b[0] && y0 < b[3] && y1 > b[1]) { clash = true; break; }
      }
      if (clash) continue;
      placed.push([x0, y0, x1, y1]);
      if (!basemapBusy) ctx.strokeText(text, c.sx, c.sy);
      ctx.fillStyle = st.color;
      ctx.fillText(text, c.sx, c.sy);
    }
    ctx.restore();
  }

  var BORDER_PIXEL_BUDGET = 9e6;
  var BORDER_SUPERSAMPLE = 2;   // picture pixels per screen pixel, at most
  // The border pictures are drawn by the graphics card and read back once per trace. Drawn on the processor
  // (willReadFrequently) their detailed district shapes took 200-400 ms; set false to go back to that.
  var BORDER_PIC_GPU = true;
  var borderIdCanvas = null, borderIdCtx = null, borderIds = null, borderField = null, borderSkip = null;   // the last picture's per-pixel arrays (border probe)
  var borderHoleCanvas = null, borderHoleCtx = null;   // the unassigned shapes drawn over the districts, as a mask
  // ============================================================================
  // Raster district borders
  // Traces district borders from a picture of the districts and draws them as smooth lines.
  // ============================================================================
  // The tracing itself: from the picture's pixels to the border lines (as point lists). Self-contained, so it runs
  // both in a background worker (made from its source text) and on the page when no worker is available.
  function borderTraceFactory() {
    var bufN = 0, ids = null, field = null, skip = null, tmpA = null, tmpB = null, morphLast = null, morphNext = null;
    function morphPass(src, dst, w, h, r, alongY, grow) {
      var t = grow ? 1 : 0, nt = 1 - t, FAR = 1e9, o, i, idx, last, nxt;
      if (alongY) {
        if (!morphLast || morphLast.length < w) { morphLast = new Int32Array(w); morphNext = new Int32Array(w); }
        var la = morphLast, ne = morphNext;
        for (o = 0; o < w; o++) { la[o] = -FAR; ne[o] = FAR; }
        for (i = 0, idx = 0; i < h; i++) {
          for (o = 0; o < w; o++, idx++) {
            if (src[idx] === t) la[o] = i;
            dst[idx] = i - la[o] <= r ? t : nt;
          }
        }
        for (i = h - 1, idx = w * h - 1; i >= 0; i--) {
          for (o = w - 1; o >= 0; o--, idx--) {
            if (src[idx] === t) ne[o] = i;
            if (ne[o] - i <= r) dst[idx] = t;
          }
        }
      } else {
        for (o = 0; o < h; o++) {
          var base = o * w;
          last = -FAR;
          for (i = 0; i < w; i++) {
            if (src[base + i] === t) last = i;
            dst[base + i] = i - last <= r ? t : nt;
          }
          nxt = FAR;
          for (i = w - 1; i >= 0; i--) {
            if (src[base + i] === t) nxt = i;
            if (nxt - i <= r) dst[base + i] = t;
          }
        }
      }
    }
    // Joins edge pieces (a, b are their end keys) into lines, straightened to within tol picture pixels.
    function linesFromEdges(ea, eb, coordOf, tol) {
      var n = ea.length, out = { pts: [], starts: [], closed: [] };
      if (!n) return out;
      var adj = new Map(), used = new Uint8Array(n), e;
      function link(k, edge) { var a = adj.get(k); if (a === undefined) adj.set(k, [edge]); else a.push(edge); }
      for (e = 0; e < n; e++) { link(ea[e], e); link(eb[e], e); }
      function straighten(xs, ys) {
        var n2 = xs.length, keepPt = new Uint8Array(n2), stack = [0, n2 - 1], i, res = [];
        keepPt[0] = keepPt[n2 - 1] = 1;
        while (stack.length) {
          var b = stack.pop(), a = stack.pop();
          var dx = xs[b] - xs[a], dy = ys[b] - ys[a], len = Math.sqrt(dx * dx + dy * dy), best = -1, bd = tol;
          for (i = a + 1; i < b; i++) {
            var d = len ? Math.abs(dy * (xs[i] - xs[a]) - dx * (ys[i] - ys[a])) / len
                        : Math.sqrt((xs[i] - xs[a]) * (xs[i] - xs[a]) + (ys[i] - ys[a]) * (ys[i] - ys[a]));
            if (d > bd) { bd = d; best = i; }
          }
          if (best >= 0) { keepPt[best] = 1; stack.push(a, best, best, b); }
        }
        for (i = 0; i < n2; i++) if (keepPt[i]) res.push([xs[i], ys[i]]);
        return res;
      }
      function emit(keys) {
        var m = keys.length, i, xs = [], ys = [];
        for (i = 0; i < m; i++) { var pt = coordOf(keys[i]); xs.push(pt[0]); ys.push(pt[1]); }
        var closed = keys[0] === keys[m - 1], pts;
        if (closed && m > 4) {
          var far = 0, fd = -1;
          for (i = 1; i < m; i++) { var dd = (xs[i] - xs[0]) * (xs[i] - xs[0]) + (ys[i] - ys[0]) * (ys[i] - ys[0]); if (dd > fd) { fd = dd; far = i; } }
          var h1 = straighten(xs.slice(0, far + 1), ys.slice(0, far + 1)), h2 = straighten(xs.slice(far), ys.slice(far));
          pts = h1.concat(h2.slice(1));
        } else pts = straighten(xs, ys);
        out.starts.push(out.pts.length / 2);
        for (i = 0; i < pts.length; i++) out.pts.push(pts[i][0], pts[i][1]);
        out.closed.push(closed ? 1 : 0);
      }
      function walk(start, first) {
        var keys = [start], cur = start, edge = first;
        for (;;) {
          used[edge] = 1;
          var next = ea[edge] === cur ? eb[edge] : ea[edge];
          keys.push(next);
          var es = adj.get(next);
          if (next === start || es.length !== 2) break;
          var following = es[0] === edge ? es[1] : es[0];
          if (used[following]) break;
          cur = next; edge = following;
        }
        emit(keys);
      }
      adj.forEach(function(es, k) {
        if (es.length === 2) return;
        for (var i = 0; i < es.length; i++) if (!used[es[i]]) walk(k, es[i]);
      });
      for (e = 0; e < n; e++) if (!used[e]) walk(ea[e], e);   // what is left are closed loops
      return out;
    }
    function pack(o) { return { pts: new Float32Array(o.pts), starts: new Int32Array(o.starts), closed: new Uint8Array(o.closed) }; }
    // job: data (RGBA of the district picture), holeData (RGBA of the unpainted shapes beside them, or null), w, h,
    // validId / traced (512 flags: district numbers painted / traced from the picture), sc (picture scale), straighten,
    // wantArrays (return the per-pixel arrays, for the border probe), wantStats.
    return function traceBorders(job) {
      var clock = typeof performance !== 'undefined' ? function() { return performance.now(); } : function() { return Date.now(); };
      var t = clock(), times = {};
      function mark(name) { var t2 = clock(); times[name] = t2 - t; t = t2; }
      var data = job.data, holeData = job.holeData, cropW = job.w, cropH = job.h, n = cropW * cropH, validId = job.validId, traced = job.traced;
      if (n > bufN) { bufN = n; ids = new Int32Array(n); field = new Uint8Array(n); skip = new Uint8Array(n); tmpA = new Uint8Array(n); tmpB = new Uint8Array(n); }
      var p, q;
      for (p = 0, q = 0; p < n; p++, q += 4) {
        var al = data[q + 3];
        field[p] = al < 16 ? 0 : al;
        if (al >= 250) {
          var rid = (data[q] >> 5) | ((data[q + 1] >> 5) << 3) | ((data[q + 2] >> 5) << 6);
          ids[p] = validId[rid] ? rid : -2;
        } else ids[p] = al < 16 ? 0 : -1;
      }
      mark('  b: decode pixels');
      for (var bp = 0; bp < n; bp++) {
        if (ids[bp] !== -2) continue;
        var bx = bp % cropW, nb = 0;
        if (bx > 0 && ids[bp - 1] > 0) nb = ids[bp - 1];
        else if (bp >= cropW && ids[bp - cropW] > 0) nb = ids[bp - cropW];
        else if (bx < cropW - 1 && ids[bp + 1] > 0) nb = ids[bp + 1];
        else if (bp + cropW < n && ids[bp + cropW] > 0) nb = ids[bp + cropW];
        ids[bp] = nb || -1;
      }
      mark('  b: blend fix');
      var GAP = Math.max(2, Math.round(2 * job.sc)), bin = skip, filled = 0;
      for (var m0 = 0; m0 < n; m0++) bin[m0] = field[m0] >= 128 ? 1 : 0;
      morphPass(bin, tmpA, cropW, cropH, GAP, false, true);
      morphPass(tmpA, tmpB, cropW, cropH, GAP, true, true);
      morphPass(tmpB, tmpA, cropW, cropH, GAP, false, false);
      morphPass(tmpA, tmpB, cropW, cropH, GAP, true, false);
      for (var m1 = 0; m1 < n; m1++) if (!bin[m1] && tmpB[m1]) { field[m1] = 255; filled++; }
      mark('  b: gap closing');
      var pend = [];
      for (var m2 = 0; m2 < n; m2++) if (field[m2] >= 128 && ids[m2] <= 0) pend.push(m2);
      for (var gp = 0; gp < 2 * GAP + 1 && pend.length; gp++) {
        var rest = [];
        for (var pj = 0; pj < pend.length; pj++) {
          var pp = pend[pj], pxx = pp % cropW, found = 0;
          if (pxx > 0 && ids[pp - 1] > 0) found = ids[pp - 1];
          else if (pp >= cropW && ids[pp - cropW] > 0) found = ids[pp - cropW];
          else if (pxx < cropW - 1 && ids[pp + 1] > 0) found = ids[pp + 1];
          else if (pp + cropW < n && ids[pp + cropW] > 0) found = ids[pp + cropW];
          if (found) ids[pp] = found; else rest.push(pp);
        }
        pend = rest;
      }
      if (holeData) {
        for (var hp = 0, hq = 3; hp < n; hp++, hq += 4) {
          var ha = holeData[hq];
          if (ha === 0) continue;
          field[hp] = Math.round(field[hp] * (255 - ha) / 255);
          if (ha >= 128) ids[hp] = 0;
        }
      }
      mark('  b: id loop');
      var W1 = cropW + 1, ea = [], eb = [];
      for (var y = 0; y < cropH - 1; y++) {
        var row = y * cropW;
        for (var x = 0; x < cropW - 1; x++) {
          var at = row + x, v = ids[at];
          if (v <= 0 || !traced[v]) continue;
          var vr = ids[at + 1], vd = ids[at + cropW];
          if (vr > 0 && vr !== v && traced[vr]) { ea.push(y * W1 + x + 1); eb.push((y + 1) * W1 + x + 1); }   // pixel to the right: a vertical edge
          if (vd > 0 && vd !== v && traced[vd]) { ea.push((y + 1) * W1 + x); eb.push((y + 1) * W1 + x + 1); }   // pixel below: a horizontal edge
        }
      }
      var k2;
      for (k2 = 0; k2 < n; k2++) skip[k2] = ids[k2] > 0 && !traced[ids[k2]] ? 1 : 0;
      for (k2 = 0; k2 < n; k2++) {
        if (ids[k2] !== -1) continue;
        var kx = k2 % cropW;
        if ((kx > 0 && skip[k2 - 1] === 1) || (kx < cropW - 1 && skip[k2 + 1] === 1) ||
            (k2 >= cropW && skip[k2 - cropW] === 1) || (k2 + cropW < n && skip[k2 + cropW] === 1)) skip[k2] = 2;
      }
      var verts = new Map(), ca = [], cb = [];
      var cX = 0, cY = 0, cI = 0, fA = 0, fB = 0, fD = 0, fE = 0;   // the cell being looked at: its corners 00, 10, 01, 11
      function vTop() { var key = 2 * cI; if (!verts.has(key)) verts.set(key, [cX + 0.5 + (128 - fA) / (fB - fA), cY + 0.5]); return key; }
      function vBottom() { var key = 2 * (cI + cropW); if (!verts.has(key)) verts.set(key, [cX + 0.5 + (128 - fD) / (fE - fD), cY + 1.5]); return key; }
      function vLeft() { var key = 2 * cI + 1; if (!verts.has(key)) verts.set(key, [cX + 0.5, cY + 0.5 + (128 - fA) / (fD - fA)]); return key; }
      function vRight() { var key = 2 * (cI + 1) + 1; if (!verts.has(key)) verts.set(key, [cX + 1.5, cY + 0.5 + (128 - fB) / (fE - fB)]); return key; }
      function seg(k1, k2b) { ca.push(k1); cb.push(k2b); }
      for (cY = 0; job.nTraced > 0 && cY < cropH - 1; cY++) {
        var crow = cY * cropW;
        for (cX = 0; cX < cropW - 1; cX++) {
          cI = crow + cX;
          fA = field[cI]; fB = field[cI + 1]; fD = field[cI + cropW]; fE = field[cI + cropW + 1];
          var cs = (fA >= 128 ? 1 : 0) | (fB >= 128 ? 2 : 0) | (fE >= 128 ? 4 : 0) | (fD >= 128 ? 8 : 0);
          if (cs === 0 || cs === 15) continue;
          if (skip[cI] || skip[cI + 1] || skip[cI + cropW] || skip[cI + cropW + 1]) continue;
          switch (cs) {
            case 1: case 14: seg(vLeft(), vTop()); break;
            case 2: case 13: seg(vTop(), vRight()); break;
            case 3: case 12: seg(vLeft(), vRight()); break;
            case 4: case 11: seg(vRight(), vBottom()); break;
            case 6: case 9: seg(vTop(), vBottom()); break;
            case 7: case 8: seg(vLeft(), vBottom()); break;
            case 5: case 10: {
              var joined = (fA + fB + fD + fE) / 4 >= 128;
              if ((cs === 5) === joined) { seg(vTop(), vRight()); seg(vLeft(), vBottom()); }
              else { seg(vLeft(), vTop()); seg(vRight(), vBottom()); }
            }
          }
        }
      }
      mark('  b: edge loop');
      var edges = linesFromEdges(ea, eb, function(key) { return [key % W1, (key / W1) | 0]; }, job.straighten);
      var contours = linesFromEdges(ca, cb, function(key) { return verts.get(key); }, 0.5);
      mark('  b: lines');
      var stats = { ea: ea.length, ca: ca.length, filled: filled, nBlend: 0, nSkip: 0 };
      if (job.wantStats) {
        for (var dp = 0; dp < n; dp++) if (skip[dp]) stats.nSkip++;
        for (var dq = 0, dqa = 3; dq < n; dq++, dqa += 4) {
          if (data[dqa] >= 250 && !validId[((data[dqa - 3] >> 5) | ((data[dqa - 2] >> 5) << 3) | ((data[dqa - 1] >> 5) << 6))]) stats.nBlend++;
        }
      }
      var res = { id: job.id, edges: pack(edges), contours: pack(contours), stats: stats, times: times, ids: null, field: null, skip: null };
      if (job.wantArrays) { res.ids = ids.slice(0, n); res.field = field.slice(0, n); res.skip = skip.slice(0, n); }
      return res;
    };
  }
  var borderTraceHere = null;   // the tracer on the page itself (the 2D path, or when the worker is unavailable)
  var borderWorker = null, borderWorkerBroken = false, borderWorkerCalls = {};
  // Traces in the background worker (made on first use); done(result) is called later.
  function borderTraceRun(job, done) {
    function local() {
      setTimeout(function() {
        if (!borderTraceHere) borderTraceHere = borderTraceFactory();
        done(borderTraceHere(job));
      }, 0);
    }
    if (!borderWorker && !borderWorkerBroken) {
      try {
        var src = 'var traceBorders = (' + borderTraceFactory.toString() + ')();\n' +
          'self.onmessage = function(e) { var r = traceBorders(e.data), t = [];\n' +
          '  [r.edges, r.contours].forEach(function(l) { t.push(l.pts.buffer, l.starts.buffer, l.closed.buffer); });\n' +
          '  if (r.ids) t.push(r.ids.buffer, r.field.buffer, r.skip.buffer);\n' +
          '  self.postMessage(r, t); };\n';
        borderWorker = new Worker(URL.createObjectURL(new Blob([src], { type: 'text/javascript' })));
        borderWorker.onmessage = function(e) {
          var cb = borderWorkerCalls[e.data.id];
          delete borderWorkerCalls[e.data.id];
          if (cb) cb(e.data);
        };
        borderWorker.onerror = function(e) {
          if (window.console) console.warn('border tracing worker failed (' + (e && e.message) + '); tracing on the page instead');
          borderWorkerBroken = true;
          try { borderWorker.terminate(); } catch (err) {}
          borderWorker = null;
          borderWorkerCalls = {};
          borderJob = null;   // the next frame starts the trace again, on the page
          paintPending = true; queueFrame();
        };
      } catch (err) { borderWorkerBroken = true; borderWorker = null; }
    }
    if (!borderWorker) { local(); return; }
    borderWorkerCalls[job.id] = done;
    var tr = [job.data.buffer];
    if (job.holeData) tr.push(job.holeData.buffer);
    borderWorker.postMessage(job, tr);
  }
  // A point list from the tracer as a Path2D.
  function borderPolyPath(pl) {
    var path = new Path2D(), s = pl.starts, pts = pl.pts;
    for (var i = 0; i < s.length; i++) {
      var a = s[i], b = i + 1 < s.length ? s[i + 1] : pts.length / 2;
      if (b - a < 1) continue;
      path.moveTo(pts[2 * a], pts[2 * a + 1]);
      for (var j = a + 1; j < b; j++) path.lineTo(pts[2 * j], pts[2 * j + 1]);
      if (pl.closed[i]) path.closePath();
    }
    return path;
  }
  var borderCache = null;   // the view the border lines were last worked out for
  function blitBorderLines(path, w, h, destX, destY, destW, destH) {
    if (glFrameNow && !borderDiag && glr && glr.ok && path.glSegs && path.glSegs.gen === glr.gen) { glr.frameTraced = path; return; }
    var sx = destW / w, sy = destH / h, m = ctx;
    m.save();
    m.setTransform(sx, 0, 0, sy, destX, destY);
    m.lineWidth = districtBorderBase * dpr / sx;
    m.lineJoin = 'round';
    m.lineCap = 'round';
    if (borderDiag && borderPic && borderIdCanvas) {
      m.globalAlpha = 0.55;
      m.imageSmoothingEnabled = false;
      m.drawImage(borderIdCanvas, 0, 0, w, h, 0, 0, w, h);
      m.globalAlpha = 1;
    }
    if (borderDiag && path.edgesPath) {
      m.globalAlpha = 0.6;
      m.strokeStyle = '#ff00ff'; m.stroke(path.edgesPath);       // traced, between two districts
      m.strokeStyle = '#00e5ff'; m.stroke(path.contourPath);     // traced, district against empty land
    } else {
      m.strokeStyle = districtBorderColor || '#000000';
      m.stroke(path);
    }
    m.restore();
  }
  var borderDiag = false, borderPic = false, dbgBorder = '', dbgRaster = '';   // border diagnostics (see the Settings tab) and their readout
  var BORDER_STRAIGHTEN = 0.8;
  var BORDER_STRETCH_MAX = 2;   // while zooming in, the last traced lines are stretched at most this much before a new trace starts
  function drawRasterDistrictBorders(total, shapeTx, shapeTy, cssScale, lod, fillPaths, vx0, vx1, vy0, vy1) {
    var cw = canvas.width, ch = canvas.height;
    var sc = Math.min(borderSafeMode || isPainting || performance.now() < borderFineAfter ? 1 : BORDER_SUPERSAMPLE, Math.sqrt(BORDER_PIXEL_BUDGET / (cw * ch)));
    var w = Math.max(2, Math.round(cw * sc)), h = Math.max(2, Math.round(ch * sc));
    var bc = borderCache;
    if (bc && bc.color === districtBorderColor && bc.x === view.x && bc.y === view.y && bc.total === total && bc.lod === lod && bc.cw === cw && bc.ch === ch
        && bc.offX === offX && bc.offY === offY && bc.w === w && bc.h === h) {
      borderKind = bc.empty ? 'empty' : 'same';
      if (!bc.empty) blitBorderLines(bc.path, bc.cropW, bc.cropH, bc.dx, bc.dy, bc.dw, bc.dh);
      return true;
    }
    if (bc && performance.now() < borderHoldUntil && bc.cw === cw && bc.ch === ch && bc.offX === offX && bc.offY === offY) {
      var k = total / bc.total;
      // Zoomed in past BORDER_STRETCH_MAX: the stretched lines show their pixel steps, so trace them again. Only where
      // the trace runs in the background (GPU picture + worker), and one at a time: while a trace is on its way the old
      // lines keep stretching, and each finished trace becomes the new, nearer picture to stretch from.
      var asyncTrace = glFrameNow && BORDER_PIC_GL && glr && glr.ok;
      var tracing = borderJob && performance.now() - borderJob.t0 < 4000;
      if (k >= 0.15 && k <= 10 && (k <= BORDER_STRETCH_MAX || !asyncTrace || tracing)) {
        borderKind = bc.empty ? 'empty' : 'scaled';
        if (!bc.empty) {
          blitBorderLines(bc.path, bc.cropW, bc.cropH, k * (bc.dx - dpr * offX) + total * (bc.x - view.x) + dpr * offX,
            k * (bc.dy - dpr * offY) + total * (bc.y - view.y) + dpr * offY, bc.dw * k, bc.dh * k);
        }
        return true;
      }
    }
    var extent = districtExtents(), ux0 = Infinity, uy0 = Infinity, ux1 = -Infinity, uy1 = -Infinity;
    for (var ej in extent) {
      var ee = extent[ej];
      if (ee[0] < ux0) ux0 = ee[0];
      if (ee[1] < uy0) uy0 = ee[1];
      if (ee[2] > ux1) ux1 = ee[2];
      if (ee[3] > uy1) uy1 = ee[3];
    }
    var fx = cw / w, fy = ch / h, cropPad = 6;
    var cx0 = Math.max(0, Math.floor((ux0 * total + shapeTx) * sc) - cropPad), cx1 = Math.min(w, Math.ceil((ux1 * total + shapeTx) * sc) + cropPad);
    var cy0 = Math.max(0, Math.floor((uy0 * total + shapeTy) * sc) - cropPad), cy1 = Math.min(h, Math.ceil((uy1 * total + shapeTy) * sc) + cropPad);
    var cropW = cx1 - cx0, cropH = cy1 - cy0;
    var cacheBase = { x: view.x, y: view.y, total: total, offX: offX, offY: offY, cw: cw, ch: ch, w: w, h: h, lod: lod, color: districtBorderColor,
                      sc: sc, cx0: cx0, cy0: cy0 };   // sc, cx0, cy0: where the picture sits on screen (used by the border probe)
    if (!(cropW >= 2 && cropH >= 2)) {   // no painted district is on screen
      cacheBase.empty = true;
      borderCache = cacheBase;
      borderKind = 'empty';
      return true;
    }
    var validId = new Uint8Array(512);   // the district numbers actually painted (anything else read back is a blend)
    var onScreen = visibleShapesIn(vx0, vy0, vx1, vy1);
    var holeShapes = 0, faintHoles = !!(activeRace && activeRace.sparse), holePad = 2 * DISTRICT_PLUG_WIDTH / cssScale;
    var extList = [];
    for (var exk in extent) extList.push(extent[exk]);
    function nearDistrict(hb) {
      for (var hn = 0; hn < extList.length; hn++) {
        var hx = extList[hn];
        if (hb[0] <= hx[2] + holePad && hb[2] >= hx[0] - holePad && hb[1] <= hx[3] + holePad && hb[3] >= hx[1] - holePad) return true;
      }
      return false;
    }
    var traced = new Uint8Array(512), nTracedIds = 0;   // typed lookup: read once per pixel by the tracer
    Object.keys(fillPaths).forEach(function(k) { var gk = districtGeomCache[k]; if (!(gk && gk.lines)) { traced[Number(k) & 511] = 1; nTracedIds++; } });
    cacheBase.cropW = cropW; cacheBase.cropH = cropH;
    cacheBase.dx = cx0 * fx; cacheBase.dy = cy0 * fy; cacheBase.dw = cropW * fx; cacheBase.dh = cropH * fy;
    var job = { id: 0, data: null, holeData: null, w: cropW, h: cropH, validId: validId, traced: traced, nTraced: nTracedIds, sc: sc,
                straighten: BORDER_STRAIGHTEN, wantArrays: borderDiag, wantStats: debugOn, nFill: Object.keys(fillPaths).length };

    // With the GPU: both pictures are drawn on the graphics card and read back without waiting for it, and the tracing
    // runs in a background worker. Meanwhile the last lines are shown (stretched to the view); the new ones replace them
    // a moment later, so the page never stalls on the borders.
    if (glFrameNow && BORDER_PIC_GL && glr && glr.ok) {
      var key = borderKeyOf(cacheBase);
      if (borderJob && borderJob.key === key && performance.now() - borderJob.t0 < 4000) {
        borderKind = 'pending';
        drawOldBorders(bc || borderLastLines, total);
        return true;
      }
      try {
        var idCol = {}, hole = [0, 0, 0, 255], pa = total * sc, pox = shapeTx * sc - cx0, poy = shapeTy * sc - cy0;
        var hId = glIdPictureAsync(cropW, cropH, pa, pox, poy, function(s) {
          var k = s.districtId;
          if (k === null || !(fillPaths[k] || s.drawSelf)) return null;
          validId[k & 511] = 1;
          return idCol[k] || (idCol[k] = [(k & 7) * 32 + 16, ((k >> 3) & 7) * 32 + 16, ((k >> 6) & 7) * 32 + 16, 255]);
        }, 0);
        var hHole = null;
        if (extList.length) {
          hHole = glIdPictureAsync(cropW, cropH, pa, pox, poy, function(s) {
            var b = s.bbox;   // off-screen shapes cannot reach the picture: skipped before the slower district check
            if (s.districtId !== null || b[2] < vx0 || b[0] > vx1 || b[3] < vy0 || b[1] > vy1) return null;
            if ((faintHoles && s.fill === NODATA_FAINT_FILL) || !nearDistrict(b)) return null;
            holeShapes++;
            return hole;
          }, 1);
          if (!holeShapes) hHole = null;
        }
        var jobId = ++borderJobSeq, t0 = performance.now(), nHoles = holeShapes;
        job.id = jobId;
        borderJob = { id: jobId, key: key, t0: t0 };
        glReadAsync([hId, hHole], function(bufs) {
          if (!borderJob || borderJob.id !== jobId) return;   // the view moved on: a newer trace replaces this one
          job.data = bufs[0]; job.holeData = bufs[1];
          if (borderDiag && borderPic) {   // the picture shown by the border diagnostics
            if (!borderIdCanvas) { borderIdCanvas = document.createElement('canvas'); borderIdCtx = borderIdCanvas.getContext('2d'); }
            borderIdCanvas.width = cropW; borderIdCanvas.height = cropH;
            borderIdCtx.putImageData(new ImageData(new Uint8ClampedArray(job.data), cropW, cropH), 0, 0);
          }
          borderTraceRun(job, function(res) {
            if (!borderJob || borderJob.id !== jobId) return;
            borderJob = null;
            borderFinish(cacheBase, res, nHoles, job);
            if (perfRec) perfPush(perfRec.border.background, performance.now() - t0);
            paintPending = true; queueFrame();
          });
        }, function(err) {
          if (borderJob && borderJob.id === jobId) borderJob = null;
          borderPicGLFailed(err);
        });
        borderKind = 'pending';
        dbgMark('  b: paint ids');
        drawOldBorders(bc || borderLastLines, total);
        return true;
      } catch (err) {
        borderJob = null;
        borderPicGLFailed(err);
        for (var vi2 = 0; vi2 < 512; vi2++) validId[vi2] = 0;
        holeShapes = 0;
      }
    }

    // Without the GPU: the pictures are drawn on 2D canvases and traced right away on the page.
    if (!borderIdCanvas) {
      borderIdCanvas = document.createElement('canvas');
      borderIdCtx = borderIdCanvas.getContext('2d', { willReadFrequently: !BORDER_PIC_GPU });
    }
    if (borderIdCanvas.width !== cropW || borderIdCanvas.height !== cropH) { borderIdCanvas.width = cropW; borderIdCanvas.height = cropH; }
    var c = borderIdCtx;
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, cropW, cropH);
    c.setTransform(total * sc, 0, 0, total * sc, shapeTx * sc - cx0, shapeTy * sc - cy0);
    c.lineJoin = 'bevel';
    var paint = function(path, id, plug) {
      validId[id & 511] = 1;
      var color = 'rgb(' + ((id & 7) * 32 + 16) + ',' + (((id >> 3) & 7) * 32 + 16) + ',' + (((id >> 6) & 7) * 32 + 16) + ')';
      c.fillStyle = color;
      c.strokeStyle = color;
      c.fill(path);
      if (plug > 0) { c.lineWidth = plug / cssScale; c.stroke(path); }
    };
    Object.keys(fillPaths).forEach(function(k) {
      paint(fillPaths[k], Number(k), DISTRICT_PLUG_WIDTH);
    });
    for (var i = 0; i < onScreen.length; i++) {
      var s = onScreen[i];
      if (!s.drawSelf || s.districtId === null) continue;
      paint(displayPath(s, lod, cssScale), s.districtId, SEAM_PLUG_WIDTH);
    }
    if (!borderHoleCanvas) {
      borderHoleCanvas = document.createElement('canvas');
      borderHoleCtx = borderHoleCanvas.getContext('2d', { willReadFrequently: !BORDER_PIC_GPU });
    }
    if (borderHoleCanvas.width !== cropW || borderHoleCanvas.height !== cropH) { borderHoleCanvas.width = cropW; borderHoleCanvas.height = cropH; }
    var hc = borderHoleCtx;
    hc.setTransform(1, 0, 0, 1, 0, 0);
    hc.clearRect(0, 0, cropW, cropH);
    hc.setTransform(total * sc, 0, 0, total * sc, shapeTx * sc - cx0, shapeTy * sc - cy0);
    hc.fillStyle = '#000000';
    for (var hi = 0; extList.length && hi < onScreen.length; hi++) {
      var hs = onScreen[hi];
      if (hs.districtId !== null || !nearDistrict(hs.bbox) || (faintHoles && hs.fill === NODATA_FAINT_FILL)) continue;
      hc.fill(displayPath(hs, lod, cssScale));
      holeShapes++;
    }
    dbgMark('  b: paint ids');
    if (debugOn) {
      borderIdCtx.getImageData(0, 0, 1, 1);   // forces the queued drawing to run, so it is timed apart from the readback
      dbgMark('  b: raster flush');
    }
    job.data = borderIdCtx.getImageData(0, 0, cropW, cropH).data;
    job.holeData = holeShapes ? hc.getImageData(0, 0, cropW, cropH).data : null;
    dbgMark('  b: readback');
    if (!borderTraceHere) borderTraceHere = borderTraceFactory();
    var res = borderTraceHere(job);
    if (debugOn || perfRec) dbgLast = performance.now();   // the tracer's own steps are recorded by borderFinish
    borderFinish(cacheBase, res, holeShapes, job);
    borderKind = 'computed';
    blitBorderLines(cacheBase.path, cropW, cropH, cacheBase.dx, cacheBase.dy, cacheBase.dw, cacheBase.dh);
    dbgMark('  b: lines + draw');
    return true;
  }
  var borderJob = null, borderJobSeq = 0;   // the trace waiting for the GPU picture or the worker
  var borderLastLines = null;   // the last traced lines, kept when the cache is dropped because the districts changed
  function borderKeyOf(cb) {
    return [cb.x, cb.y, cb.total, cb.offX, cb.offY, cb.cw, cb.ch, cb.w, cb.h, cb.lod, cb.color].join('|');
  }
  // The last traced lines, stretched to the current view while new ones are on their way.
  function drawOldBorders(bc, total) {
    if (!bc || bc.empty || !bc.path || (bc.base && bc.base !== base) || bc.cw !== canvas.width || bc.ch !== canvas.height || bc.offX !== offX || bc.offY !== offY) return;
    var k = total / bc.total;
    if (!(k >= 0.15 && k <= 10)) return;
    blitBorderLines(bc.path, bc.cropW, bc.cropH, k * (bc.dx - dpr * offX) + total * (bc.x - view.x) + dpr * offX,
      k * (bc.dy - dpr * offY) + total * (bc.y - view.y) + dpr * offY, bc.dw * k, bc.dh * k);
  }
  // Turns a trace result into the cached border lines (and the probe's arrays, the debug readout and report timings).
  function borderFinish(cb, res, holeShapes, job) {
    var edgesPath = borderPolyPath(res.edges), contourPath = borderPolyPath(res.contours), linePath = new Path2D();
    linePath.addPath(edgesPath);
    linePath.addPath(contourPath);
    linePath.edgesPath = edgesPath; linePath.contourPath = contourPath;   // kept apart for the colour-coded diagnostics
    cb.path = linePath;
    if (glr && glr.ok && glr.grid) {
      // The same lines in map units for the GPU: picture pixels -> device pixels (as blitBorderLines places them) -> map.
      var sx = cb.dw / job.w, sy = cb.dh / job.h, tx0 = dpr * cb.offX - cb.x * cb.total, ty0 = dpr * cb.offY - cb.y * cb.total, flat = [];
      [res.edges, res.contours].forEach(function(pl) {
        var st = pl.starts, pts = pl.pts;
        for (var li = 0; li < st.length; li++) {
          var a = st[li], b = li + 1 < st.length ? st[li + 1] : pts.length / 2;
          var mx = function(k) { return (cb.dx + pts[2 * k] * sx - tx0) / cb.total; }, my = function(k) { return (cb.dy + pts[2 * k + 1] * sy - ty0) / cb.total; };
          for (var pk = a; pk + 1 < b; pk++) flat.push(mx(pk), my(pk), mx(pk + 1), my(pk + 1));
          if (pl.closed[li] && b - a > 2) flat.push(mx(b - 1), my(b - 1), mx(a), my(a));
        }
      });
      linePath.glSegs = glSegGrid(flat);
    }
    if (borderLastLines && borderLastLines !== cb && borderLastLines.path && borderLastLines.path.glSegs) {
      glFreeGrid(borderLastLines.path.glSegs);
      borderLastLines.path.glSegs = null;
    }
    if (res.ids) { borderIds = res.ids; borderField = res.field; borderSkip = res.skip; }
    for (var nm in res.times) {
      if (perfRec) { var pa = perfRec.parts[nm] || (perfRec.parts[nm] = []); perfPush(pa, res.times[nm]); }
      if (debugOn) debugParts[nm] = (debugParts[nm] || 0) + res.times[nm];
    }
    if (debugOn) {
      var st = res.stats;
      dbgRaster = 'picture ' + job.w + 'x' + job.h + ' (scale ' + job.sc.toFixed(2) + ' of screen), districts traced ' + job.nTraced + ' / stored ' + (job.nFill - job.nTraced) +
        '\n  edges: district/district ' + st.ea.toLocaleString() + ', land outline cells ' + st.ca.toLocaleString() +
        '\n  blended edge pixels fixed ' + st.nBlend.toLocaleString() + ', gap pixels closed ' + st.filled.toLocaleString() + ', unassigned shapes over districts ' + holeShapes.toLocaleString() +
        ', pixels skipped beside stored ' + st.nSkip.toLocaleString();
      dbgNote = 'border crop ' + job.w + 'x' + job.h + ', districts ' + job.nFill;
    }
    borderCache = cb;
    cb.base = base;
    borderLastLines = cb;   // shown (stretched) while the next trace is on its way, even after the districts change
  }
  function borderPicGLFailed(err) {
    BORDER_PIC_GL = false;   // the 2D pictures from now on
    var msg = String(err && err.message || err);
    if (perfRec && perfRec.errors.length < 5) perfRec.errors.push('GPU border picture (using the 2D canvas instead): ' + msg);
    if (window.console) console.warn('GPU border picture failed: ' + msg);
    paintPending = true; queueFrame();
  }
  // ============================================================================
  // GPU renderer (WebGL2)
  // Draws the shapes' colour fills on the graphics card. Each shape is cut into triangles once (in background
  // workers), so a frame is a few hundred draw calls whatever the zoom, and panning, zooming and painting stay smooth.
  // The canvas 2D drawing in draw() stays for screenshots, for computers without WebGL2, for the moments while
  // triangles are still being made, and when GPU drawing is turned off in Settings. Lines, labels and the outlines are
  // still drawn by the 2D map canvas on top; the background map by a 2D canvas underneath:
  //   stage background < background map (2D) < shape fills (WebGL, opacity = shape opacity) < #map (2D) < hover
  // ============================================================================
  var GPU_STORE_KEY = 'civitas-gpu-render';
  var gpuWanted = true;
  try { gpuWanted = CivStore.getItem(GPU_STORE_KEY) !== 'off'; } catch (err) {}
  var glr = null;              // renderer state once set up; glr.ok false = WebGL2 could not be used
  var glGenSeq = 0;            // numbering generation: shape ids from an older one are given new ids
  var glFrameNow = false;      // the frame being drawn uses the GPU (set by draw())
  var glFailReason = '';
  var GL_GRID = 32;            // shapes are grouped into a 32 x 32 grid of pieces; a piece is drawn or skipped as a whole
  var GL_TEX_W = 2048;         // the colour / pass table holds one texel per shape, 2048 per row (also in the shader)
  var GL_COARSE_MAX = 2;       // up to this zoom (css px per map unit) the coarser triangles are used (like detail level 1)
  var GL_BATCH = 1500;         // shapes per triangulation job

  // The triangulator, run in background workers (and on the page itself if workers are unavailable). Self-contained:
  // it is turned into a worker from its own source text, so it must not use anything outside itself.
  function glTriFactory() {
    // ---- earcut (polygon triangulation; after mapbox/earcut, ISC licence) ----
    function earcut(data, holeIndices) {
      var hasHoles = holeIndices && holeIndices.length, outerLen = hasHoles ? holeIndices[0] * 2 : data.length;
      var outerNode = linkedList(data, 0, outerLen, true), triangles = [];
      if (!outerNode || outerNode.next === outerNode.prev) return triangles;
      var minX, minY, maxX, maxY, x, y, invSize = 0;
      if (hasHoles) outerNode = eliminateHoles(data, holeIndices, outerNode);
      if (data.length > 160) {
        minX = maxX = data[0]; minY = maxY = data[1];
        for (var i = 2; i < outerLen; i += 2) {
          x = data[i]; y = data[i + 1];
          if (x < minX) minX = x; if (y < minY) minY = y;
          if (x > maxX) maxX = x; if (y > maxY) maxY = y;
        }
        invSize = Math.max(maxX - minX, maxY - minY);
        invSize = invSize !== 0 ? 32767 / invSize : 0;
      }
      earcutLinked(outerNode, triangles, minX, minY, invSize, 0);
      return triangles;
    }
    function linkedList(data, start, end, clockwise) {
      var i, last;
      if (clockwise === (signedArea(data, start, end) > 0)) {
        for (i = start; i < end; i += 2) last = insertNode(i, data[i], data[i + 1], last);
      } else {
        for (i = end - 2; i >= start; i -= 2) last = insertNode(i, data[i], data[i + 1], last);
      }
      if (last && equals(last, last.next)) { removeNode(last); last = last.next; }
      return last;
    }
    function filterPoints(start, end) {
      if (!start) return start;
      if (!end) end = start;
      var p = start, again;
      do {
        again = false;
        if (!p.steiner && (equals(p, p.next) || area(p.prev, p, p.next) === 0)) {
          removeNode(p);
          p = end = p.prev;
          if (p === p.next) break;
          again = true;
        } else p = p.next;
      } while (again || p !== end);
      return end;
    }
    function earcutLinked(ear, triangles, minX, minY, invSize, pass) {
      if (!ear) return;
      if (!pass && invSize) indexCurve(ear, minX, minY, invSize);
      var stop = ear, prev, next;
      while (ear.prev !== ear.next) {
        prev = ear.prev; next = ear.next;
        if (invSize ? isEarHashed(ear, minX, minY, invSize) : isEar(ear)) {
          triangles.push(prev.i / 2 | 0, ear.i / 2 | 0, next.i / 2 | 0);
          removeNode(ear);
          ear = next.next; stop = next.next;
          continue;
        }
        ear = next;
        if (ear === stop) {
          if (!pass) earcutLinked(filterPoints(ear), triangles, minX, minY, invSize, 1);
          else if (pass === 1) { ear = cureLocalIntersections(filterPoints(ear), triangles); earcutLinked(ear, triangles, minX, minY, invSize, 2); }
          else if (pass === 2) splitEarcut(ear, triangles, minX, minY, invSize);
          break;
        }
      }
    }
    function isEar(ear) {
      var a = ear.prev, b = ear, c = ear.next;
      if (area(a, b, c) >= 0) return false;
      var ax = a.x, bx = b.x, cx = c.x, ay = a.y, by = b.y, cy = c.y;
      var x0 = Math.min(ax, bx, cx), y0 = Math.min(ay, by, cy), x1 = Math.max(ax, bx, cx), y1 = Math.max(ay, by, cy);
      var p = c.next;
      while (p !== a) {
        if (p.x >= x0 && p.x <= x1 && p.y >= y0 && p.y <= y1 && pointInTriangle(ax, ay, bx, by, cx, cy, p.x, p.y) && area(p.prev, p, p.next) >= 0) return false;
        p = p.next;
      }
      return true;
    }
    function isEarHashed(ear, minX, minY, invSize) {
      var a = ear.prev, b = ear, c = ear.next;
      if (area(a, b, c) >= 0) return false;
      var ax = a.x, bx = b.x, cx = c.x, ay = a.y, by = b.y, cy = c.y;
      var x0 = Math.min(ax, bx, cx), y0 = Math.min(ay, by, cy), x1 = Math.max(ax, bx, cx), y1 = Math.max(ay, by, cy);
      var minZ = zOrder(x0, y0, minX, minY, invSize), maxZ = zOrder(x1, y1, minX, minY, invSize);
      var p = ear.prevZ, n = ear.nextZ;
      while (p && p.z >= minZ && n && n.z <= maxZ) {
        if (p.x >= x0 && p.x <= x1 && p.y >= y0 && p.y <= y1 && p !== a && p !== c &&
            pointInTriangle(ax, ay, bx, by, cx, cy, p.x, p.y) && area(p.prev, p, p.next) >= 0) return false;
        p = p.prevZ;
        if (n.x >= x0 && n.x <= x1 && n.y >= y0 && n.y <= y1 && n !== a && n !== c &&
            pointInTriangle(ax, ay, bx, by, cx, cy, n.x, n.y) && area(n.prev, n, n.next) >= 0) return false;
        n = n.nextZ;
      }
      while (p && p.z >= minZ) {
        if (p.x >= x0 && p.x <= x1 && p.y >= y0 && p.y <= y1 && p !== a && p !== c &&
            pointInTriangle(ax, ay, bx, by, cx, cy, p.x, p.y) && area(p.prev, p, p.next) >= 0) return false;
        p = p.prevZ;
      }
      while (n && n.z <= maxZ) {
        if (n.x >= x0 && n.x <= x1 && n.y >= y0 && n.y <= y1 && n !== a && n !== c &&
            pointInTriangle(ax, ay, bx, by, cx, cy, n.x, n.y) && area(n.prev, n, n.next) >= 0) return false;
        n = n.nextZ;
      }
      return true;
    }
    function cureLocalIntersections(start, triangles) {
      var p = start;
      do {
        var a = p.prev, b = p.next.next;
        if (!equals(a, b) && intersects(a, p, p.next, b) && locallyInside(a, b) && locallyInside(b, a)) {
          triangles.push(a.i / 2 | 0, p.i / 2 | 0, b.i / 2 | 0);
          removeNode(p); removeNode(p.next);
          p = start = b;
        }
        p = p.next;
      } while (p !== start);
      return filterPoints(p);
    }
    function splitEarcut(start, triangles, minX, minY, invSize) {
      var a = start;
      do {
        var b = a.next.next;
        while (b !== a.prev) {
          if (a.i !== b.i && isValidDiagonal(a, b)) {
            var c = splitPolygon(a, b);
            a = filterPoints(a, a.next);
            c = filterPoints(c, c.next);
            earcutLinked(a, triangles, minX, minY, invSize, 0);
            earcutLinked(c, triangles, minX, minY, invSize, 0);
            return;
          }
          b = b.next;
        }
        a = a.next;
      } while (a !== start);
    }
    function eliminateHoles(data, holeIndices, outerNode) {
      var queue = [], i, len, start, end, list;
      for (i = 0, len = holeIndices.length; i < len; i++) {
        start = holeIndices[i] * 2;
        end = i < len - 1 ? holeIndices[i + 1] * 2 : data.length;
        list = linkedList(data, start, end, false);
        if (!list) continue;
        if (list === list.next) list.steiner = true;
        queue.push(getLeftmost(list));
      }
      queue.sort(function(a, b) { return a.x - b.x; });
      for (i = 0; i < queue.length; i++) outerNode = eliminateHole(queue[i], outerNode);
      return outerNode;
    }
    function eliminateHole(hole, outerNode) {
      var bridge = findHoleBridge(hole, outerNode);
      if (!bridge) return outerNode;
      var bridgeReverse = splitPolygon(bridge, hole);
      filterPoints(bridgeReverse, bridgeReverse.next);
      return filterPoints(bridge, bridge.next);
    }
    function findHoleBridge(hole, outerNode) {
      var p = outerNode, hx = hole.x, hy = hole.y, qx = -Infinity, m;
      do {
        if (hy <= p.y && hy >= p.next.y && p.next.y !== p.y) {
          var x = p.x + (hy - p.y) * (p.next.x - p.x) / (p.next.y - p.y);
          if (x <= hx && x > qx) {
            qx = x;
            m = p.x < p.next.x ? p : p.next;
            if (x === hx) return m;
          }
        }
        p = p.next;
      } while (p !== outerNode);
      if (!m) return null;
      var stop = m, mx = m.x, my = m.y, tanMin = Infinity, tan;
      p = m;
      do {
        if (hx >= p.x && p.x >= mx && hx !== p.x &&
            pointInTriangle(hy < my ? hx : qx, hy, mx, my, hy < my ? qx : hx, hy, p.x, p.y)) {
          tan = Math.abs(hy - p.y) / (hx - p.x);
          if (locallyInside(p, hole) && (tan < tanMin || (tan === tanMin && (p.x > m.x || (p.x === m.x && sectorContainsSector(m, p)))))) {
            m = p; tanMin = tan;
          }
        }
        p = p.next;
      } while (p !== stop);
      return m;
    }
    function sectorContainsSector(m, p) { return area(m.prev, m, p.prev) < 0 && area(p.next, m, m.next) < 0; }
    function indexCurve(start, minX, minY, invSize) {
      var p = start;
      do {
        if (p.z === 0) p.z = zOrder(p.x, p.y, minX, minY, invSize);
        p.prevZ = p.prev; p.nextZ = p.next; p = p.next;
      } while (p !== start);
      p.prevZ.nextZ = null; p.prevZ = null;
      sortLinked(p);
    }
    function sortLinked(list) {
      var i, p, q, e, tail, numMerges, pSize, qSize, inSize = 1;
      do {
        p = list; list = null; tail = null; numMerges = 0;
        while (p) {
          numMerges++;
          q = p; pSize = 0;
          for (i = 0; i < inSize; i++) { pSize++; q = q.nextZ; if (!q) break; }
          qSize = inSize;
          while (pSize > 0 || (qSize > 0 && q)) {
            if (pSize !== 0 && (qSize === 0 || !q || p.z <= q.z)) { e = p; p = p.nextZ; pSize--; }
            else { e = q; q = q.nextZ; qSize--; }
            if (tail) tail.nextZ = e; else list = e;
            e.prevZ = tail; tail = e;
          }
          p = q;
        }
        tail.nextZ = null;
        inSize *= 2;
      } while (numMerges > 1);
      return list;
    }
    function zOrder(x, y, minX, minY, invSize) {
      x = (x - minX) * invSize | 0; y = (y - minY) * invSize | 0;
      x = (x | (x << 8)) & 0x00FF00FF; x = (x | (x << 4)) & 0x0F0F0F0F; x = (x | (x << 2)) & 0x33333333; x = (x | (x << 1)) & 0x55555555;
      y = (y | (y << 8)) & 0x00FF00FF; y = (y | (y << 4)) & 0x0F0F0F0F; y = (y | (y << 2)) & 0x33333333; y = (y | (y << 1)) & 0x55555555;
      return x | (y << 1);
    }
    function getLeftmost(start) {
      var p = start, leftmost = start;
      do { if (p.x < leftmost.x || (p.x === leftmost.x && p.y < leftmost.y)) leftmost = p; p = p.next; } while (p !== start);
      return leftmost;
    }
    function pointInTriangle(ax, ay, bx, by, cx, cy, px, py) {
      return (cx - px) * (ay - py) >= (ax - px) * (cy - py) && (ax - px) * (by - py) >= (bx - px) * (ay - py) && (bx - px) * (cy - py) >= (cx - px) * (by - py);
    }
    function isValidDiagonal(a, b) {
      return a.next.i !== b.i && a.prev.i !== b.i && !intersectsPolygon(a, b) &&
        (locallyInside(a, b) && locallyInside(b, a) && middleInside(a, b) && (area(a.prev, a, b.prev) || area(a, b.prev, b)) ||
         equals(a, b) && area(a.prev, a, a.next) > 0 && area(b.prev, b, b.next) > 0);
    }
    function area(p, q, r) { return (q.y - p.y) * (r.x - q.x) - (q.x - p.x) * (r.y - q.y); }
    function equals(p1, p2) { return p1.x === p2.x && p1.y === p2.y; }
    function intersects(p1, q1, p2, q2) {
      var o1 = sign(area(p1, q1, p2)), o2 = sign(area(p1, q1, q2)), o3 = sign(area(p2, q2, p1)), o4 = sign(area(p2, q2, q1));
      if (o1 !== o2 && o3 !== o4) return true;
      if (o1 === 0 && onSegment(p1, p2, q1)) return true;
      if (o2 === 0 && onSegment(p1, q2, q1)) return true;
      if (o3 === 0 && onSegment(p2, p1, q2)) return true;
      if (o4 === 0 && onSegment(p2, q1, q2)) return true;
      return false;
    }
    function onSegment(p, q, r) { return q.x <= Math.max(p.x, r.x) && q.x >= Math.min(p.x, r.x) && q.y <= Math.max(p.y, r.y) && q.y >= Math.min(p.y, r.y); }
    function sign(v) { return v > 0 ? 1 : v < 0 ? -1 : 0; }
    function intersectsPolygon(a, b) {
      var p = a;
      do {
        if (p.i !== a.i && p.next.i !== a.i && p.i !== b.i && p.next.i !== b.i && intersects(p, p.next, a, b)) return true;
        p = p.next;
      } while (p !== a);
      return false;
    }
    function locallyInside(a, b) {
      return area(a.prev, a, a.next) < 0 ? area(a, b, a.next) >= 0 && area(a, a.prev, b) >= 0 : area(a, b, a.prev) < 0 || area(a, a.next, b) < 0;
    }
    function middleInside(a, b) {
      var p = a, inside = false, px = (a.x + b.x) / 2, py = (a.y + b.y) / 2;
      do {
        if (((p.y > py) !== (p.next.y > py)) && p.next.y !== p.y && (px < (p.next.x - p.x) * (py - p.y) / (p.next.y - p.y) + p.x)) inside = !inside;
        p = p.next;
      } while (p !== a);
      return inside;
    }
    function splitPolygon(a, b) {
      var a2 = new Node(a.i, a.x, a.y), b2 = new Node(b.i, b.x, b.y), an = a.next, bp = b.prev;
      a.next = b; b.prev = a;
      a2.next = an; an.prev = a2;
      b2.next = a2; a2.prev = b2;
      bp.next = b2; b2.prev = bp;
      return b2;
    }
    function insertNode(i, x, y, last) {
      var p = new Node(i, x, y);
      if (!last) { p.prev = p; p.next = p; }
      else { p.next = last.next; p.prev = last; last.next.prev = p; last.next = p; }
      return p;
    }
    function removeNode(p) {
      p.next.prev = p.prev; p.prev.next = p.next;
      if (p.prevZ) p.prevZ.nextZ = p.nextZ;
      if (p.nextZ) p.nextZ.prevZ = p.prevZ;
    }
    function Node(i, x, y) { this.i = i; this.x = x; this.y = y; this.prev = null; this.next = null; this.z = 0; this.prevZ = null; this.nextZ = null; this.steiner = false; }
    function signedArea(data, start, end) {
      var sum = 0;
      for (var i = start, j = end - 2; i < end; i += 2) { sum += (data[j] - data[i]) * (data[i + 1] + data[j + 1]); j = i; }
      return sum;
    }

    // ---- shapes to triangles ----
    // One ring's points relative to (ox, oy), thinned the way the page's decimateRing() does it (snapped to an eps grid,
    // repeats and there-and-back spikes dropped), so neighbouring shapes' coarse triangles still meet edge to edge.
    function readRing(c, at, len, ox, oy, eps) {
      var j;
      if (eps > 0 && len >= 4) {
        var out = [], px = NaN, py = NaN;
        for (j = 0; j < len; j++) {
          var x = Math.round(c[at + 2 * j] / eps) * eps, y = Math.round(c[at + 2 * j + 1] / eps) * eps;
          if (x === px && y === py) continue;
          px = x; py = y;
          var m = out.length;
          if (m >= 4 && out[m - 4] === x - ox && out[m - 3] === y - oy) { out.length = m - 2; continue; }
          out.push(x - ox, y - oy);
        }
        if (out.length >= 8) {
          var a0 = 0, a1 = 0, q;   // the same area check as decimateRing: a ring that collapsed keeps its full outline
          for (q = 0; q + 1 < len; q++) a0 += c[at + 2 * q] * c[at + 2 * q + 3] - c[at + 2 * q + 2] * c[at + 2 * q + 1];
          for (q = 0; q + 3 < out.length; q += 2) a1 += out[q] * out[q + 3] - out[q + 2] * out[q + 1];
          if (Math.abs(a1) >= 0.5 * Math.abs(a0)) return out;
        }
      }
      var full = new Array(2 * len);
      for (j = 0; j < len; j++) { full[2 * j] = c[at + 2 * j] - ox; full[2 * j + 1] = c[at + 2 * j + 1] - oy; }
      return full;
    }
    function inRing(x, y, pts) {
      var inside = false;
      for (var i = 0, j = pts.length - 2; i < pts.length; j = i, i += 2) {
        var yi = pts[i + 1], yj = pts[j + 1];
        if ((yi > y) !== (yj > y) && x < (pts[j] - pts[i]) * (y - yi) / (yj - yi) + pts[i]) inside = !inside;
      }
      return inside;
    }
    // A ring lies inside another when most of three sample points do (a shared corner alone could go either way).
    function ringInside(inner, outer) {
      var n = inner.length / 2, votes = 0, k;
      var samples = [0, Math.floor(n / 3), Math.floor(2 * n / 3)];
      for (k = 0; k < 3; k++) {
        var a = samples[k], b = (a + 1) % n;
        if (inRing((inner[2 * a] + inner[2 * b]) / 2, (inner[2 * a + 1] + inner[2 * b + 1]) / 2, outer)) votes++;
      }
      return votes >= 2;
    }
    // Triangles for one shape with the canvas's non-zero fill rule: which side of each ring is filled follows from the
    // rings' directions and how they nest, so holes, islands in holes and badly oriented rings come out as on the 2D canvas.
    function triangulateShape(rings) {
      var info = [], i, j, k;
      for (i = 0; i < rings.length; i++) {
        var r = rings[i];
        if (r.length >= 4 && r[0] === r[r.length - 2] && r[1] === r[r.length - 1]) r = r.slice(0, -2);
        if (r.length < 6) continue;
        var a2 = 0, x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
        for (j = 0, k = r.length - 2; j < r.length; k = j, j += 2) {
          a2 += r[k] * r[j + 1] - r[j] * r[k + 1];
          if (r[j] < x0) x0 = r[j]; if (r[j] > x1) x1 = r[j];
          if (r[j + 1] < y0) y0 = r[j + 1]; if (r[j + 1] > y1) y1 = r[j + 1];
        }
        if (a2 === 0) continue;
        info.push({ pts: r, abs: Math.abs(a2) / 2, w: a2 > 0 ? 1 : -1, box: [x0, y0, x1, y1], parents: [], holes: [] });
      }
      info.sort(function(p, q) { return q.abs - p.abs; });
      for (i = 0; i < info.length; i++) {
        var bi = info[i].box, win = info[i].w;
        for (j = 0; j < i; j++) {
          var bj = info[j].box;
          if (bi[0] < bj[0] || bi[1] < bj[1] || bi[2] > bj[2] || bi[3] > bj[3]) continue;
          if (ringInside(info[i].pts, info[j].pts)) { info[i].parents.push(j); win += info[j].w; }
        }
        info[i].fillIn = win !== 0;
        info[i].fillOut = (win - info[i].w) !== 0;
      }
      var outers = [];
      for (i = 0; i < info.length; i++) {
        var it = info[i];
        if (it.fillIn && !it.fillOut) outers.push(it);
        else if (!it.fillIn && it.fillOut) {
          for (j = it.parents.length - 1; j >= 0; j--) {   // the smallest ring around it that starts a filled area
            var par = info[it.parents[j]];
            if (par.fillIn && !par.fillOut) { par.holes.push(it); break; }
          }
        }
      }
      var pos = [], idx = [], rl = [], expected = 0, got = 0;   // rl: the length of each ring in pos, in order (for the outlines)
      for (i = 0; i < outers.length; i++) {
        var o = outers[i], data = o.pts.slice(), holeIdx = [];
        rl.push(o.pts.length / 2);
        expected += o.abs;
        for (j = 0; j < o.holes.length; j++) {
          holeIdx.push(data.length / 2);
          rl.push(o.holes[j].pts.length / 2);
          for (k = 0; k < o.holes[j].pts.length; k++) data.push(o.holes[j].pts[k]);
          expected -= o.holes[j].abs;
        }
        var tri = earcut(data, holeIdx), base = pos.length / 2;
        for (k = 0; k < data.length; k++) pos.push(data[k]);
        for (k = 0; k < tri.length; k += 3) {
          var ta = tri[k] * 2, tb = tri[k + 1] * 2, tc = tri[k + 2] * 2;
          got += Math.abs((data[tb] - data[ta]) * (data[tc + 1] - data[ta + 1]) - (data[tc] - data[ta]) * (data[tb + 1] - data[ta + 1])) / 2;
          idx.push(base + tri[k], base + tri[k + 1], base + tri[k + 2]);
        }
      }
      return { pos: pos, idx: idx, rl: rl, bad: expected > 0 && Math.abs(got - expected) > expected * 0.01 + 1e-9 };
    }
    // A job: n shapes, each with its rings' points (in map units) and the origin its triangles are measured from.
    // Returns, for each detail level, the points (float32, relative to the origin) and triangle corners of every shape.
    return function triangulateBatch(job) {
      var n = job.n, out = { id: job.id, lods: [], bad: new Uint8Array(n) };
      for (var L = 0; L < job.eps.length; L++) {
        var vcount = new Int32Array(n), icount = new Int32Array(n), rcount = new Int32Array(n), pos = [], idx = [], rls = [], ringAt = 0, coordAt = 0;
        for (var s = 0; s < n; s++) {
          var rc = job.ringCounts[s], ox = job.origins[2 * s], oy = job.origins[2 * s + 1], rings = [];
          for (var r = 0; r < rc; r++) {
            var len = job.ringLens[ringAt + r];
            rings.push(readRing(job.coords, coordAt, len, ox, oy, job.eps[L]));
            coordAt += 2 * len;
          }
          ringAt += rc;
          var t = triangulateShape(rings);
          if (t.bad) out.bad[s] = 1;
          vcount[s] = t.pos.length / 2; icount[s] = t.idx.length; rcount[s] = t.rl.length;
          for (var rr = 0; rr < t.rl.length; rr++) rls.push(t.rl[rr]);
          for (var p = 0; p < t.pos.length; p++) pos.push(t.pos[p]);
          for (var q = 0; q < t.idx.length; q++) idx.push(t.idx[q]);
        }
        out.lods.push({ vcount: vcount, icount: icount, rcount: rcount, rlens: new Int32Array(rls), pos: new Float32Array(pos), idx: new Uint32Array(idx) });
      }
      return out;
    };
  }

  function glSetup() {
    glr = { ok: false };
    var bm = null, gc = null;
    try {
      var stage = canvas.parentNode;
      bm = document.createElement('canvas'); gc = document.createElement('canvas');
      [bm, gc].forEach(function(c, i) {
        c.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;pointer-events:none;display:none;z-index:' + i;
        c.setAttribute('aria-hidden', 'true');
        stage.insertBefore(c, canvas);
      });
      canvas.style.position = 'relative'; canvas.style.zIndex = '2';   // the 2D map canvas stays on top of both (and takes the pointer)
      hoverCanvas.style.zIndex = '3';
      var gl = gc.getContext('webgl2', { antialias: false, alpha: true, premultipliedAlpha: true, depth: false, stencil: false,
                                         preserveDrawingBuffer: false, powerPreference: 'high-performance' });
      if (!gl) throw new Error('WebGL2 is not available on this computer');
      var vs = '#version 300 es\n' +
        'precision highp float; precision highp int; precision highp sampler2D;\n' +
        'layout(location=0) in vec2 aPos; layout(location=1) in uint aId;\n' +
        'uniform vec2 uOffset; uniform float uScale; uniform vec2 uViewport; uniform int uPass; uniform float uFaint; uniform float uFlip;\n' +
        'uniform sampler2D uColor; uniform sampler2D uFlag;\n' +
        'flat out vec4 vColor;\n' +
        'void main() {\n' +
        '  ivec2 t = ivec2(int(aId % 2048u), int(aId / 2048u));\n' +
        '  int f = int(texelFetch(uFlag, t, 0).r * 255.0 + 0.5) & 7;\n' +
        '  if (f == 0 || (uPass != 0 && f != uPass)) { gl_Position = vec4(2.0, 2.0, 2.0, 1.0); vColor = vec4(0.0); return; }\n' +
        '  vec4 c = texelFetch(uColor, t, 0);\n' +
        '  float a = c.a * (f == 1 ? uFaint : 1.0);\n' +
        '  vColor = vec4(c.rgb * a, a);\n' +
        '  vec2 p = aPos * uScale + uOffset;\n' +
        '  gl_Position = vec4(p.x / uViewport.x * 2.0 - 1.0, uFlip * (1.0 - p.y / uViewport.y * 2.0), 0.0, 1.0);\n' +
        '}\n';
      var fs = '#version 300 es\nprecision highp float;\nflat in vec4 vColor;\nout vec4 o;\nvoid main() { o = vColor; }\n';
      function compile(type, src) {
        var sh = gl.createShader(type);
        gl.shaderSource(sh, src); gl.compileShader(sh);
        if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) throw new Error('shader: ' + gl.getShaderInfoLog(sh));
        return sh;
      }
      var prog = gl.createProgram();
      gl.attachShader(prog, compile(gl.VERTEX_SHADER, vs));
      gl.attachShader(prog, compile(gl.FRAGMENT_SHADER, fs));
      gl.linkProgram(prog);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) throw new Error('shader link: ' + gl.getProgramInfoLog(prog));
      var u = {};
      ['uOffset', 'uScale', 'uViewport', 'uPass', 'uFaint', 'uFlip', 'uColor', 'uFlag'].forEach(function(nm) { u[nm] = gl.getUniformLocation(prog, nm); });
      // Lines: each segment is a rectangle around it (one instance, six corners), and the fragment shader keeps the
      // pixels within half the width of the segment (round ends, so joins come out round), with a soft edge.
      var lvs = '#version 300 es\n' +
        'precision highp float; precision highp int; precision highp sampler2D;\n' +
        'layout(location=0) in vec4 aSeg; layout(location=1) in uint aId;\n' +
        'uniform vec2 uOffset; uniform float uScale; uniform vec2 uViewport; uniform float uHalf; uniform int uUseId;\n' +
        'uniform sampler2D uFlag;\n' +
        'out vec2 vLocal; flat out float vLen;\n' +
        'void main() {\n' +
        '  if (uUseId == 1) {\n' +
        '    ivec2 t = ivec2(int(aId % 2048u), int(aId / 2048u));\n' +
        '    int f = int(texelFetch(uFlag, t, 0).r * 255.0 + 0.5);\n' +
        '    if (f < 8) { gl_Position = vec4(2.0, 2.0, 2.0, 1.0); vLocal = vec2(0.0); vLen = 0.0; return; }\n' +
        '  }\n' +
        '  vec2 p0 = aSeg.xy * uScale + uOffset, p1 = aSeg.zw * uScale + uOffset;\n' +
        '  vec2 d = p1 - p0; float len = length(d);\n' +
        '  vec2 dir = len > 1e-6 ? d / len : vec2(1.0, 0.0); vec2 nrm = vec2(-dir.y, dir.x);\n' +
        '  int v = gl_VertexID;\n' +
        '  float cx = (v == 1 || v == 2 || v == 4) ? 1.0 : -1.0;\n' +
        '  float cy = (v == 2 || v == 4 || v == 5) ? 1.0 : -1.0;\n' +
        '  float r = uHalf + 1.0;\n' +
        '  vec2 p = (cx < 0.0 ? p0 - dir * r : p1 + dir * r) + nrm * (cy * r);\n' +
        '  vLocal = vec2(cx < 0.0 ? -r : len + r, cy * r); vLen = len;\n' +
        '  gl_Position = vec4(p.x / uViewport.x * 2.0 - 1.0, 1.0 - p.y / uViewport.y * 2.0, 0.0, 1.0);\n' +
        '}\n';
      var lfs = '#version 300 es\nprecision highp float;\n' +
        'in vec2 vLocal; flat in float vLen; uniform vec3 uLineColor; uniform float uHalf; out vec4 o;\n' +
        'void main() {\n' +
        '  float dx = max(max(-vLocal.x, vLocal.x - vLen), 0.0);\n' +
        '  float a = clamp(uHalf + 0.5 - length(vec2(dx, vLocal.y)), 0.0, 1.0);\n' +
        '  if (a <= 0.0) discard;\n' +
        '  o = vec4(uLineColor * a, a);\n' +
        '}\n';
      var lineProg = gl.createProgram();
      gl.attachShader(lineProg, compile(gl.VERTEX_SHADER, lvs));
      gl.attachShader(lineProg, compile(gl.FRAGMENT_SHADER, lfs));
      gl.linkProgram(lineProg);
      if (!gl.getProgramParameter(lineProg, gl.LINK_STATUS)) throw new Error('line shader link: ' + gl.getProgramInfoLog(lineProg));
      var lu = {};
      ['uOffset', 'uScale', 'uViewport', 'uHalf', 'uUseId', 'uFlag', 'uLineColor'].forEach(function(nm) { lu[nm] = gl.getUniformLocation(lineProg, nm); });
      // Compositing: a whole-window triangle that lays a finished layer (shapes, or one set of lines) on the canvas
      // with that layer's opacity.
      var cvs = '#version 300 es\nprecision highp float;\nout vec2 vUv;\n' +
        'void main() { vec2 p = vec2(gl_VertexID == 1 ? 3.0 : -1.0, gl_VertexID == 2 ? 3.0 : -1.0); vUv = (p + 1.0) * 0.5; gl_Position = vec4(p, 0.0, 1.0); }\n';
      var cfs = '#version 300 es\nprecision highp float;\nin vec2 vUv; uniform sampler2D uTex; uniform float uAlpha; out vec4 o;\n' +
        'void main() { o = texture(uTex, vUv) * uAlpha; }\n';
      var compProg = gl.createProgram();
      gl.attachShader(compProg, compile(gl.VERTEX_SHADER, cvs));
      gl.attachShader(compProg, compile(gl.FRAGMENT_SHADER, cfs));
      gl.linkProgram(compProg);
      if (!gl.getProgramParameter(compProg, gl.LINK_STATUS)) throw new Error('compositing shader link: ' + gl.getProgramInfoLog(compProg));
      var cu = { uTex: gl.getUniformLocation(compProg, 'uTex'), uAlpha: gl.getUniformLocation(compProg, 'uAlpha') };
      glr = { ok: true, gl: gl, canvas: gc, bm: bm, bmCtx: bm.getContext('2d'), bmSnap: null, host: canvas, prog: prog, u: u,
              lineProg: lineProg, lu: lu, compProg: compProg, cu: cu, fb: {}, segCache: {},
              colorTex: gl.createTexture(), flagTex: gl.createTexture(), texRows: 0, col: null, flg: null,
              nextId: 0, gen: ++glGenSeq, base: null, chunks: [], grid: null, memberFor: null, memberLen: -1, memberVer: -1, triVer: 0, builtTriVer: -1,
              bad: [], cities: {}, workers: [], rr: 0, jobs: {}, jobSeq: 0, inFlight: 0, lastGL: false, shown: false, counts: [0, 0, 0, 0, 0] };
      [glr.colorTex, glr.flagTex].forEach(function(tex) {
        gl.bindTexture(gl.TEXTURE_2D, tex);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      });
      gc.addEventListener('webglcontextlost', function(e) {
        e.preventDefault();
        glFailReason = 'the graphics card reset (WebGL context lost); drawing on the 2D canvas until it comes back';
        glShow(false);
        if (glr) glr.ok = false;
      });
      gc.addEventListener('webglcontextrestored', function() {
        // Start again on a fresh canvas; the triangles kept on the shapes are reused, so this is quick.
        glTeardown();
        paintPending = true; queueFrame();
      });
      glStartWorkers();
    } catch (err) {
      glFailReason = String(err && err.message || err);
      if (window.console) console.warn('GPU drawing unavailable: ' + glFailReason);
      [bm, gc].forEach(function(c) { if (c && c.parentNode) c.parentNode.removeChild(c); });
      glr = { ok: false };
    }
    return glr;
  }
  function glTeardown() {
    if (glr && glr.workers) glr.workers.forEach(function(w) { try { w.terminate(); } catch (err) {} });
    if (glr && glr.canvas && glr.canvas.parentNode) glr.canvas.parentNode.removeChild(glr.canvas);
    if (glr && glr.bm && glr.bm.parentNode) glr.bm.parentNode.removeChild(glr.bm);
    shapes.forEach(function(s) { s._glQueued = null; });
    glr = null;
  }
  function glStartWorkers() {
    var n = Math.max(1, Math.min(4, (navigator.hardwareConcurrency || 2) - 2));
    try {
      var src = 'var triangulateBatch = (' + glTriFactory.toString() + ')();\n' +
        'self.onmessage = function(e) { var r = triangulateBatch(e.data), t = [r.bad.buffer];\n' +
        '  r.lods.forEach(function(l) { t.push(l.vcount.buffer, l.icount.buffer, l.rcount.buffer, l.rlens.buffer, l.pos.buffer, l.idx.buffer); });\n' +
        '  self.postMessage(r, t); };\n';
      var url = URL.createObjectURL(new Blob([src], { type: 'text/javascript' }));
      for (var i = 0; i < n; i++) {
        var w = new Worker(url);
        w.onmessage = function(e) { glJobDone(e.data); };
        w.onerror = function(e) { glWorkerFailed(e && e.message); };
        glr.workers.push(w);
      }
    } catch (err) {
      glr.workers = [];   // no workers: the triangles are made on the page, a batch at a time between frames
    }
  }
  function glWorkerFailed(msg) {
    if (!glr || !glr.workers.length) return;
    if (window.console) console.warn('GPU triangle worker failed (' + msg + '); making triangles on the page instead');
    glr.workers.forEach(function(w) { try { w.terminate(); } catch (err) {} });
    glr.workers = [];
    var pending = Object.keys(glr.jobs).map(function(k) { return glr.jobs[k]; });
    glr.jobs = {}; glr.inFlight = 0;
    pending.forEach(function(j) { j.list.forEach(function(s) { s._glQueued = null; }); });   // queued again on the next frame
  }
  var glLocalTri = null;
  // Sends shapes (or city outlines) off to be cut into triangles.
  function glQueue(list) {
    for (var b = 0; b < list.length; b += GL_BATCH) {
      var part = list.slice(b, b + GL_BATCH), n = part.length, ringTotal = 0, coordTotal = 0, i, r;
      var ringsOf = part.map(function(s) { return s._glSrc || s.displayRings || s.rings; });
      for (i = 0; i < n; i++) { ringTotal += ringsOf[i].length; for (r = 0; r < ringsOf[i].length; r++) coordTotal += 2 * ringsOf[i][r].length; }
      var job = { id: ++glr.jobSeq, n: n, eps: [0, LOD_EPS[1]], origins: new Float64Array(2 * n), ringCounts: new Int32Array(n),
                  ringLens: new Int32Array(ringTotal), coords: new Float64Array(coordTotal) };
      var ra = 0, ca = 0;
      for (i = 0; i < n; i++) {
        var s = part[i], rings = ringsOf[i], box = s._glBox || s.bbox;
        job.origins[2 * i] = isFinite(box[0]) ? box[0] : 0; job.origins[2 * i + 1] = isFinite(box[1]) ? box[1] : 0;
        job.ringCounts[i] = rings.length;
        for (r = 0; r < rings.length; r++) {
          var ring = rings[r];
          job.ringLens[ra++] = ring.length;
          for (var p = 0; p < ring.length; p++) { job.coords[ca++] = ring[p][0]; job.coords[ca++] = ring[p][1]; }
        }
        s._glQueued = rings;
      }
      glr.jobs[job.id] = { list: part, rings: ringsOf };
      glr.inFlight++;
      if (glr.workers.length) {
        glr.workers[glr.rr++ % glr.workers.length].postMessage(job, [job.origins.buffer, job.ringCounts.buffer, job.ringLens.buffer, job.coords.buffer]);
      } else {
        (function(j) {
          setTimeout(function() {
            if (!glLocalTri) glLocalTri = glTriFactory();
            glJobDone(glLocalTri(j));
          }, 0);
        })(job);
      }
    }
  }
  function glJobDone(res) {
    if (!glr || !glr.jobs[res.id]) return;
    var job = glr.jobs[res.id];
    delete glr.jobs[res.id];
    glr.inFlight--;
    var vo = [0, 0], io = [0, 0], ro = [0, 0];
    for (var i = 0; i < job.list.length; i++) {
      var s = job.list[i], lods = [];
      for (var L = 0; L < res.lods.length; L++) {
        var l = res.lods[L], vc = l.vcount[i], ic = l.icount[i], rc = l.rcount[i];
        lods.push({ pos: l.pos.subarray(2 * vo[L], 2 * (vo[L] + vc)), idx: l.idx.subarray(io[L], io[L] + ic), rl: l.rlens.subarray(ro[L], ro[L] + rc) });
        vo[L] += vc; io[L] += ic; ro[L] += rc;
      }
      if (s._glQueued !== job.rings[i]) continue;   // its outline changed meanwhile: a newer job is on its way
      var box = s._glBox || s.bbox;
      s._glTri = { rings: job.rings[i], ox: isFinite(box[0]) ? box[0] : 0, oy: isFinite(box[1]) ? box[1] : 0, lods: lods, bad: !!res.bad[i] };
      s._glQueued = null;
      if (s._glCity) glBuildCity(s);
    }
    glr.triVer++;
    paintPending = true; queueFrame();
  }

  // ---- the grid of pieces ----
  function glMakeVao(pos, ids, idx) {
    var gl = glr.gl, vao = gl.createVertexArray(), bufs = [gl.createBuffer(), gl.createBuffer(), gl.createBuffer()];
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, bufs[0]); gl.bufferData(gl.ARRAY_BUFFER, pos, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
    gl.bindBuffer(gl.ARRAY_BUFFER, bufs[1]); gl.bufferData(gl.ARRAY_BUFFER, ids, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(1); gl.vertexAttribIPointer(1, 1, gl.UNSIGNED_INT, 0, 0);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, bufs[2]); gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, idx, gl.STATIC_DRAW);
    gl.bindVertexArray(null);
    gl.bindBuffer(gl.ARRAY_BUFFER, null);
    return { vao: vao, bufs: bufs, count: idx.length };
  }
  function glFreeVao(m) {
    if (!m) return;
    var gl = glr.gl;
    gl.deleteVertexArray(m.vao);
    m.bufs.forEach(function(b) { gl.deleteBuffer(b); });
  }
  // One piece's triangles at both detail levels, gathered from its shapes into one set of buffers.
  function glBuildChunk(ch) {
    for (var L = 0; L < 2; L++) {
      glFreeVao(ch.lod[L]); ch.lod[L] = null;
      var V = 0, I = 0, i, k, s, t;
      for (i = 0; i < ch.shapes.length; i++) { t = ch.shapes[i]._glTri.lods[L]; V += t.pos.length / 2; I += t.idx.length; }
      if (!I) continue;
      var pos = new Float32Array(2 * V), ids = new Uint32Array(V), idx = new Uint32Array(I), v = 0, n = 0;
      for (i = 0; i < ch.shapes.length; i++) {
        s = ch.shapes[i]; t = s._glTri.lods[L];
        var dx = s._glTri.ox - ch.ox, dy = s._glTri.oy - ch.oy, nv = t.pos.length / 2, id = s._glId;
        for (k = 0; k < nv; k++) { pos[2 * (v + k)] = t.pos[2 * k] + dx; pos[2 * (v + k) + 1] = t.pos[2 * k + 1] + dy; ids[v + k] = id; }
        for (k = 0; k < t.idx.length; k++) idx[n + k] = t.idx[k] + v;
        v += nv; n += t.idx.length;
      }
      ch.lod[L] = glMakeVao(pos, ids, idx);
    }
    glBuildChunkLines(ch);
    ch.builtTris = ch.shapes.map(function(x) { return x._glTri; });
    ch.builtIds = ch.shapes.map(function(x) { return x._glId; });
  }
  function glResetGrid() {
    var g = glr;
    g.chunks.forEach(function(ch) { glFreeVao(ch.lod[0]); glFreeVao(ch.lod[1]); glFreeVao(ch.line[0]); glFreeVao(ch.line[1]); });
    g.chunks = [];
    g.base = base;
    var pad = 0.05, x0 = base.x - base.w * pad, y0 = base.y - base.h * pad;
    g.grid = { x0: x0, y0: y0, cw: base.w * (1 + 2 * pad) / GL_GRID, ch: base.h * (1 + 2 * pad) / GL_GRID };
    for (var cy = 0; cy < GL_GRID; cy++) {
      for (var cx = 0; cx < GL_GRID; cx++) {
        g.chunks.push({ ox: x0 + cx * g.grid.cw, oy: y0 + cy * g.grid.ch, shapes: [], builtTris: [], builtIds: [], lod: [null, null], line: [null, null], box: null });
      }
    }
    g.memberFor = null;
  }
  // Puts every shape in its piece (by the middle of its box) and rebuilds the pieces whose shapes or triangles changed.
  function glRebuildChunks() {
    var g = glr, gr = g.grid, lists = [], i, s, b;
    for (i = 0; i < g.chunks.length; i++) lists.push([]);
    var bad = [];
    for (i = 0; i < shapes.length; i++) {
      s = shapes[i]; b = s.bbox;
      if (s._glTri.bad) { bad.push(s); continue; }
      var cx = Math.floor(((b[0] + b[2]) / 2 - gr.x0) / gr.cw), cy = Math.floor(((b[1] + b[3]) / 2 - gr.y0) / gr.ch);
      cx = !(cx >= 0) ? 0 : cx >= GL_GRID ? GL_GRID - 1 : cx;
      cy = !(cy >= 0) ? 0 : cy >= GL_GRID ? GL_GRID - 1 : cy;
      lists[cy * GL_GRID + cx].push(s);
    }
    g.bad = bad;
    bad.forEach(glBuildStencilShape);
    for (i = 0; i < g.chunks.length; i++) {
      var ch = g.chunks[i], list = lists[i], same = list.length === ch.builtTris.length;
      for (var ci = 0; ci < list.length; ci++) list[ci]._glChunk = i;
      for (var k = 0; same && k < list.length; k++) same = list[k]._glTri === ch.builtTris[k] && list[k]._glId === ch.builtIds[k];
      ch.shapes = list;
      if (!same) glBuildChunk(ch);
      var box = null;
      for (k = 0; k < list.length; k++) {
        b = list[k].bbox;
        if (!isFinite(b[0])) continue;
        if (!box) box = [b[0], b[1], b[2], b[3]];
        else { if (b[0] < box[0]) box[0] = b[0]; if (b[1] < box[1]) box[1] = b[1]; if (b[2] > box[2]) box[2] = b[2]; if (b[3] > box[3]) box[3] = b[3]; }
      }
      ch.box = box;
    }
  }
  // The few shapes the triangulator cannot cut cleanly (self-touching outlines and the like) are filled with the
  // stencil method instead, which follows the canvas's non-zero rule exactly for any outline: a fan of triangles per
  // ring counts the winding into the stencil buffer, then a rectangle over the shape colours where it is not zero.
  function glBuildStencilShape(s) {
    var R = s.displayRings || s.rings, st = s._glStencil;
    if (st && st.rings === R && st.gen === glr.gen && st.id === s._glId) return;
    if (st && st.gen === glr.gen) { glFreeVao(st.fan); glFreeVao(st.cover); glFreeVao(st.segs); }
    var b = s.bbox, ox = isFinite(b[0]) ? b[0] : 0, oy = isFinite(b[1]) ? b[1] : 0, pos = [], idx = [], rsz = [], r, i;
    for (r = 0; r < R.length; r++) {
      var ring = R[r], n = ring.length;
      if (n > 1 && ring[0][0] === ring[n - 1][0] && ring[0][1] === ring[n - 1][1]) n--;
      if (n < 3) continue;
      var base0 = pos.length / 2;
      rsz.push(n);
      for (i = 0; i < n; i++) pos.push(ring[i][0] - ox, ring[i][1] - oy);
      for (i = 1; i < n - 1; i++) idx.push(base0, base0 + i, base0 + i + 1);
    }
    var nv = pos.length / 2, ids = new Uint32Array(nv), w = isFinite(b[2]) ? b[2] - ox : 0, h = isFinite(b[3]) ? b[3] - oy : 0;
    for (i = 0; i < nv; i++) ids[i] = s._glId;
    var nseg = 0;
    for (i = 0; i < rsz.length; i++) nseg += rsz[i];
    var segs = null;
    if (nseg) {
      var seg = new Float32Array(4 * nseg), sid = new Uint32Array(nseg);
      glRingSegs(pos, rsz, 0, 0, s._glId, seg, sid, 0);
      segs = glMakeSegVao(seg, sid);
    }
    s._glStencil = {
      segs: segs,
      rings: R, gen: glr.gen, id: s._glId, ox: ox, oy: oy,
      fan: idx.length ? glMakeVao(new Float32Array(pos), ids, new Uint32Array(idx)) : null,
      cover: idx.length ? glMakeVao(new Float32Array([0, 0, w, 0, w, h, 0, h]), new Uint32Array([s._glId, s._glId, s._glId, s._glId]), new Uint32Array([0, 1, 2, 0, 2, 3])) : null
    };
  }
  // Draws the stencil-method shapes whose pass passes the test (uses the bound program and uniforms).
  function glDrawStencilShapes(total, tx, ty, vx0, vx1, vy0, vy1, wantFlag) {
    var g = glr, gl = g.gl, any = false;
    for (var i = 0; i < g.bad.length; i++) {
      var s = g.bad[i], st = s._glStencil, b = s.bbox;
      if (!st || !st.fan || st.gen !== g.gen || (wantFlag && !wantFlag(g.flg[s._glId] & 7))) continue;
      if (b[2] < vx0 || b[0] > vx1 || b[3] < vy0 || b[1] > vy1) continue;
      if (!any) { any = true; gl.enable(gl.STENCIL_TEST); gl.uniform1i(g.u.uPass, 0); }
      gl.uniform2f(g.u.uOffset, st.ox * total + tx, st.oy * total + ty);
      gl.colorMask(false, false, false, false);
      gl.stencilFunc(gl.ALWAYS, 0, 0xff);
      gl.stencilOpSeparate(gl.FRONT, gl.KEEP, gl.KEEP, gl.INCR_WRAP);
      gl.stencilOpSeparate(gl.BACK, gl.KEEP, gl.KEEP, gl.DECR_WRAP);
      gl.bindVertexArray(st.fan.vao);
      gl.drawElements(gl.TRIANGLES, st.fan.count, gl.UNSIGNED_INT, 0);
      gl.colorMask(true, true, true, true);
      gl.stencilFunc(gl.NOTEQUAL, 0, 0xff);
      gl.stencilOp(gl.ZERO, gl.ZERO, gl.ZERO);   // colours and clears the stencil in one go
      gl.bindVertexArray(st.cover.vao);
      gl.drawElements(gl.TRIANGLES, st.cover.count, gl.UNSIGNED_INT, 0);
    }
    if (any) gl.disable(gl.STENCIL_TEST);
  }
  // True when every shape has its triangles and the pieces are up to date (otherwise the frame is drawn in 2D).
  function glPrepareShapes() {
    var g = glr, n = shapes.length, missing = null, i, s, R;
    if (!n) return false;
    if (g.base !== base) glResetGrid();
    if (g.nextId > 4 * n + 65536) {   // ids are never reused while a map is open; start afresh once too many have piled up
      g.gen = ++glGenSeq; g.nextId = 0;
      for (var cn in g.cities) glFreeVao(g.cities[cn].mesh);
      g.cities = {};   // their ids were from the old numbering
    }
    for (i = 0; i < n; i++) {
      s = shapes[i];
      if (s._glGen !== g.gen) { s._glId = g.nextId++; s._glGen = g.gen; }
      R = s.displayRings || s.rings;
      if (!s._glTri || s._glTri.rings !== R) {
        if (s._glQueued !== R) (missing || (missing = [])).push(s);
        else if (!missing) missing = [];
      }
    }
    if (missing) { if (missing.length) glQueue(missing); return false; }
    if (g.memberFor !== shapes || g.memberLen !== n || g.memberVer !== shapeIndexVersion || g.builtTriVer !== g.triVer) {
      glRebuildChunks();
      g.memberFor = shapes; g.memberLen = n; g.memberVer = shapeIndexVersion; g.builtTriVer = g.triVer;
    }
    return true;
  }
  // City outlines for the city results colouring, made into triangles once each.
  function glPrepareCities() {
    var ready = true;
    for (var name in cityFillByName) {
      if (!cityPathByName[name] || !cityRingsByName[name] || !cityBoxByName[name]) continue;
      var c = glr.cities[name];
      if (c && c.rings === cityRingsByName[name] && c.mesh !== undefined) continue;
      if (!c || c.rings !== cityRingsByName[name]) {
        if (c) glFreeVao(c.mesh);
        c = glr.cities[name] = { _glCity: name, _glSrc: cityRingsByName[name], rings: cityRingsByName[name], _glBox: cityBoxByName[name], _glId: glr.nextId++, mesh: undefined };
        glQueue([c]);
      } else if (c.mesh === undefined && c._glQueued !== c._glSrc) glQueue([c]);   // its job was lost (a worker failed)
      ready = false;
    }
    return ready;
  }
  function glBuildCity(c) {
    if (!glr || !glr.ok) return;
    var t = c._glTri.lods[0], nv = t.pos.length / 2, ids = new Uint32Array(nv);
    for (var k = 0; k < nv; k++) ids[k] = c._glId;
    glFreeVao(c.mesh);
    c.mesh = t.idx.length ? glMakeVao(t.pos, ids, t.idx) : null;
  }

  // ---- lines ----
  // Line segments as instances: [x0, y0, x1, y1] per segment (map units, relative to an origin) and a shape id
  // (for the shapes' own outlines, whose visibility comes from the flag table; 0 otherwise).
  function glMakeSegVao(seg, ids) {
    var gl = glr.gl, vao = gl.createVertexArray(), bufs = [gl.createBuffer(), gl.createBuffer()];
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, bufs[0]); gl.bufferData(gl.ARRAY_BUFFER, seg, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 4, gl.FLOAT, false, 0, 0); gl.vertexAttribDivisor(0, 1);
    gl.bindBuffer(gl.ARRAY_BUFFER, bufs[1]); gl.bufferData(gl.ARRAY_BUFFER, ids, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(1); gl.vertexAttribIPointer(1, 1, gl.UNSIGNED_INT, 0, 0); gl.vertexAttribDivisor(1, 1);
    gl.bindVertexArray(null);
    gl.bindBuffer(gl.ARRAY_BUFFER, null);
    return { vao: vao, bufs: bufs, count: seg.length / 4 };
  }
  // A shape's outline segments from its triangulated points: rl holds each ring's point count, in order.
  function glRingSegs(pos, rl, dx, dy, id, seg, sid, q) {
    var r0 = 0;
    for (var j = 0; j < rl.length; j++) {
      var m = rl[j];
      for (var a = 0; a < m; a++) {
        var pa = 2 * (r0 + a), pb = 2 * (r0 + (a + 1) % m);
        seg[4 * q] = pos[pa] + dx; seg[4 * q + 1] = pos[pa + 1] + dy; seg[4 * q + 2] = pos[pb] + dx; seg[4 * q + 3] = pos[pb + 1] + dy;
        sid[q++] = id;
      }
      r0 += m;
    }
    return q;
  }
  function glBuildChunkLines(ch) {
    for (var L = 0; L < 2; L++) {
      glFreeVao(ch.line[L]); ch.line[L] = null;
      var S = 0, i, j, t;
      for (i = 0; i < ch.shapes.length; i++) { t = ch.shapes[i]._glTri.lods[L]; for (j = 0; j < t.rl.length; j++) S += t.rl[j]; }
      if (!S) continue;
      var seg = new Float32Array(4 * S), sid = new Uint32Array(S), q = 0;
      for (i = 0; i < ch.shapes.length; i++) {
        var s = ch.shapes[i];
        t = s._glTri.lods[L];
        q = glRingSegs(t.pos, t.rl, s._glTri.ox - ch.ox, s._glTri.oy - ch.oy, s._glId, seg, sid, q);
      }
      ch.line[L] = glMakeSegVao(seg, sid);
    }
  }
  // Line segments in map units ([x0, y0, x1, y1, ...]) sorted into the grid of pieces, each piece's relative to its
  // corner, so they stay exact at any zoom and the pieces off screen are skipped.
  function glSegGrid(flat) {
    var g = glr, gr = g.grid, n = flat.length / 4, G = GL_GRID, cellOf = new Int32Array(n), counts = new Int32Array(G * G), i;
    for (i = 0; i < n; i++) {
      var cx = Math.floor(((flat[4 * i] + flat[4 * i + 2]) / 2 - gr.x0) / gr.cw), cy = Math.floor(((flat[4 * i + 1] + flat[4 * i + 3]) / 2 - gr.y0) / gr.ch);
      cx = !(cx >= 0) ? 0 : cx >= G ? G - 1 : cx;
      cy = !(cy >= 0) ? 0 : cy >= G ? G - 1 : cy;
      cellOf[i] = cy * G + cx; counts[cellOf[i]]++;
    }
    var cells = {}, out = [];
    for (i = 0; i < n; i++) {
      var c = cellOf[i], cell = cells[c];
      if (!cell) {
        cell = cells[c] = { ox: gr.x0 + (c % G) * gr.cw, oy: gr.y0 + Math.floor(c / G) * gr.ch, seg: new Float32Array(4 * counts[c]), q: 0,
                            box: [Infinity, Infinity, -Infinity, -Infinity] };
        out.push(cell);
      }
      var x0 = flat[4 * i], y0 = flat[4 * i + 1], x1 = flat[4 * i + 2], y1 = flat[4 * i + 3], k = 4 * cell.q++;
      cell.seg[k] = x0 - cell.ox; cell.seg[k + 1] = y0 - cell.oy; cell.seg[k + 2] = x1 - cell.ox; cell.seg[k + 3] = y1 - cell.oy;
      var bx = cell.box;
      if (x0 < bx[0]) bx[0] = x0; if (x1 < bx[0]) bx[0] = x1; if (y0 < bx[1]) bx[1] = y0; if (y1 < bx[1]) bx[1] = y1;
      if (x0 > bx[2]) bx[2] = x0; if (x1 > bx[2]) bx[2] = x1; if (y0 > bx[3]) bx[3] = y0; if (y1 > bx[3]) bx[3] = y1;
    }
    out.forEach(function(cell) { cell.m = glMakeSegVao(cell.seg, new Uint32Array(cell.q)); cell.seg = null; });
    return { gen: g.gen, cells: out };
  }
  function glFreeGrid(grid) {
    if (grid && glr && grid.gen === glr.gen) grid.cells.forEach(function(c) { glFreeVao(c.m); });
  }
  // Rings or polylines ([[x, y], ...] each) as flat segments; closed: also join the last point to the first.
  function glPolySegs(polys, closed, flat) {
    flat = flat || [];
    for (var i = 0; i < polys.length; i++) {
      var p = polys[i], n = p.length;
      for (var j = 0; j + 1 < n; j++) flat.push(p[j][0], p[j][1], p[j + 1][0], p[j + 1][1]);
      if (closed && n > 2 && (p[0][0] !== p[n - 1][0] || p[0][1] !== p[n - 1][1])) flat.push(p[n - 1][0], p[n - 1][1], p[0][0], p[0][1]);
    }
    return flat;
  }
  // A line set made once and kept while its source is the same (county lines, city lines, the uploaded overlay,
  // the per-district border segments).
  function glCachedGrid(key, src, build) {
    var c = glr.segCache[key];
    if (c && c.src === src && c.grid.gen === glr.gen) return c.grid;
    if (c) glFreeGrid(c.grid);
    var grid = glSegGrid(build(src));
    glr.segCache[key] = { src: src, grid: grid };
    return grid;
  }
  // The finished frame's layers: the shapes (from glRenderShapes) at the shape opacity, then each set of lines.
  function glEnsureFrameFbos(w, h) {
    var g = glr, gl = g.gl, f = g.fb;
    if (f.w === w && f.h === h && f.shapesMs) return f;
    if (f.shapesMs) {
      [f.shapesMs, f.shapesRes, f.line].forEach(function(x) { gl.deleteFramebuffer(x); });
      [f.msColor, f.msStencil].forEach(function(x) { gl.deleteRenderbuffer(x); });
      [f.shapesTex, f.lineTex].forEach(function(x) { gl.deleteTexture(x); });
    }
    var samples = Math.min(4, gl.getParameter(gl.MAX_SAMPLES) || 0);
    function rb(fmt) {
      var r = gl.createRenderbuffer();
      gl.bindRenderbuffer(gl.RENDERBUFFER, r);
      gl.renderbufferStorageMultisample(gl.RENDERBUFFER, samples, fmt, w, h);
      return r;
    }
    function tex() {
      var t = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, t);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      return t;
    }
    function fbo(attach) {
      var b = gl.createFramebuffer();
      gl.bindFramebuffer(gl.FRAMEBUFFER, b);
      attach();
      if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) throw new Error('drawing layer framebuffer incomplete');
      return b;
    }
    f.msColor = rb(gl.RGBA8); f.msStencil = rb(gl.DEPTH24_STENCIL8);
    f.shapesMs = fbo(function() {
      gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.RENDERBUFFER, f.msColor);
      gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.DEPTH_STENCIL_ATTACHMENT, gl.RENDERBUFFER, f.msStencil);
    });
    f.shapesTex = tex();
    f.shapesRes = fbo(function() { gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, f.shapesTex, 0); });
    f.lineTex = tex();
    f.line = fbo(function() { gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, f.lineTex, 0); });
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.bindRenderbuffer(gl.RENDERBUFFER, null);
    f.w = w; f.h = h;
    return f;
  }
  function glComposite(texture, alpha) {
    var g = glr, gl = g.gl;
    gl.useProgram(g.compProg);
    gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_2D, texture); gl.uniform1i(g.cu.uTex, 2);
    gl.uniform1f(g.cu.uAlpha, alpha);
    gl.bindVertexArray(null);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }
  // One set of lines: drawn into the line layer keeping the strongest cover of each pixel (so overlapping segments
  // and round joins count once, as one canvas stroke would), then laid on the canvas with the set's opacity.
  // layer: { kind: 'unit' (the shapes' own outlines) or 'grid', grids: [...], color: CSS colour, alpha, width (device px) }
  function glDrawLineLayer(layer, total, tx, ty, cssScale, vx0, vx1, vy0, vy1) {
    var g = glr, gl = g.gl, f = g.fb, w = g.canvas.width, h = g.canvas.height;
    var half = Math.max(layer.width, 1) / 2, alpha = layer.alpha * Math.min(layer.width, 1);
    if (!(layer.width > 0) || !(alpha > 0)) return;
    var c = glColor(layer.color), pad = (half + 2) / total, i, j;
    gl.bindFramebuffer(gl.FRAMEBUFFER, f.line);
    gl.viewport(0, 0, w, h);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.blendEquation(gl.MAX);
    gl.blendFunc(gl.ONE, gl.ONE);
    gl.useProgram(g.lineProg);
    gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, g.flagTex); gl.uniform1i(g.lu.uFlag, 1);
    gl.uniform1f(g.lu.uScale, total);
    gl.uniform2f(g.lu.uViewport, w, h);
    gl.uniform1f(g.lu.uHalf, half);
    gl.uniform3f(g.lu.uLineColor, c[0] / 255, c[1] / 255, c[2] / 255);
    var x0 = vx0 - pad, x1 = vx1 + pad, y0 = vy0 - pad, y1 = vy1 + pad;
    function draw(m, ox, oy) {
      gl.uniform2f(g.lu.uOffset, ox * total + tx, oy * total + ty);
      gl.bindVertexArray(m.vao);
      gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, m.count);
    }
    if (layer.kind === 'unit') {
      gl.uniform1i(g.lu.uUseId, 1);
      var L = cssScale <= GL_COARSE_MAX ? 1 : 0;
      for (i = 0; i < g.chunks.length; i++) {
        var ch = g.chunks[i], b = ch.box;
        if (!b || !ch.line[L] || (g.chunkOutlined && !g.chunkOutlined[i]) || b[2] < x0 || b[0] > x1 || b[3] < y0 || b[1] > y1) continue;
        draw(ch.line[L], ch.ox, ch.oy);
      }
      for (i = 0; i < g.bad.length; i++) {
        var st = g.bad[i]._glStencil, bb = g.bad[i].bbox;
        if (!st || !st.segs || st.gen !== g.gen || bb[2] < x0 || bb[0] > x1 || bb[3] < y0 || bb[1] > y1) continue;
        draw(st.segs, st.ox, st.oy);
      }
    } else {
      gl.uniform1i(g.lu.uUseId, 0);
      for (j = 0; j < layer.grids.length; j++) {
        var grid = layer.grids[j];
        if (!grid || grid.gen !== g.gen) continue;
        for (i = 0; i < grid.cells.length; i++) {
          var cell = grid.cells[i], cb = cell.box;
          if (cb[2] < x0 || cb[0] > x1 || cb[3] < y0 || cb[1] > y1) continue;
          draw(cell.m, cell.ox, cell.oy);
        }
      }
    }
    gl.bindVertexArray(null);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.viewport(0, 0, w, h);
    gl.blendEquation(gl.FUNC_ADD);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    glComposite(f.lineTex, alpha);
  }
  // Puts the frame together on the GPU canvas: the shapes at the shape opacity, then the line sets in order.
  function glCompose(total, tx, ty, cssScale, vx0, vx1, vy0, vy1, layers) {
    var g = glr, gl = g.gl, w = g.canvas.width, h = g.canvas.height;
    if (g.attrsSerial === -1 && g.lastAttrArgs) {   // the border pictures borrowed the colour table: put the map's back
      glUploadAttrs(g.lastAttrArgs[0], g.lastAttrArgs[1]);
      g.attrsSerial = fullDrawSerial;
    }
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.viewport(0, 0, w, h);
    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.enable(gl.BLEND);
    gl.blendEquation(gl.FUNC_ADD);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    glComposite(g.fb.shapesTex, shapeAlpha);
    for (var i = 0; i < layers.length; i++) glDrawLineLayer(layers[i], total, tx, ty, cssScale, vx0, vx1, vy0, vy1);
  }
  // Whether a shape gets its own outline (the same tests as the 2D drawing in draw()).
  function glUnitOutlined(s, faintOn) {
    if (s.districtId !== null && !isDimmed(s) && !showsUnit(s)) return false;
    if (s.districtId === null && groupModeOn() && ((showCityResults && cityShown(s.city)) || showCountyResults || (showCityResults && unitInCityArea(s)))) return false;
    return !(faintOn && s.fill === NODATA_FAINT_FILL);
  }
  // ---- colours ----
  var glColorCache = new Map(), glColorCtx = null;
  function glColor(str) {
    var c = glColorCache.get(str);
    if (c) return c;
    if (!glColorCtx) glColorCtx = document.createElement('canvas').getContext('2d');
    glColorCtx.fillStyle = '#000000';
    glColorCtx.fillStyle = str;   // the canvas turns any CSS colour into #rrggbb or rgba(r, g, b, a)
    var v = glColorCtx.fillStyle, m;
    if (v.charAt(0) === '#') c = [parseInt(v.slice(1, 3), 16), parseInt(v.slice(3, 5), 16), parseInt(v.slice(5, 7), 16), 255];
    else if ((m = /rgba?\(([^)]+)\)/.exec(v))) {
      var p = m[1].split(',').map(function(x) { return parseFloat(x); });
      c = [p[0] | 0, p[1] | 0, p[2] | 0, p.length > 3 ? Math.round(p[3] * 255) : 255];
    } else c = [0, 0, 0, 255];
    if (glColorCache.size > 50000) glColorCache.clear();
    glColorCache.set(str, c);
    return c;
  }
  function glDistrictFill(k) {
    return districtColorMode === 'by-lean' ? districtLayerFill(districtStats[k] || { margin: null }) : districtColor(k);
  }
  // Each shape's colour and which pass draws it: 1 faint (no data in a sparse race), 2 its own colour, 3 a city's
  // results, 4 under its district's colour (drawn after the cities, as the district fill is on the 2D canvas).
  function glEnsureTex() {
    var g = glr, gl = g.gl, need = Math.max(1, Math.ceil(g.nextId / GL_TEX_W));
    if (need <= g.texRows) return;
    g.texRows = Math.max(need, Math.ceil(g.texRows * 1.5));
    g.col = new Uint8Array(4 * GL_TEX_W * g.texRows);
    g.flg = new Uint8Array(GL_TEX_W * g.texRows);
    gl.bindTexture(gl.TEXTURE_2D, g.colorTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, GL_TEX_W, g.texRows, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
    gl.bindTexture(gl.TEXTURE_2D, g.flagTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.R8, GL_TEX_W, g.texRows, 0, gl.RED, gl.UNSIGNED_BYTE, null);
  }
  function glSendTex() {
    var g = glr, gl = g.gl, rows = Math.max(1, Math.ceil(g.nextId / GL_TEX_W));
    gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
    gl.bindTexture(gl.TEXTURE_2D, g.colorTex);
    gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, GL_TEX_W, rows, gl.RGBA, gl.UNSIGNED_BYTE, g.col.subarray(0, 4 * GL_TEX_W * rows));
    gl.bindTexture(gl.TEXTURE_2D, g.flagTex);
    gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, GL_TEX_W, rows, gl.RED, gl.UNSIGNED_BYTE, g.flg.subarray(0, GL_TEX_W * rows));
  }
  function glUploadAttrs(faintOn, fillPaths) {
    var g = glr, i, ub = borderBase > 0;
    g.lastAttrArgs = [faintOn, fillPaths];
    glEnsureTex();
    var col = g.col, flg = g.flg, counts = g.counts, dcache = {};
    var outlined = g.chunkOutlined || (g.chunkOutlined = new Uint8Array(GL_GRID * GL_GRID));   // pieces with any outlined shape
    outlined.fill(0);
    flg.fill(0);
    counts[0] = counts[1] = counts[2] = counts[3] = counts[4] = 0;
    for (i = 0; i < shapes.length; i++) {
      var s = shapes[i], id = s._glId, k = s.districtId, rgba, f;
      if (k !== null && fillPaths[k] && !s.drawSelf && !isDimmed(s) && !showsUnit(s)) {
        rgba = dcache[k] || (dcache[k] = glColor(glDistrictFill(k)));
        f = 4;
      } else {
        rgba = glColor(s.fill);
        f = faintOn && s.fill === NODATA_FAINT_FILL ? 1 : 2;
      }
      col[4 * id] = rgba[0]; col[4 * id + 1] = rgba[1]; col[4 * id + 2] = rgba[2]; col[4 * id + 3] = rgba[3];
      var ol = ub && glUnitOutlined(s, faintOn);
      flg[id] = f | (ol ? 8 : 0); counts[f]++;
      if (ol && s._glChunk !== undefined) outlined[s._glChunk] = 1;
    }
    if (showCityResults) {
      for (var name in cityFillByName) {
        var c = g.cities[name];
        if (!c || !c.mesh || !cityPathByName[name]) continue;
        var cc = glColor(cityFillByName[name]);
        col[4 * c._glId] = cc[0]; col[4 * c._glId + 1] = cc[1]; col[4 * c._glId + 2] = cc[2]; col[4 * c._glId + 3] = cc[3];
        flg[c._glId] = 3; counts[3]++;
      }
    }
    glSendTex();
  }
  // ---- pictures for the district border tracing ----
  // The tracer needs a picture of the districts (each in a colour that encodes its number) and one of the unpainted
  // shapes beside them. Drawn here from the same triangles as the map and read back once: a few milliseconds where the
  // 2D canvas took 200-400 ms to fill the detailed district outlines.
  var BORDER_PIC_GL = true;   // false: draw the tracing pictures on the 2D canvas as before
  function glEnsurePicFbo(w, h) {
    var g = glr, gl = g.gl, p = g.pic;
    if (p && p.w === w && p.h === h) return p;
    var maxRb = gl.getParameter(gl.MAX_RENDERBUFFER_SIZE);
    if (w > maxRb || h > maxRb) throw new Error('border picture ' + w + 'x' + h + ' is larger than this graphics card allows (' + maxRb + ')');
    if (p) {
      [p.ms, p.res].forEach(function(f) { gl.deleteFramebuffer(f); });
      [p.msColor, p.msStencil, p.resColor].forEach(function(r) { gl.deleteRenderbuffer(r); });
    }
    // Smooth (antialiased) edges as on the 2D canvas, with fewer samples for a big picture to spare graphics memory.
    var samples = Math.min(w * h > 4e6 ? 2 : 4, gl.getParameter(gl.MAX_SAMPLES) || 0);
    p = g.pic = { w: w, h: h, bufs: p ? p.bufs : [] };
    function rb(fmt, ms) {
      var r = gl.createRenderbuffer();
      gl.bindRenderbuffer(gl.RENDERBUFFER, r);
      if (ms) gl.renderbufferStorageMultisample(gl.RENDERBUFFER, samples, fmt, w, h);
      else gl.renderbufferStorage(gl.RENDERBUFFER, fmt, w, h);
      return r;
    }
    p.msColor = rb(gl.RGBA8, true); p.msStencil = rb(gl.DEPTH24_STENCIL8, true); p.resColor = rb(gl.RGBA8, false);
    p.ms = gl.createFramebuffer();
    gl.bindFramebuffer(gl.FRAMEBUFFER, p.ms);
    gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.RENDERBUFFER, p.msColor);
    gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.DEPTH_STENCIL_ATTACHMENT, gl.RENDERBUFFER, p.msStencil);
    var ok1 = gl.checkFramebufferStatus(gl.FRAMEBUFFER) === gl.FRAMEBUFFER_COMPLETE;
    p.res = gl.createFramebuffer();
    gl.bindFramebuffer(gl.FRAMEBUFFER, p.res);
    gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.RENDERBUFFER, p.resColor);
    var ok2 = gl.checkFramebufferStatus(gl.FRAMEBUFFER) === gl.FRAMEBUFFER_COMPLETE;
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.bindRenderbuffer(gl.RENDERBUFFER, null);
    if (!ok1 || !ok2) { g.pic = null; throw new Error('border picture framebuffer incomplete'); }
    return p;
  }
  // Draws the shapes colorFor() gives a colour ([r, g, b, a] 0-255, or null to leave out) into a w x h picture with
  // map-to-picture scale a and offset (ox, oy). The result is left in the picture framebuffer (p.res).
  function glIdPictureDraw(w, h, a, ox, oy, colorFor) {
    var g = glr, gl = g.gl, i;
    glEnsureTex();
    var col = g.col, flg = g.flg;
    flg.fill(0);
    for (i = 0; i < shapes.length; i++) {
      var s = shapes[i], c = colorFor(s);
      if (!c || s._glId === undefined) continue;
      var id = s._glId;
      col[4 * id] = c[0]; col[4 * id + 1] = c[1]; col[4 * id + 2] = c[2]; col[4 * id + 3] = c[3];
      flg[id] = 2;
    }
    glSendTex();
    g.attrsSerial = -1;   // the map's own colours are put back on the next frame
    var p = glEnsurePicFbo(w, h);
    gl.bindFramebuffer(gl.FRAMEBUFFER, p.ms);
    gl.viewport(0, 0, w, h);
    gl.clearColor(0, 0, 0, 0);
    gl.clearStencil(0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.STENCIL_BUFFER_BIT);
    gl.enable(gl.BLEND);
    gl.blendEquation(gl.FUNC_ADD);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    glBindProgram(a, w, h, -1);   // drawn upside down, so the rows read back come top first
    gl.uniform1i(g.u.uPass, 0);
    var wx0 = -ox / a, wx1 = (w - ox) / a, wy0 = -oy / a, wy1 = (h - oy) / a;
    for (i = 0; i < g.chunks.length; i++) {
      var ch = g.chunks[i], b = ch.box, m = ch.lod[0];
      if (!b || !m || b[2] < wx0 || b[0] > wx1 || b[3] < wy0 || b[1] > wy1) continue;
      gl.uniform2f(g.u.uOffset, ch.ox * a + ox, ch.oy * a + oy);
      gl.bindVertexArray(m.vao);
      gl.drawElements(gl.TRIANGLES, m.count, gl.UNSIGNED_INT, 0);
    }
    glDrawStencilShapes(a, ox, oy, wx0, wx1, wy0, wy1, null);
    gl.bindVertexArray(null);
    gl.bindFramebuffer(gl.READ_FRAMEBUFFER, p.ms);
    gl.bindFramebuffer(gl.DRAW_FRAMEBUFFER, p.res);
    gl.blitFramebuffer(0, 0, w, h, 0, 0, w, h, gl.COLOR_BUFFER_BIT, gl.NEAREST);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    return p;
  }
  // Draws a picture (as above) and queues its read-back into a pixel buffer, without waiting for the graphics card.
  // slot: which pixel buffer (one per picture of a trace). Read it with glReadAsync.
  function glIdPictureAsync(w, h, a, ox, oy, colorFor, slot) {
    var g = glr, gl = g.gl, p = glIdPictureDraw(w, h, a, ox, oy, colorFor), size = 4 * w * h;
    var pbs = g.pbos || (g.pbos = []), pb = pbs[slot];
    if (!pb || pb.size !== size) {
      if (pb) gl.deleteBuffer(pb.buf);
      pb = pbs[slot] = { buf: gl.createBuffer(), size: size };
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, pb.buf);
      gl.bufferData(gl.PIXEL_PACK_BUFFER, size, gl.STREAM_READ);
    } else gl.bindBuffer(gl.PIXEL_PACK_BUFFER, pb.buf);
    gl.bindFramebuffer(gl.READ_FRAMEBUFFER, p.res);
    gl.readPixels(0, 0, w, h, gl.RGBA, gl.UNSIGNED_BYTE, 0);
    gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    return { pb: pb, size: size };
  }
  // Waits (without blocking the page) for the graphics card to finish, then copies the queued pictures out:
  // done([Uint8Array or null, ...]) in the order of handles (null handles stay null); fail(error) if that cannot be done.
  function glReadAsync(handles, done, fail) {
    var g = glr, gl = g.gl, sync = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0), tries = 0;
    gl.flush();
    (function poll() {
      if (glr !== g || !g.ok) { fail(new Error('the graphics card reset while the border picture was being read')); return; }
      var st = gl.clientWaitSync(sync, 0, 0);
      if (st === gl.TIMEOUT_EXPIRED && ++tries < 2500) { setTimeout(poll, 2); return; }
      gl.deleteSync(sync);
      if (st === gl.WAIT_FAILED || st === gl.TIMEOUT_EXPIRED) { fail(new Error('the graphics card did not finish the border picture')); return; }
      var out;
      try {
        out = handles.map(function(hd) {
          if (!hd) return null;
          var dst = new Uint8Array(hd.size);
          gl.bindBuffer(gl.PIXEL_PACK_BUFFER, hd.pb.buf);
          gl.getBufferSubData(gl.PIXEL_PACK_BUFFER, 0, dst);
          return dst;
        });
        gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
      } catch (err) { fail(err); return; }
      done(out);
    })();
  }

  // ---- drawing ----
  function glShow(on) {
    if (!glr || !glr.canvas) return;
    if (glr.shown === on) return;
    glr.shown = on;
    glr.canvas.style.display = on ? 'block' : 'none';
    glr.bm.style.display = on ? 'block' : 'none';
    if (!on) glr.lastGL = false;
  }
  // Whether this frame can be drawn on the graphics card (else draw() uses the 2D canvas for everything).
  function glFrameReady() {
    if (!gpuWanted || shotBusy) return false;
    if (!glr) glSetup();
    if (!glr.ok || canvas !== glr.host) return false;
    if ((DRAW_SPLIT_PIECES || mapView.pieces) && overlayPieces.length) return false;   // drawn only by the 2D path
    var ready = glPrepareShapes();
    if (showCityResults && !glPrepareCities()) ready = false;
    return ready;
  }
  function glSizeTo(cv) {
    if (cv.width !== canvas.width || cv.height !== canvas.height) { cv.width = canvas.width; cv.height = canvas.height; }
  }
  // Draws the shapes at the given view. keepAttrs: the colour table from the last full redraw still holds (a pan or
  // zoom step changes no colour), so it is not built and uploaded again.
  function glRenderShapes(total, tx, ty, cssScale, vx0, vx1, vy0, vy1, faintOn, fillPaths, keepAttrs) {
    var g = glr, gl = g.gl;
    glSizeTo(g.canvas);
    if (!keepAttrs || g.attrsSerial !== fullDrawSerial) {
      glUploadAttrs(faintOn, fillPaths);
      g.attrsSerial = fullDrawSerial;
    }
    var w = g.canvas.width, h = g.canvas.height, fb = glEnsureFrameFbos(w, h);
    gl.bindFramebuffer(gl.FRAMEBUFFER, fb.shapesMs);
    gl.viewport(0, 0, w, h);
    gl.clearColor(0, 0, 0, 0);
    gl.clearStencil(0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.STENCIL_BUFFER_BIT);
    gl.enable(gl.BLEND);
    gl.blendEquation(gl.FUNC_ADD);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);   // premultiplied colours, as the page composites the canvas
    glBindProgram(total, w, h, 1);
    var L = cssScale <= GL_COARSE_MAX ? 1 : 0, vis = [], i;
    for (i = 0; i < g.chunks.length; i++) {
      var ch = g.chunks[i], b = ch.box;
      if (!b || !ch.lod[L] || b[2] < vx0 || b[0] > vx1 || b[3] < vy0 || b[1] > vy1) continue;
      vis.push(ch);
    }
    function drawPieces(pass) {
      gl.uniform1i(g.u.uPass, pass);
      for (var j = 0; j < vis.length; j++) {
        var c = vis[j], m = c.lod[L];
        gl.uniform2f(g.u.uOffset, c.ox * total + tx, c.oy * total + ty);
        gl.bindVertexArray(m.vao);
        gl.drawElements(gl.TRIANGLES, m.count, gl.UNSIGNED_INT, 0);
      }
    }
    var counts = g.counts;
    if (!counts[3]) {   // the passes do not overlap without city colours: all in one go
      drawPieces(0);
      glDrawStencilShapes(total, tx, ty, vx0, vx1, vy0, vy1, null);
    } else {
      if (counts[1]) drawPieces(1);
      if (counts[2]) drawPieces(2);
      glDrawStencilShapes(total, tx, ty, vx0, vx1, vy0, vy1, function(f) { return f === 1 || f === 2; });
      gl.uniform1i(g.u.uPass, 3);
      for (var name in cityFillByName) {
        var c = g.cities[name], cb = cityBoxByName[name];
        if (!c || !c.mesh || !cb || cb[2] < vx0 || cb[0] > vx1 || cb[3] < vy0 || cb[1] > vy1) continue;
        gl.uniform2f(g.u.uOffset, c._glTri.ox * total + tx, c._glTri.oy * total + ty);
        gl.bindVertexArray(c.mesh.vao);
        gl.drawElements(gl.TRIANGLES, c.mesh.count, gl.UNSIGNED_INT, 0);
      }
      if (counts[4]) drawPieces(4);
      glDrawStencilShapes(total, tx, ty, vx0, vx1, vy0, vy1, function(f) { return f === 4; });
    }
    gl.bindVertexArray(null);
    gl.bindFramebuffer(gl.READ_FRAMEBUFFER, fb.shapesMs);   // smooth the edges into the layer glCompose lays down
    gl.bindFramebuffer(gl.DRAW_FRAMEBUFFER, fb.shapesRes);
    gl.blitFramebuffer(0, 0, w, h, 0, 0, w, h, gl.COLOR_BUFFER_BIT, gl.NEAREST);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
  }
  function glBindProgram(total, w, h, flip) {
    var g = glr, gl = g.gl;
    gl.useProgram(g.prog);
    gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, g.colorTex); gl.uniform1i(g.u.uColor, 0);
    gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, g.flagTex); gl.uniform1i(g.u.uFlag, 1);
    gl.uniform1f(g.u.uScale, total);
    gl.uniform2f(g.u.uViewport, w, h);
    gl.uniform1f(g.u.uFlip, flip);
    gl.uniform1f(g.u.uFaint, Math.min(1, 0.1 / Math.max(0.1, shapeAlpha)));   // 10% after the canvas's own opacity
  }
  // The background map on its own canvas under the shapes.
  function glDrawBasemapLayer(total, tx, ty, cssScale, vx0, vx1, vy0, vy1, active) {
    var c = glr.bmCtx, cv = glr.bm;
    glSizeTo(cv);
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, cv.width, cv.height);
    if (!active) return;
    var saved = ctx;
    ctx = c;
    try {
      c.setTransform(total, 0, 0, total, tx, ty);
      drawBasemap(cssScale, vx0, vx1, vy0, vy1);
      if (placeLabelsOn && placeLabelsBehind) drawBasemapLabels(cssScale);
    } finally {
      ctx = saved;
      c.setTransform(1, 0, 0, 1, 0, 0);
    }
  }
  // The shapes at the current view (used while moving, when the 2D layers slide their last picture instead).
  function glRenderCurrentView() {
    if (!glr || !glr.ok || !glr.lastGL || !glPrepareShapes()) return false;
    var cssScale = baseScale * (base.w / view.w), total = dpr * cssScale, lod = lodForScale(cssScale);
    var margin = 3 / cssScale;
    var vx0 = view.x - offX / cssScale - margin, vx1 = view.x + (canvas.width / dpr - offX) / cssScale + margin;
    var vy0 = view.y - offY / cssScale - margin, vy1 = view.y + (canvas.height / dpr - offY) / cssScale + margin;
    glRenderShapes(total, dpr * offX - view.x * total, dpr * offY - view.y * total, cssScale, vx0, vx1, vy0, vy1,
                   !!(activeRace && activeRace.sparse), districtFillLod[lod], true);
    glCompose(total, dpr * offX - view.x * total, dpr * offY - view.y * total, cssScale, vx0, vx1, vy0, vy1, []);
    return true;
  }

  var shapeLayerCanvas = null, shapeLayerCtx = null;
  // ============================================================================
  // Drawing the map
  // Redraws the map each frame, with cheaper frames while the view is moving.
  // ============================================================================
  function beginShapeLayer(total, tx, ty) {
    if (!shapeLayerCanvas) {
      shapeLayerCanvas = document.createElement('canvas');
      shapeLayerCtx = shapeLayerCanvas.getContext('2d');
    }
    if (shapeLayerCanvas.width !== canvas.width || shapeLayerCanvas.height !== canvas.height) {
      shapeLayerCanvas.width = canvas.width;
      shapeLayerCanvas.height = canvas.height;
    }
    shapeLayerCtx.setTransform(1, 0, 0, 1, 0, 0);
    shapeLayerCtx.clearRect(0, 0, shapeLayerCanvas.width, shapeLayerCanvas.height);
    shapeLayerCtx.setTransform(total, 0, 0, total, tx, ty);
    return shapeLayerCtx;
  }

  var drawnState = null, panSnap = null, panSnapSerial = -1, fullDrawSerial = 0, lastFullDrawAt = 0, panSettleTimer = null;
  var PAN_FULL_EVERY = 160;
  var ZOOM_FAST_MIN_MS = 8, ZOOM_FAST_RANGE = [0.5, 2.4], REDRAW_GAP_FACTOR = 5, REDRAW_GAP_MAX = 600;
  var lastFullDrawEnd = 0, lastFullDrawMs = 0, lastRealDrawMs = 0;
  var GPU_SLIDE_MIN_COVER = 0.7;   // with GPU drawing: the lines / background map are redrawn while moving once their slid picture covers less of the window than this
  var motionUntil = 0, motionTimer = null, LEAN_MIN_SHAPES = 400;
  var BORDER_HOLD_MS = 450, BORDER_FINE_MS = 1300, borderHoldUntil = 0, borderFineAfter = 0, borderHoldTimer = null, borderFineTimer = null;
  function borderRefresh() {
    if (districtBorderBase > 0 && mapView.borders && Object.keys(districtFillLod[0]).length) { paintPending = true; queueFrame(); }
  }
  function noteMotion() {
    var now = performance.now();
    motionUntil = now + 150;
    borderHoldUntil = now + BORDER_HOLD_MS;
    borderFineAfter = now + BORDER_FINE_MS;
    clearTimeout(motionTimer);
    motionTimer = setTimeout(function() { motionTimer = null; paintPending = true; queueFrame(); }, 170);
    clearTimeout(borderHoldTimer);
    borderHoldTimer = setTimeout(borderRefresh, BORDER_HOLD_MS + 30);
    clearTimeout(borderFineTimer);
    borderFineTimer = setTimeout(borderRefresh, BORDER_FINE_MS + 30);
  }
  var GPU_REDRAW_WHILE_MOVING = true;   // with GPU drawing every moving frame is a full redraw (the shapes, lines and background tiles are all cheap now)
  var glMotionDraw = false;            // the redraw under way is a pan / zoom step: the colour table is kept
  function panFast() {
    if (GPU_REDRAW_WHILE_MOVING && glr && glr.ok && glr.lastGL && !shotBusy) {
      glMotionDraw = true;
      try { draw(); } finally { glMotionDraw = false; }
      if (perfRec) perfRec.panFast++;
      return true;
    }
    var st = drawnState;
    if (!st) return false;
    var total = dpr * baseScale * (base.w / view.w);
    if (st.offX !== offX || st.offY !== offY || st.w !== canvas.width || st.h !== canvas.height) return false;
    var k = total / st.total, zoomed = Math.abs(total - st.total) > 1e-9 * total;
    var gpuLayers = !!(glr && glr.ok && glr.lastGL);
    if (zoomed && ((!gpuLayers && lastFullDrawMs < ZOOM_FAST_MIN_MS) || k < ZOOM_FAST_RANGE[0] || k > ZOOM_FAST_RANGE[1])) return false;
    if (gpuLayers) {
      // The shapes are drawn sharp every frame; only the lines and the background map slide their last picture.
      // Those are redrawn once the slid picture leaves too much of the window uncovered (or when the map settles),
      // not on a timer: each such redraw costs a long frame while the browser draws the streets and borders again.
      var sx0 = zoomed ? dpr * offX * (1 - k) + (st.x - view.x) * total : (st.x - view.x) * total;
      var sy0 = zoomed ? dpr * offY * (1 - k) + (st.y - view.y) * total : (st.y - view.y) * total;
      var cw2 = canvas.width, ch2 = canvas.height;
      var coverW = Math.max(0, Math.min(cw2, sx0 + cw2 * k) - Math.max(0, sx0)), coverH = Math.max(0, Math.min(ch2, sy0 + ch2 * k) - Math.max(0, sy0));
      if (coverW * coverH < GPU_SLIDE_MIN_COVER * cw2 * ch2) return false;
    } else if (performance.now() - lastFullDrawEnd > Math.min(REDRAW_GAP_MAX, Math.max(PAN_FULL_EVERY, REDRAW_GAP_FACTOR * lastFullDrawMs))) return false;
    function snapshot(src, snap) {
      if (!snap) snap = document.createElement('canvas');
      var sc = snap.getContext('2d');
      if (snap.width !== src.width || snap.height !== src.height) { snap.width = src.width; snap.height = src.height; }
      else sc.clearRect(0, 0, snap.width, snap.height);
      sc.drawImage(src, 0, 0);
      return snap;
    }
    function slide(c, cv, snap, bg) {
      c.setTransform(1, 0, 0, 1, 0, 0);
      c.clearRect(0, 0, cv.width, cv.height);
      if (bg) { c.fillStyle = BM.bg; c.fillRect(0, 0, cv.width, cv.height); }
      if (!zoomed) c.drawImage(snap, Math.round((st.x - view.x) * total), Math.round((st.y - view.y) * total));
      else {
        c.drawImage(snap, dpr * offX * (1 - k) + (st.x - view.x) * total, dpr * offY * (1 - k) + (st.y - view.y) * total,
          snap.width * k, snap.height * k);
      }
    }
    try {
      if (panSnapSerial !== fullDrawSerial) {
        panSnap = snapshot(canvas, panSnap);
        if (gpuLayers) glr.bmSnap = snapshot(glr.bm, glr.bmSnap);
        panSnapSerial = fullDrawSerial;
      }
      // With the GPU drawing the shapes, only the lines (this canvas) and the background map slide their last
      // picture; the shapes themselves are drawn afresh at the new view, sharp, every frame.
      slide(ctx, canvas, panSnap, !gpuLayers && basemapOn && geoProj !== null);
      if (gpuLayers) {
        slide(glr.bmCtx, glr.bm, glr.bmSnap, basemapOn && geoProj !== null);
        if (!glRenderCurrentView()) return false;
      }
    } catch (err) { return false; }
    drawHoverOutline();
    if (debugOn) debugFrame(0);
    if (perfRec) perfRec.panFast++;
    clearTimeout(panSettleTimer);
    panSettleTimer = setTimeout(function() { panSettleTimer = null; paintPending = true; queueFrame(); }, 120);
    return true;
  }

  function draw() {
    var relScale = base.w / view.w;
    var total = dpr * baseScale * relScale;
    fullDrawSerial++;
    lastFullDrawAt = performance.now();
    lastFullDrawEnd = lastFullDrawAt;   // set again when this redraw finishes (kept here in case it does not)
    var movingDraw = isPainting || lastFullDrawAt < motionUntil;
    var dbgT0 = lastFullDrawAt;
    dbgLast = dbgT0;
    drawnState = { x: view.x, y: view.y, total: total, offX: offX, offY: offY, w: canvas.width, h: canvas.height };
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.setTransform(total, 0, 0, total, dpr * offX - view.x * total, dpr * offY - view.y * total);

    var borderOn = borderBase > 0;
    var cssScale = baseScale * relScale;
    var lod = lodForScale(cssScale);
    var fillPaths = districtFillLod[lod];
    var borderSegs = districtBorderLod[lod];
    var exactSegs = districtExactLod[lod];
    var margin = 3 / cssScale;
    var vx0 = view.x - offX / cssScale - margin, vx1 = view.x + (canvas.width / dpr - offX) / cssScale + margin;
    var vy0 = view.y - offY / cssScale - margin, vy1 = view.y + (canvas.height / dpr - offY) / cssScale + margin;
    var mainCtx = ctx, layered = false;
    var shapeTx = dpr * offX - view.x * total, shapeTy = dpr * offY - view.y * total;
    var visShapes = visibleShapesIn(vx0, vy0, vx1, vy1);   // shared list: read only
    perfLastVis = visShapes.length;
    // Lean (cheaper) frames while moving over a busy view: the on-screen count (with its 3 px margin) decides it.
    var lean = (isPainting || performance.now() < motionUntil) && visShapes.length > LEAN_MIN_SHAPES;
    var basemapActive = basemapOn && geoProj !== null;
    var onScreenCanvas = !glr || canvas === glr.host;   // false while a screenshot draws on a canvas of its own
    var glMode = false;
    try { glMode = glFrameReady(); } catch (err) { glMode = false; glFailReason = 'setup error: ' + (err && err.message || err); if (glr) glr.ok = false; }
    if (onScreenCanvas) glShow(glMode);
    glFrameNow = glMode && onScreenCanvas;   // the border tracer may use the GPU for its pictures in this frame
    if (glMode) glDrawBasemapLayer(total, shapeTx, shapeTy, cssScale, vx0, vx1, vy0, vy1, basemapActive);
    else if (basemapActive) {
      drawBasemap(cssScale, vx0, vx1, vy0, vy1);
      if (placeLabelsOn && placeLabelsBehind) drawBasemapLabels(cssScale);
    }
    dbgMark('basemap');
    var faintOn = !!(activeRace && activeRace.sparse);
    if (glMode) {
      try {
        glRenderShapes(total, shapeTx, shapeTy, cssScale, vx0, vx1, vy0, vy1, faintOn, fillPaths, glMotionDraw);
      } catch (err) {
        // Something went wrong on the graphics card: switch to 2D drawing for good and draw this frame again.
        glFailReason = 'drawing error: ' + (err && err.message || err);
        if (perfRec && perfRec.errors.length < 5) perfRec.errors.push('GPU drawing: ' + glFailReason);
        glr.ok = false; glShow(false);
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        return draw();
      }
      dbgMark('gpu shapes');
    } else {
    if (faintOn) {
      var fctx = beginShapeLayer(total, shapeTx, shapeTy);
      fctx.lineWidth = SEAM_PLUG_WIDTH / cssScale;
      for (var fi = 0; fi < visShapes.length; fi++) {
        var fs = visShapes[fi];
        if (fs.fill !== NODATA_FAINT_FILL) continue;
        if (fs.districtId !== null && fillPaths[fs.districtId] && !fs.drawSelf && !isDimmed(fs) && !showsUnit(fs)) continue;
        var fp = displayPath(fs, lod, cssScale);
        fctx.fillStyle = fs.fill;
        fctx.fill(fp);
        fctx.strokeStyle = fs.fill;
        fctx.stroke(fp);
      }
      mainCtx.setTransform(1, 0, 0, 1, 0, 0);
      mainCtx.globalAlpha = 0.1;
      mainCtx.drawImage(shapeLayerCanvas, 0, 0);
      mainCtx.globalAlpha = 1;
      mainCtx.setTransform(total, 0, 0, total, shapeTx, shapeTy);
    }
    if (shapeAlpha < 1) { layered = true; ctx = beginShapeLayer(total, shapeTx, shapeTy); }
    ctx.lineWidth = SEAM_PLUG_WIDTH / cssScale;
    ctx.lineJoin = 'bevel';
    ctx.lineCap = 'butt';
    for (var i = 0; i < visShapes.length; i++) {
      var s = visShapes[i], sb = s.bbox;
      if (faintOn && s.fill === NODATA_FAINT_FILL) continue;
      if (s.districtId !== null && fillPaths[s.districtId] && !s.drawSelf && !isDimmed(s) && !showsUnit(s)) continue;
      if (lean && (sb[2] - sb[0]) * cssScale < 0.75 && (sb[3] - sb[1]) * cssScale < 0.75) continue;
      var sp = displayPath(s, lod, cssScale);
      ctx.fillStyle = s.fill;
      ctx.fill(sp);
      if (!lean) { ctx.strokeStyle = s.fill; ctx.stroke(sp); }
    }

    if (showCityResults) {
      for (var cn in cityFillByName) {
        var cpath = cityPathByName[cn];
        if (!cpath) continue;
        ctx.fillStyle = cityFillByName[cn];
        ctx.fill(cpath);
        if (!lean) { ctx.strokeStyle = cityFillByName[cn]; ctx.stroke(cpath); }   // hides the hairline seams between neighbouring cities
      }
    }

    dbgMark('unit fills');
    ctx.lineWidth = DISTRICT_PLUG_WIDTH / cssScale;
    Object.keys(fillPaths).forEach(function(k) {
      if (highlightDistrict && activeDistrictId !== null && Number(k) !== activeDistrictId) return;
      if (showUnitsInDistrict && activeDistrictId !== null && Number(k) === activeDistrictId) return;
      var stats = districtStats[k] || { margin: null };
      var fillColor = districtColorMode === 'by-lean' ? districtLayerFill(stats) : districtColor(k);
      ctx.fillStyle = fillColor;
      ctx.fill(fillPaths[k]);
      if (lean) return;
      ctx.strokeStyle = fillColor;
      ctx.stroke(fillPaths[k]);
    });

    if ((DRAW_SPLIT_PIECES || mapView.pieces) && overlayPieces.length) {
      ctx.lineWidth = DISTRICT_PLUG_WIDTH / cssScale;
      for (var oi = 0; oi < overlayPieces.length; oi++) {
        var op = overlayPieces[oi], ob = op.bbox;
        if (ob[2] < vx0 || ob[0] > vx1 || ob[3] < vy0 || ob[1] > vy1) continue;
        if (highlightDistrict && activeDistrictId !== null && op.districtId !== activeDistrictId) continue;
        var ostats = districtStats[op.districtId] || { margin: null };
        var ofill = districtColorMode === 'by-lean' ? districtLayerFill(ostats) : districtColor(op.districtId);
        var opath = displayPath(op, lod, cssScale);
        ctx.fillStyle = ofill;
        ctx.strokeStyle = ofill;
        ctx.fill(opath);
        ctx.stroke(opath);
      }
    }

    dbgMark('district fill paths');
    var anyFill = overlayPieces.length > 0;
    for (var fk in fillPaths) { anyFill = true; break; }
    var exts = [], epad = 2 * DISTRICT_PLUG_WIDTH / cssScale;
    var needExts = false;
    for (var xi = 0; anyFill && xi < visShapes.length; xi++) {
      if (visShapes[xi].districtId === null) { needExts = true; break; }
    }
    if (anyFill && needExts) {
      var eo = districtExtents();
      for (var ekey in eo) exts.push(eo[ekey]);
    }
    var visCities = null;
    for (var ui = 0; anyFill && needExts && ui < visShapes.length; ui++) {
      var us = visShapes[ui], ub = us.bbox;
      if (us.districtId !== null) continue;
      var near = false;
      for (var ni = 0; ni < exts.length; ni++) {
        var nx = exts[ni];
        if (ub[0] <= nx[2] + epad && ub[2] >= nx[0] - epad && ub[1] <= nx[3] + epad && ub[3] >= nx[1] - epad) { near = true; break; }
      }
      if (!near) continue;
      if (faintOn && us.fill === NODATA_FAINT_FILL) continue;
      var upath = displayPath(us, lod, cssScale);
      var cityHere = [], baseFill = us.fill;
      if (showCityResults) {
        if (!visCities) {   // the coloured cities that can touch an on-screen unit, worked out once per frame instead of per unit
          var ux0 = Infinity, uy0 = Infinity, ux1 = -Infinity, uy1 = -Infinity;
          for (var vu = 0; vu < visShapes.length; vu++) {
            var vub = visShapes[vu].bbox;
            if (vub[0] < ux0) ux0 = vub[0];
            if (vub[1] < uy0) uy0 = vub[1];
            if (vub[2] > ux1) ux1 = vub[2];
            if (vub[3] > uy1) uy1 = vub[3];
          }
          visCities = [];
          for (var vcn in cityFillByName) {
            var vcb = cityBoxByName[vcn];
            if (vcb && !(vcb[2] < ux0 || vcb[0] > ux1 || vcb[3] < uy0 || vcb[1] > uy1)) visCities.push(vcn);
          }
        }
        var ucx = (ub[0] + ub[2]) / 2, ucy = (ub[1] + ub[3]) / 2, baseSet = false;
        for (var vci = 0; vci < visCities.length; vci++) {
          var cn2 = visCities[vci];
          var cb = cityBoxByName[cn2];
          if (!cb || cb[2] < ub[0] || cb[0] > ub[2] || cb[3] < ub[1] || cb[1] > ub[3] || !cityPathByName[cn2]) continue;
          cityHere.push(cn2);
          if (!baseSet && cityContains(cn2, ucx, ucy)) { baseFill = cityFillByName[cn2]; baseSet = true; }
        }
      }
      ctx.fillStyle = baseFill;
      ctx.fill(upath);
      if (cityHere.length) {
        ctx.save();
        ctx.clip(upath);
        for (var ch = 0; ch < cityHere.length; ch++) {
          ctx.fillStyle = cityFillByName[cityHere[ch]];
          ctx.fill(cityPathByName[cityHere[ch]]);
        }
        ctx.restore();
      }
    }

    dbgMark('unassigned redraw');
    for (var q = 0; q < strokeShapes.length; q++) {
      ctx.fillStyle = strokeShapes[q].fill;
      ctx.fill(displayPath(strokeShapes[q], lod, cssScale));
    }
    if (layered) {
      ctx = mainCtx;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.globalAlpha = shapeAlpha;
      ctx.drawImage(shapeLayerCanvas, 0, 0);
      ctx.globalAlpha = 1;
      ctx.setTransform(total, 0, 0, total, shapeTx, shapeTy);
    }

    dbgMark('painted shapes + layer blit');
    }   // end of the 2D shape drawing
    var glLines = [];   // with the GPU: the line sets glCompose draws, in this order
    if (glMode) {
      if (borderOn) glLines.push({ kind: 'unit', color: borderColor, alpha: 1, width: borderBase * dpr });
    } else if (borderOn && !lean) {
      ctx.lineWidth = borderBase / cssScale;
      ctx.strokeStyle = borderColor;
      for (var b = 0; b < visShapes.length; b++) {
        var bs = visShapes[b];
        if (shotMinBorderPx && (bs.bbox[2] - bs.bbox[0]) * total < shotMinBorderPx && (bs.bbox[3] - bs.bbox[1]) * total < shotMinBorderPx) continue;
        if (bs.districtId !== null && !isDimmed(bs) && !showsUnit(bs)) continue;
        // (showCityResults && bs.city) || showCountyResults is groupKeyFor(bs) being set, without building its text per shape
        if (bs.districtId === null && groupModeOn() && ((showCityResults && cityShown(bs.city)) || showCountyResults || (showCityResults && unitInCityArea(bs)))) continue;
        if (faintOn && bs.fill === NODATA_FAINT_FILL) continue;
        ctx.stroke(displayPath(bs, lod, cssScale));
      }
    }

    dbgMark('unit borders');
    if (glr) glr.frameTraced = null;
    if (!isPainting && districtBorderBase > 0 && mapView.borders && Object.keys(fillPaths).length) {
      var rastered = false, bt0 = perfRec ? performance.now() : 0;
      borderKind = '';
      var wantRaster = !BORDERS_BY_UNIT && (lod < 2 || bordersCheap) && !bordersAllExact;
      var rasterErr = null;
      try { rastered = wantRaster && drawRasterDistrictBorders(total, shapeTx, shapeTy, cssScale, lod, fillPaths, vx0, vx1, vy0, vy1); }
      catch (err) { rasterErr = err; }
      if (rasterErr && !borderSafeMode) {
        borderSafeMode = true; borderCache = null;
        borderError = String(rasterErr && rasterErr.message || rasterErr);
        if (perfRec && perfRec.errors.length < 5) perfRec.errors.push('borders (retrying at screen resolution): ' + borderError);
        rasterErr = null;
        ctx.setTransform(total, 0, 0, total, shapeTx, shapeTy);
        try { rastered = drawRasterDistrictBorders(total, shapeTx, shapeTy, cssScale, lod, fillPaths, vx0, vx1, vy0, vy1); }
        catch (err) { rasterErr = err; }
      }
      if (rasterErr) {
        rastered = false; borderKind = 'failed';
        borderError = String(rasterErr && rasterErr.message || rasterErr);
        if (perfRec && perfRec.errors.length < 5) perfRec.errors.push('borders: ' + borderError);
        ctx.setTransform(total, 0, 0, total, shapeTx, shapeTy);
      }
      if (perfRec && borderKind) perfRec.border[borderKind].push(performance.now() - bt0);
      var vectorSegs = rastered ? exactSegs : borderSegs;   // a traced border covers every district without a stored one
      if (debugOn) {
        dbgBorder = 'BORDERS  lod ' + lod + ', ' + (rastered ? 'traced from picture + stored lines' : 'per-district outlines') +
          '\n  stored-line segs ' + exactSegs.length.toLocaleString() + ', all vector segs ' + borderSegs.length.toLocaleString() +
          '\n  width ' + (districtBorderBase * dpr).toFixed(2) + ' device px (setting ' + districtBorderBase + ', dpr ' + dpr + ')' +
          (rastered ? '\n  ' + dbgRaster : '') +
          (borderSafeMode ? '\n  SAFE MODE: the finer border picture failed (' + borderError + '), working at screen resolution' : '') +
          (rasterErr ? '\n  BORDER ERROR: ' + borderError : '') +
          (borderDiag ? '\n  COLORS: green = stored line, orange = per-district outline, magenta = traced district/district, cyan = traced district/land' : '');
      }
      if (glMode && !borderDiag) {
        var dGrids = [];
        if (glr.frameTraced) dGrids.push(glr.frameTraced.glSegs);
        if (vectorSegs.length) dGrids.push(glCachedGrid('district-segs-' + (rastered ? 'exact' : 'all') + lod, vectorSegs, function(list) {
          var flat = [];
          for (var si = 0; si < list.length; si++) flat.push(list[si][0][0], list[si][0][1], list[si][1][0], list[si][1][1]);
          return flat;
        }));
        if (dGrids.length) glLines.push({ kind: 'grid', grids: dGrids, color: districtBorderColor, alpha: 1, width: districtBorderBase * dpr });
      }
      var diagKinds = glMode && !borderDiag ? [] : !borderDiag ? [[vectorSegs, districtBorderColor, 1]]
        : rastered ? [[exactSegs, '#00b140', 0.6]]
        : [[borderSegs, '#ff8c00', 0.6], [exactSegs, '#00b140', 0.6]];
      for (var dk = 0; dk < diagKinds.length; dk++) {
        var kindSegs = diagKinds[dk][0];
        if (!kindSegs.length) continue;
        ctx.lineWidth = districtBorderBase / cssScale;
        ctx.strokeStyle = diagKinds[dk][1];
        ctx.globalAlpha = diagKinds[dk][2];
        ctx.lineJoin = 'round';
        ctx.lineCap = 'round';
        ctx.beginPath();
        var lastPt = null;
        for (var j = 0; j < kindSegs.length; j++) {
          var seg = kindSegs[j];
          if (seg[0] !== lastPt) ctx.moveTo(seg[0][0], seg[0][1]);
          ctx.lineTo(seg[1][0], seg[1][1]);
          lastPt = seg[1];
        }
        ctx.stroke();
        ctx.lineCap = 'butt';
        ctx.globalAlpha = 1;
      }
    }

    dbgMark('district borders');
    if (glMode && showCountyBorders && countyBorderPath && countyLineRings) {
      glLines.push({ kind: 'grid', grids: [glCachedGrid('county', countyLineRings, function(r) { return glPolySegs(r, !countyLinesOpen); })],
                     color: countyBorderColor, alpha: COUNTY_BORDER_ALPHA, width: countyBorderBase * dpr });
    } else if (showCountyBorders && countyBorderPath) {
      ctx.lineWidth = countyBorderBase / cssScale;
      ctx.strokeStyle = hexToRgba(countyBorderColor, COUNTY_BORDER_ALPHA);
      ctx.lineJoin = 'round';
      ctx.stroke(countyBorderPath);
    }
    if (glMode && showCityBorders && cityBorderPath) {
      glLines.push({ kind: 'grid', grids: [cityLineRuns
        ? glCachedGrid('city', cityLineRuns, function(runs) { return glPolySegs(runs, false); })
        : glCachedGrid('city', cityRingsByName, function(byName) {
          var flat = [];
          for (var nm in byName) glPolySegs(byName[nm], true, flat);
          return flat;
        })], color: cityBorderColor, alpha: CITY_BORDER_ALPHA, width: cityBorderBase * dpr });
    } else if (showCityBorders && cityBorderPath) {
      ctx.lineWidth = cityBorderBase / cssScale;
      ctx.strokeStyle = hexToRgba(cityBorderColor, CITY_BORDER_ALPHA);
      ctx.lineJoin = 'round';
      ctx.stroke(cityBorderPath);
    }

    if (glMode && overlayPath && overlayPolys) {
      glLines.push({ kind: 'grid', grids: [glCachedGrid('overlay', overlayPolys, function(pl) { return glPolySegs(pl, false); })],
                     color: overlayColor, alpha: 1, width: overlayWidth * dpr });
    } else if (overlayPath) {
      ctx.lineJoin = 'round';
      ctx.strokeStyle = overlayColor;
      ctx.lineWidth = overlayWidth / cssScale;
      ctx.stroke(overlayPath[lod]);
    }

    if (showDistrictLabels) {
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.font = (13 / cssScale) + 'px "IBM Plex Sans", sans-serif';
      ctx.lineWidth = 3 / cssScale;
      ctx.strokeStyle = 'rgba(0, 0, 0, 0.65)';
      ctx.fillStyle = '#ffffff';
      Object.keys(districtLabelPoints).forEach(function(k) {
        var pt = districtLabelPoints[k];
        var label = districtLabel(k);
        ctx.strokeText(label, pt.x, pt.y);
        ctx.fillText(label, pt.x, pt.y);
      });
    }

    if (glMode) {
      try {
        glCompose(total, shapeTx, shapeTy, cssScale, vx0, vx1, vy0, vy1, glLines);
      } catch (err) {
        glFailReason = 'drawing error: ' + (err && err.message || err);
        if (perfRec && perfRec.errors.length < 5) perfRec.errors.push('GPU drawing: ' + glFailReason);
        glr.ok = false; glShow(false);
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        return draw();
      }
      dbgMark('gpu lines');
    }
    if (editor) editor.overlay(ctx, cssScale);
    if (basemapActive && placeLabelsOn && !placeLabelsBehind) drawBasemapLabels(cssScale);
    drawHoverOutline();
    drawToolMarks(cssScale, lod, vx0, vx1, vy0, vy1);
    dbgMark('county/labels/other');
    if (glr && onScreenCanvas) glr.lastGL = glMode;
    lastFullDrawEnd = performance.now();
    if (movingDraw) lastFullDrawMs = lastFullDrawEnd - dbgT0;
    if (onScreenCanvas) {
      // The real cost of a redraw includes the browser drawing the canvas afterwards, which the page's own clock
      // above does not see: measure until the next frame, so the moving-map shortcuts know how dear a redraw is.
      var realT0 = dbgT0, realMoving = movingDraw;
      requestAnimationFrame(function() {
        var real = performance.now() - realT0;
        if (realMoving && real > lastFullDrawMs) lastFullDrawMs = real;
        lastRealDrawMs = real;
        if (perfRec) perfPush(perfRec.realDraw, real);
      });
    }
    if (debugOn) debugFrame(lastFullDrawEnd - dbgT0);
    if (perfRec) perfFrame(lastFullDrawEnd - dbgT0, lod, lean);
  }

  // ============================================================================
  // Pan, zoom and picking
  // Moves and zooms the view and finds the shape under the pointer.
  // ============================================================================
  function clampView() {
    var scale = base.w / view.w;
    if (scale <= minScale) {
      view.w = base.w / minScale;
      view.h = base.h / minScale;
      view.x = base.x - (view.w - base.w) / 2;
      view.y = base.y - (view.h - base.h) / 2;
      return;
    }
    if (scale > maxScale) {
      var viewAspect = view.h / view.w;
      view.w = base.w / maxScale;
      view.h = view.w * viewAspect;
    }
    var padX = base.w * 0.6, padY = base.h * 0.6;
    var minX = base.x - padX, maxX = base.x + base.w + padX - view.w;
    var minY = base.y - padY, maxY = base.y + base.h + padY - view.h;
    if (maxX < minX) view.x = minX; else view.x = Math.min(Math.max(view.x, minX), maxX);
    if (maxY < minY) view.y = minY; else view.y = Math.min(Math.max(view.y, minY), maxY);
  }

  function zoomToBox(b) {
    var aspect = view.h / view.w;
    var w = Math.max((b[2] - b[0]) * 1.2, (b[3] - b[1]) * 1.2 / aspect, 0.2);
    if (base.w / w > maxScale) w = base.w / maxScale;
    var h = w * aspect;
    view = { x: (b[0] + b[2]) / 2 - w / 2, y: (b[1] + b[3]) / 2 - h / 2, w: w, h: h };
    clampView();
    draw();
  }

  function zoomAt(clientX, clientY, factor) {
    var anchor = screenToWorld(clientX, clientY);
    var newW = view.w / factor;
    var newH = view.h / factor;
    var newScale = base.w / newW;
    if (newScale > maxScale) {
      newW = base.w / maxScale;
      newH = newW * (view.h / view.w);
    } else if (newScale < minScale) {
      newW = base.w / minScale;
      newH = base.h / minScale;
    }
    view.x = anchor.x - (anchor.x - view.x) * (newW / view.w);
    view.y = anchor.y - (anchor.y - view.y) * (newH / view.h);
    view.w = newW;
    view.h = newH;
    clampView();
  }

  var frameQueued = false;
  var wheelPending = false, wheelFactor = 1, wheelX = 0, wheelY = 0;
  var panDX = 0, panDY = 0, panPending = false, paintPending = false;

  function queueFrame() {
    if (!frameQueued) {
      frameQueued = true;
      requestAnimationFrame(flushFrame);
    }
  }

  function flushFrame() {
    frameQueued = false;
    var changed = false, panOnly = false;
    if (wheelPending) {
      zoomAt(wheelX, wheelY, wheelFactor);
      wheelPending = false;
      wheelFactor = 1;
      changed = true;
      panOnly = true;   // a zoom step can reuse the last frame too (panFast decides whether it may)
    }
    if (panPending) {
      panOnly = true;
      var cssScale = baseScale * (base.w / view.w);
      view.x -= panDX / cssScale;
      view.y -= panDY / cssScale;
      clampView();
      panDX = 0;
      panDY = 0;
      panPending = false;
      changed = true;
    }
    if (paintPending) {
      paintPending = false;
      changed = true;
      panOnly = false;
    }
    if (changed && !(panOnly && !isPainting && panFast())) draw();
  }

  function wheelDeltaPixels(e) {
    var mult = e.deltaMode === 1 ? 16 : (e.deltaMode === 2 ? 400 : 1);
    return e.deltaY * mult;
  }

  canvas.addEventListener('wheel', function(e) {
    e.preventDefault();
    perfLastWheel = performance.now();
    markBasemapBusy();
    noteMotion();
    var px = wheelDeltaPixels(e);
    var factor = Math.pow(1.0022, -px);
    factor = Math.min(2.2, Math.max(0.45, factor));
    wheelFactor *= factor;
    wheelX = e.clientX;
    wheelY = e.clientY;
    wheelPending = true;
    queueFrame();
  }, { passive: false });

  // ============================================================================
  // Shape index
  // A grid over the shapes' bounding boxes, so finding the shapes under the pointer, under the brush or on screen
  // looks at a few cells instead of every shape. Rebuilt on its own whenever the shape list changes.
  // ============================================================================
  var shapeIndex = null, shapeIndexVersion = 0, shapeIndexQuery = 0, visibleMemo = null;
  var SHAPE_INDEX_MIN = 2000;    // below this many shapes a plain scan is just as fast
  var SHAPE_INDEX_BIG = 256;     // a shape covering more cells than this is kept in a short list checked on every query
  function getShapeIndex() {
    var ix = shapeIndex, n = shapes.length;
    if (ix && ix.shapes === shapes && ix.len === n && ix.version === shapeIndexVersion) return ix;
    ix = shapeIndex = { shapes: shapes, len: n, version: shapeIndexVersion, g: 0 };
    visibleMemo = null;
    if (n < SHAPE_INDEX_MIN) return ix;
    var x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, i, b;
    for (i = 0; i < n; i++) {
      b = shapes[i].bbox;
      if (b[0] < x0) x0 = b[0];
      if (b[1] < y0) y0 = b[1];
      if (b[2] > x1) x1 = b[2];
      if (b[3] > y1) y1 = b[3];
    }
    var g = Math.max(8, Math.min(512, Math.ceil(Math.sqrt(n / 2))));
    var cw = (x1 - x0) / g || 1, ch = (y1 - y0) / g || 1;
    ix.g = g; ix.x0 = x0; ix.y0 = y0; ix.cw = cw; ix.ch = ch;
    var spans = new Int32Array(4 * n), start = new Int32Array(g * g + 1), big = [];
    for (i = 0; i < n; i++) {
      b = shapes[i].bbox;
      var a = shapeIndexCell(ix, b[0], true), c = shapeIndexCell(ix, b[2], true);
      var d = shapeIndexCell(ix, b[1], false), e = shapeIndexCell(ix, b[3], false);
      spans[4 * i] = a; spans[4 * i + 1] = c; spans[4 * i + 2] = d; spans[4 * i + 3] = e;
      if ((c - a + 1) * (e - d + 1) > SHAPE_INDEX_BIG) { big.push(i); spans[4 * i] = -1; continue; }
      for (var gy = d; gy <= e; gy++) for (var gx = a; gx <= c; gx++) start[gy * g + gx + 1]++;
    }
    for (i = 0; i < g * g; i++) start[i + 1] += start[i];
    var fill = start.slice(0, g * g), items = new Int32Array(start[g * g]);
    for (i = 0; i < n; i++) {
      if (spans[4 * i] < 0) continue;
      for (var yy = spans[4 * i + 2]; yy <= spans[4 * i + 3]; yy++) {
        for (var xx = spans[4 * i]; xx <= spans[4 * i + 1]; xx++) items[fill[yy * g + xx]++] = i;
      }
    }
    ix.start = start; ix.items = items; ix.big = big; ix.stamp = new Uint32Array(n);
    return ix;
  }
  function shapeIndexCell(ix, v, alongX) {
    var c = Math.floor(alongX ? (v - ix.x0) / ix.cw : (v - ix.y0) / ix.ch);
    return !(c >= 0) ? 0 : c >= ix.g ? ix.g - 1 : c;   // !(c >= 0) also catches NaN from an empty shape's box
  }
  // The shapes whose bounding box touches the box (edges count), in the same order as the shape list.
  function shapesInBox(qx0, qy0, qx1, qy1) {
    var ix = getShapeIndex(), out = [], i, b;
    var g = ix.g;
    var gx0 = g ? shapeIndexCell(ix, qx0, true) : 0, gx1 = g ? shapeIndexCell(ix, qx1, true) : 0;
    var gy0 = g ? shapeIndexCell(ix, qy0, false) : 0, gy1 = g ? shapeIndexCell(ix, qy1, false) : 0;
    if (!g || (gx1 - gx0 + 1) * (gy1 - gy0 + 1) * 4 > g * g) {   // a small map or a box over much of it: a plain scan is quicker
      for (i = 0; i < shapes.length; i++) {
        b = shapes[i].bbox;
        if (b[2] >= qx0 && b[0] <= qx1 && b[3] >= qy0 && b[1] <= qy1) out.push(shapes[i]);
      }
      return out;
    }
    var q = ++shapeIndexQuery, stamp = ix.stamp, start = ix.start, items = ix.items, hits = [];
    for (var gy = gy0; gy <= gy1; gy++) {
      for (var gx = gx0; gx <= gx1; gx++) {
        var cell = gy * g + gx;
        for (var k = start[cell], end = start[cell + 1]; k < end; k++) {
          i = items[k];
          if (stamp[i] === q) continue;
          stamp[i] = q;
          b = shapes[i].bbox;
          if (b[2] >= qx0 && b[0] <= qx1 && b[3] >= qy0 && b[1] <= qy1) hits.push(i);
        }
      }
    }
    for (var j = 0; j < ix.big.length; j++) {
      i = ix.big[j]; b = shapes[i].bbox;
      if (b[2] >= qx0 && b[0] <= qx1 && b[3] >= qy0 && b[1] <= qy1) hits.push(i);
    }
    if (hits.length > 1) hits = Int32Array.from(hits).sort();
    for (var h = 0; h < hits.length; h++) out.push(shapes[hits[h]]);
    return out;
  }
  // The same, remembered for the last box asked (a redraw asks for the on-screen box more than once).
  function visibleShapesIn(qx0, qy0, qx1, qy1) {
    var ix = getShapeIndex(), m = visibleMemo;
    if (m && m.ix === ix && m.x0 === qx0 && m.y0 === qy0 && m.x1 === qx1 && m.y1 === qy1) return m.list;
    var list = shapesInBox(qx0, qy0, qx1, qy1);
    visibleMemo = { ix: ix, x0: qx0, y0: qy0, x1: qx1, y1: qy1, list: list };
    return list;
  }

  function pickAt(clientX, clientY, strict) {
    var w = screenToWorld(clientX, clientY);
    var wx = w.x, wy = w.y;
    var candidates = shapesInBox(wx, wy, wx, wy);
    if (!candidates.length) return null;
    candidates.sort(function(a, b) { return a.bboxArea - b.bboxArea; });
    ctx.save();
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    var hit = null;
    for (var i = 0; i < candidates.length; i++) {
      if (ctx.isPointInPath(shapePath(candidates[i], 0), wx, wy)) { hit = candidates[i]; break; }
    }
    ctx.restore();
    return hit || (strict ? null : candidates[0]);
  }

  var isPanning = false, moved = 0, lastX = 0, lastY = 0, activePointer = null;

  var dragPaintCheckbox = document.getElementById('drag-paint');
  var isPainting = false, lastPaintShape = null, strokeTool = 'paint';

  // ============================================================================
  // Painting tools
  // Applies the cursor, brush and other tools to shapes and handles the end of a stroke or pan.
  // ============================================================================
  function applyToolTo(s, tool, isStroke) {
    if (mapReadOnly) return [];
    if (editor) editor.begin(tool === 'eraser' ? 'Erase' : 'Paint');
    if (editor) {
      var handled = editor.apply(s, tool, paintBy, activeDistrictId, districtLocked, !!isStroke);
      if (handled !== null) return handled;
    }
    var targets = paintBy === 'county' ? (shapesByCounty[s.county] || [s])
                : paintBy === 'city' && s.city ? (shapesByCity[s.city] || [s]) : [s];   // a unit in no city is painted on its own
    var changed = [];
    targets.forEach(function(x) {
      if (x.districtId !== null && districtLocked[x.districtId]) return;
      if (tool === 'eraser') {
        if (x.districtId === null) return;
        markDistrictDirty(x.districtId);
        x.districtId = null;
      } else {
        if (x.districtId === activeDistrictId) return;
        markDistrictDirty(x.districtId);
        markDistrictDirty(activeDistrictId);
        x.districtId = activeDistrictId;
      }
      changed.push(x);
    });
    return changed;
  }

  function ringHitsCircle(ring, cx, cy, r2) {
    if (pointInRing(cx, cy, ring)) return true;
    for (var i = 0; i < ring.length - 1; i++) {
      var ax = ring[i][0], ay = ring[i][1], dx = ring[i + 1][0] - ax, dy = ring[i + 1][1] - ay;
      var len2 = dx * dx + dy * dy;
      var t = len2 > 0 ? Math.max(0, Math.min(1, ((cx - ax) * dx + (cy - ay) * dy) / len2)) : 0;
      var px = ax + t * dx - cx, py = ay + t * dy - cy;
      if (px * px + py * py <= r2) return true;
    }
    return false;
  }

  var brushMemo = null;
  function shapesUnderBrush(clientX, clientY) {
    var w = screenToWorld(clientX, clientY);
    var rw = brushRadius / (baseScale * (base.w / view.w));
    var m = brushMemo;
    if (m && m.shapes === shapes && m.x === w.x && m.y === w.y && m.rw === rw && m.ix === getShapeIndex()) return m.out.slice();
    var r2 = rw * rw, out = [];
    var near = shapesInBox(w.x - rw, w.y - rw, w.x + rw, w.y + rw);
    for (var i = 0; i < near.length; i++) {
      var s = near[i];
      for (var r = 0; r < s.rings.length; r++) {
        if (ringHitsCircle(s.rings[r], w.x, w.y, r2)) { out.push(s); break; }
      }
    }
    brushMemo = { shapes: shapes, x: w.x, y: w.y, rw: rw, ix: getShapeIndex(), out: out };   // painting then outlining asks for the same spot twice
    return out.slice();
  }

  function brushPaintAt(clientX, clientY, tool) {
    brushCursor = { x: clientX, y: clientY };
    var hits = shapesUnderBrush(clientX, clientY), any = false;
    for (var i = 0; i < hits.length; i++) {
      applyToolTo(hits[i], tool, true).forEach(function(x) {
        recolorShape(x);
        strokeShapes.push(x);
        any = true;
      });
    }
    drawHoverOutline();
    if (any) {
      paintPending = true;
      queueFrame();
    }
  }

  var lastPaintCounty = null;
  function paintShapeAt(clientX, clientY) {
    if (brushActive()) { brushPaintAt(clientX, clientY, strokeTool); return; }
    var s = pickAt(clientX, clientY, true);
    if (!s || s === lastPaintShape) return;
    lastPaintShape = s;
    setHoverShape(s);
    showDetail(s);
    if (paintBy === 'county' || (paintBy === 'city' && s.city)) {
      var groupKey = paintBy + ':' + (paintBy === 'county' ? s.county : s.city);
      if (groupKey === lastPaintCounty) return;
      lastPaintCounty = groupKey;
    }
    var touched = applyToolTo(s, strokeTool, true);
    touched.forEach(function(x) {
      recolorShape(x);
      strokeShapes.push(x);
    });
    if (!touched.length) return;   // already that district: nothing to redraw (a mid-stroke frame draws without the district borders)
    paintPending = true;
    queueFrame();
  }

  var lastPaintX = 0, lastPaintY = 0;
  function paintAlong(x, y) {
    var dx = x - lastPaintX, dy = y - lastPaintY;
    var stepPx = brushActive() ? Math.max(4, brushRadius / 3) : 4;
    var steps = Math.max(1, Math.ceil(Math.sqrt(dx * dx + dy * dy) / stepPx));
    for (var i = 1; i <= steps; i++) paintShapeAt(lastPaintX + dx * i / steps, lastPaintY + dy * i / steps);
    lastPaintX = x;
    lastPaintY = y;
  }

  function endPaint() {
    if (!isPainting) return;
    isPainting = false;
    lastPaintShape = null;
    try { canvas.releasePointerCapture(activePointer); } catch (err) {}
    activePointer = null;
    if (strokeShapes.length) {
      hasUnsavedChanges = true;
      // Only whole units painted (no block pieces): the districts can be updated from the ones the stroke touched.
      var plain = !editor || strokeShapes.every(function(x) { return !x._atoms && !x._parent; });
      recomputeDistricts(plain);
    } else {
      draw();   // nothing changed, but a frame drawn mid-stroke had no borders: put them back
    }
    strokeShapes = [];
    if (editor) editor.finish();
  }

  canvas.addEventListener('pointerdown', function(e) {
    if (e.button !== undefined && e.button !== 0) return;
    var canPaint = activeTool === 'paint' && activeDistrictId !== null && !districtLocked[activeDistrictId];
    var canBrush = brushActive() && (canPaint || activeTool === 'eraser');
    if (canBrush || (dragPaintCheckbox.checked && (canPaint || activeTool === 'eraser'))) {
      isPainting = true;
      strokeTool = activeTool;
      activePointer = e.pointerId;
      canvas.setPointerCapture(e.pointerId);
      strokeShapes = [];
      lastPaintShape = null;
      lastPaintCounty = null;
      lastPaintX = e.clientX;
      lastPaintY = e.clientY;
      paintShapeAt(e.clientX, e.clientY);
      return;
    }
    setHoverShape(null);
    isPanning = true;
    moved = 0;
    lastX = e.clientX;
    lastY = e.clientY;
    activePointer = e.pointerId;
    canvas.setPointerCapture(e.pointerId);
    canvas.classList.add('panning');
  });

  canvas.addEventListener('pointermove', function(e) {
    if (isPainting) {
      if (e.pointerId === activePointer) paintAlong(e.clientX, e.clientY);
      return;
    }
    if (isPanning && e.pointerId === activePointer) {
      markBasemapBusy();
      noteMotion();
      var dxClient = e.clientX - lastX;
      var dyClient = e.clientY - lastY;
      moved += Math.abs(dxClient) + Math.abs(dyClient);
      lastX = e.clientX;
      lastY = e.clientY;
      panDX += dxClient;
      panDY += dyClient;
      panPending = true;
      queueFrame();
    } else if (brushActive()) {
      brushCursor = { x: e.clientX, y: e.clientY };
      drawHoverOutline();
    } else {
      var wantOutline = activeTool !== 'cursor';
      var s = pickAt(e.clientX, e.clientY, wantOutline);
      hoverWorld = screenToWorld(e.clientX, e.clientY);
      perfLastHover = performance.now();
      if (s) {
        // The panel only changes when the shape, its city-or-not reading, the tools or the data do (any data or colour
        // change redraws the map, which bumps fullDrawSerial), so moving within one shape skips the rebuild and its re-layouts.
        var inCity = s.city && cityPathByName[s.city] ? cityContains(s.city, hoverWorld.x, hoverWorld.y) : null;
        var key = fullDrawSerial + '|' + inCity + '|' + s.districtId + '|' + activeDistrictId + '|' + paintBy + '|' + activeTool;
        if (s !== detailShape || key !== hoverDetailKey) { hoverDetailKey = key; showDetail(s); }
      }
      setHoverShape(wantOutline ? s : null);
    }
  });
  canvas.addEventListener('pointerleave', function() {
    if (isPainting) return;
    if (brushActive()) { brushCursor = null; drawHoverOutline(); return; }
    setHoverShape(null);
  });

  function endPan(e) {
    if (!isPanning) return;
    isPanning = false;
    canvas.classList.remove('panning');
    if (moved < 4) {
      var s = pickAt(e.clientX, e.clientY, paintBy === 'block');
      if (s) {
        showDetail(s);
        var canPaintClick = activeTool === 'paint' && activeDistrictId !== null && !districtLocked[activeDistrictId];
        if (editor && paintBy === 'block' && editor.opened !== (s._parent || s)) {
          editor.openBlocks(s._parent || s);
        } else if (canPaintClick || activeTool === 'eraser') {
          if (applyToolTo(s, activeTool).length) {
            hasUnsavedChanges = true;
            recomputeDistricts();
          }
        }
      }
    }
    if (editor) editor.finish();
    try { canvas.releasePointerCapture(activePointer); } catch (err) {}
    activePointer = null;
  }

  canvas.addEventListener('pointerup', function(e) { endPaint(); endPan(e); });
  canvas.addEventListener('pointercancel', function(e) { endPaint(); endPan(e); });

  var countyAggCache = {};
  // ============================================================================
  // Detail box
  // Shows the figures of a hovered or selected unit, county, city or district.
  // ============================================================================
  function countyAggregate(county, field) {
    field = field || 'county';
    var cacheKey = field === 'county' ? county : field + '|' + county;
    if (countyAggCache[cacheKey]) return countyAggCache[cacheKey];
    var a = { dem: 0, rep: 0, other: 0, third: 0, pop: 0, pop20: 0, pop10: 0, pop00: 0, totreg: 0, km2: 0, margin: null, count: 0 };
    ETH_SUM_KEYS.forEach(function(k) { a[k] = 0; });
    EDU_KEYS.forEach(function(k) { a[k] = 0; });
    AGE_KEYS.forEach(function(k) { a[k] = 0; });
    ORIGIN_KEYS.forEach(function(k) { a[k] = 0; });
    LANG_KEYS.forEach(function(k) { a[k] = 0; });
    INC_KEYS.forEach(function(k) { a[k] = 0; });
    HOUS_KEYS.forEach(function(k) { a[k] = 0; });
    POP_MORE_KEYS.forEach(function(k) { a[k] = 0; });
    SHIFT_KEYS.forEach(function(k) { a[k] = 0; });
    var countyUnits = (field === 'city' ? shapesByCity[county] : field === 'county' ? shapesByCounty[county] : null) || (editor ? editor.parents : shapes);
    if (field === 'city' && cityShareCache[county]) countyUnits = cityShareItems(county);   // the city's real area: blocks cut at its line
    for (var i = 0; i < countyUnits.length; i++) {
      var x = countyUnits[i];
      if (x[field] !== county) continue;
      for (var sh = 0; sh < SHIFT_KEYS.length; sh++) a[SHIFT_KEYS[sh]] += x[SHIFT_KEYS[sh]];
      a.dem += x.dem;
      a.rep += x.rep;
      a.other += x.other;
      a.third += x.third || 0;
      a.pop += x.pop;
      a.pop20 += x.pop20;
      a.pop10 += x.pop10;
      a.pop00 += x.pop00;
      a.totreg += x.totreg || 0;
      a.km2 += shapeKm2(x);
      for (var e = 0; e < ETH_SUM_KEYS.length; e++) a[ETH_SUM_KEYS[e]] += x[ETH_SUM_KEYS[e]];
      for (var ed = 0; ed < EDU_KEYS.length; ed++) a[EDU_KEYS[ed]] += x[EDU_KEYS[ed]];
      for (var ag = 0; ag < AGE_KEYS.length; ag++) a[AGE_KEYS[ag]] += x[AGE_KEYS[ag]];
      for (var og = 0; og < ORIGIN_KEYS.length; og++) a[ORIGIN_KEYS[og]] += x[ORIGIN_KEYS[og]];
      for (var lk = 0; lk < LANG_KEYS.length; lk++) a[LANG_KEYS[lk]] += x[LANG_KEYS[lk]];
      for (var id = 0; id < INC_KEYS.length; id++) a[INC_KEYS[id]] += x[INC_KEYS[id]];
      for (var hd = 0; hd < HOUS_KEYS.length; hd++) a[HOUS_KEYS[hd]] += x[HOUS_KEYS[hd]];
      for (var vd = 0; vd < POP_MORE_KEYS.length; vd++) a[POP_MORE_KEYS[vd]] += x[POP_MORE_KEYS[vd]];
      a.count++;
    }
    if (field === 'city' && cityShareCache[county]) {
      Object.keys(a).forEach(function(k) {
        if (typeof a[k] === 'number' && k !== 'km2' && k !== 'count' && k.indexOf('_medw') < 0) a[k] = Math.round(a[k]);
      });
    }
    setMargin(a);
    setIncomeMedian(a);
    countyAggCache[cacheKey] = a;
    return a;
  }

  var cityShareCache = {}, cityShareBusy = {};
  function cityShareItems(name) {
    var keys = BLOCK_STATIC_KEYS.concat(BLOCK_DYNAMIC_KEYS);
    return cityShareCache[name].map(function(e) {
      var u = e.unit, o = { city: name };
      for (var i = 0; i < keys.length; i++) {
        var k = keys[i];
        var byVoters = BLOCK_DYNAMIC_KEYS.indexOf(k) >= 0 || k === 'totreg' || POP_MORE_KEYS.indexOf(k) >= 0;
        o[k] = (Number(u[k]) || 0) * (byVoters ? e.fv : e.fw);
      }
      o._km2 = shapeKm2(u) * e.fw;
      return o;
    });
  }
  var cityRecolorTimer = null, cityShareQueueOn = false;
  function requestCityShares(name, done) {
    if (!editor || !editor.cityShares || cityShareCache[name] || cityShareBusy[name]) { if (done) done(); return; }
    cityShareBusy[name] = true;
    editor.cityShares(name).then(function(list) {
      if (list) {
        cityShareCache[name] = list;
        countyAggCache = {};
        if (detailShape && detailShape.city === name) showDetail(detailShape);
        if (showCityResults && !cityRecolorTimer) cityRecolorTimer = setTimeout(function() { cityRecolorTimer = null; refreshGroupColors(); }, 300);
      }
    }).catch(function() {}).then(function() { delete cityShareBusy[name]; if (done) done(); });
  }
  function requestAllCityShares() {
    if (!editor || !editor.cityShares || cityShareQueueOn) return;
    var names = Object.keys(shapesByCity).filter(function(n) { return !cityShareCache[n]; });
    cityShareQueueOn = true;
    (function next() {
      if (!showCityResults || !names.length) { cityShareQueueOn = false; return; }
      requestCityShares(names.shift(), function() { setTimeout(next, 0); });
    })();
  }

  var detailShape = null, hoverDetailKey = '';
  var hoverDistrictMode = false;
  var shownInfoDistrictId = null;
  function infoDistrictId() {
    if (hoverDistrictMode && detailShape && detailShape.districtId !== null) return detailShape.districtId;
    return activeDistrictId;
  }
  var detailHeading = document.getElementById('detail-heading');
  function updateDetailHeading() {
    detailHeading.textContent = detailGroupKind === 'county' ? 'County' : detailGroupKind === 'city' ? 'City' : fillGeoTemplate('{Unit}');
  }
  var detailGroupKind = '';
  var hoverWorld = null;   // the pointer's place on the map while hovering
  function showDetail(shape) {
    var freeUnit = shape.districtId === null;
    var byCity = ((paintBy === 'city') || (showCityResults && freeUnit && cityShown(shape.city))) && !!shape.city;   // a unit in no city shows as itself
    if (byCity && paintBy !== 'city' && hoverWorld && cityPathByName[shape.city] &&
        !cityContains(shape.city, hoverWorld.x, hoverWorld.y)) byCity = false;
    var byCounty = !byCity && (paintBy === 'county' || (showCountyResults && freeUnit));
    var byGroup = byCounty || byCity;
    detailGroupKind = byCity ? 'city' : byCounty ? 'county' : '';
    if (byCity) requestCityShares(shape.city);
    updateDetailHeading();
    var s = byCity ? countyAggregate(shape.city, 'city') : byCounty ? countyAggregate(shape.county) : shape;
    var totalAll = s.dem + s.rep + s.other;
    placeholder.hidden = true;
    detail.hidden = false;
    elPrecinct.textContent = byCity ? shape.city : byCounty ? shape.county + ' County' : shape.precinct;
    elCounty.textContent = byGroup ? s.count.toLocaleString() + ' ' + geoUnit(true) : shape.county + ' County';
    var shownDistrict = shape.districtId;
    if (byGroup && shownDistrict !== null) {
      var cList = (byCity ? shapesByCity[shape.city] : shapesByCounty[shape.county]) || [shape];
      for (var ci = 0; ci < cList.length; ci++) if (cList[ci].districtId !== shownDistrict) { shownDistrict = null; break; }
    }
    var elDistrictLine = document.getElementById('d-district');
    elDistrictLine.hidden = shownDistrict === null;
    elDistrictLine.textContent = shownDistrict === null ? '' : districtLabel(shownDistrict);
    elCounty.style.marginBottom = shownDistrict === null ? '' : '0';
    elDem.textContent = s.dem.toLocaleString();
    elRep.textContent = s.rep.toLocaleString();
    var third3 = activeRace && activeRace.threeWay ? Math.min(s.third || 0, s.other) : s.other;   // the third column's own votes
    elOther.textContent = third3.toLocaleString();
    elRest.textContent = (s.other - third3).toLocaleString();
    if (totalAll > 0) {
      elDemPct.textContent = '(' + (s.dem / totalAll * 100).toFixed(1) + '%)';
      elRepPct.textContent = '(' + (s.rep / totalAll * 100).toFixed(1) + '%)';
      elOtherPct.textContent = '(' + (third3 / totalAll * 100).toFixed(1) + '%)';
      elRestPct.textContent = '(' + ((s.other - third3) / totalAll * 100).toFixed(1) + '%)';
    } else {
      elDemPct.textContent = '';
      elRepPct.textContent = '';
      elOtherPct.textContent = '';
      elRestPct.textContent = '';
    }
    if (s.margin === null) {
      elMargin.textContent = 'no data';
      elMargin.className = 'n';
    } else {
      var who = leaderName(s, activeRace);
      elMargin.textContent = who + ' +' + Math.abs(s.margin * 100).toFixed(1) + ' pts';
      elMargin.className = 'n ' + (s.lead === 'x' ? 'other-text' : s.margin > 0 ? 'dem-text' : s.margin < 0 ? 'rep-text' : '');   // the leader's colour (the race's own Dem / Rep colours)
      elMargin.style.color = s.lead === 'x' ? (activeRace.threeWay ? (activeRace.otherColor || OTHER_HEX) : OTHER_HEX) : '';
    }
    var tv = turnoutOf(s);
    document.getElementById('d-turnout').textContent = tv === null ? 'no data' : (tv * 100).toFixed(1) + '%';
    updateShiftRows('d', s);
    detailShape = shape;
    if (hoverDistrictMode && infoDistrictId() !== shownInfoDistrictId) updateDistrictInfo();
    fillPopRow('d', s, currentState.geo === 'blockgroup');
    fitName(elDemName);
    fitName(elRepName);
  }

  var settingsPanel = document.getElementById('settings-panel');
  var backdrop = document.getElementById('backdrop');
  var navButtons = {
    'map-settings': document.getElementById('nav-map-settings'),
    'overlays': document.getElementById('nav-overlays'),
    'tools': document.getElementById('nav-tools'),
    'sources': document.getElementById('nav-sources'),
    'debug': document.getElementById('nav-debug'),
  };
  var panelSections = {
    'map-settings': document.getElementById('panel-map-settings'),
    'overlays': document.getElementById('panel-overlays'),
    'tools': document.getElementById('panel-tools'),
    'sources': document.getElementById('panel-sources'),
    'debug': document.getElementById('panel-debug'),
  };
  var activePanel = null;

  function showPanel(key) {
    Object.keys(navButtons).forEach(function(k) {
      navButtons[k].classList.toggle('active', k === key);
      panelSections[k].hidden = k !== key;
    });
    settingsPanel.classList.add('open');
    if (key !== 'tools') clearToolMarks();
    activePanel = key;
  }
  function closePanel() {
    settingsPanel.classList.remove('open');
    Object.keys(navButtons).forEach(function(k) { navButtons[k].classList.remove('active'); });
    backdrop.classList.remove('open');
    activePanel = null;
    clearToolMarks();
  }
  Object.keys(navButtons).forEach(function(key) {
    navButtons[key].addEventListener('click', function() {
      if (activePanel === key) closePanel(); else showPanel(key);
    });
  });
  document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape' && activePanel !== null && !e.target.matches('input[type="text"], input[type="number"]')) closePanel();
  });

  // ============================================================================
  // Contiguity and unassigned checks
  // Finds problems in the districts, then zooms to and circles them one by one.
  // ============================================================================
  var toolMark = null;            // { box, rings } the item currently pointed out
  var toolHighlightAll = false;   // paint every unassigned unit
  var toolSkipEmpty = true;
  var contigIssues = [], contigIdx = 0, contigToken = 0;
  var contigOk = {};
  function setContigOk(list) {
    contigOk = {};
    (Array.isArray(list) ? list : []).forEach(function(key) { contigOk[String(key)] = true; });
    syncClearOk();
  }
  function syncClearOk() {
    var btn = document.getElementById('tools-contig-clearok');
    if (btn) btn.hidden = Object.keys(contigOk).length === 0;
  }
  var unassignedList = [], unassignedIdx = 0;

  function clearToolMarks() {
    contigToken++;
    var had = toolMark !== null || toolHighlightAll;
    toolMark = null;
    toolHighlightAll = false;
    var cb = document.getElementById('tools-unassigned-all');
    if (cb) cb.checked = false;
    if (had) draw();
  }

  function drawToolMarks(cssScale, lod, vx0, vx1, vy0, vy1) {
    if (!toolMark && !toolHighlightAll) return;
    ctx.lineJoin = 'round';
    if (toolHighlightAll) {
      ctx.fillStyle = 'rgba(255, 0, 200, 0.6)';
      var onScreen = visibleShapesIn(vx0, vy0, vx1, vy1);
      for (var i = 0; i < onScreen.length; i++) {
        var s = onScreen[i];
        if (s.districtId !== null || (toolSkipEmpty && !(s.pop > 0))) continue;
        ctx.fill(shapePath(s, lod));
      }
    }
    if (toolMark) {
      var box = toolMark.box, cx = (box[0] + box[2]) / 2, cy = (box[1] + box[3]) / 2;
      var r = Math.max(Math.max(box[2] - box[0], box[3] - box[1]) * 0.7, 18 / cssScale);
      ctx.beginPath();
      toolMark.rings.forEach(function(ring) {
        for (var p = 0; p < ring.length; p++) { if (p) ctx.lineTo(ring[p][0], ring[p][1]); else ctx.moveTo(ring[p][0], ring[p][1]); }
        ctx.closePath();
      });
      ctx.lineWidth = 6 / cssScale; ctx.strokeStyle = '#000000'; ctx.stroke();
      ctx.lineWidth = 3 / cssScale; ctx.strokeStyle = '#ffe600'; ctx.stroke();
      ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2);
      ctx.lineWidth = 6 / cssScale; ctx.strokeStyle = '#000000'; ctx.stroke();
      ctx.lineWidth = 3 / cssScale; ctx.strokeStyle = '#ffe600'; ctx.stroke();
    }
  }

  function zoomToToolBox(b) {
    var e = Math.max(b[2] - b[0], b[3] - b[1]) * 1.5 + 0.5;
    zoomToBox([b[0] - e, b[1] - e, b[2] + e, b[3] + e]);
    var ph = settingsPanel.offsetHeight;
    if (ph > 0) {
      view.y += ph / 2 / (baseScale * base.w / view.w);
      clampView();
      draw();
    }
  }
  function ringBox(ring) {
    var b = [Infinity, Infinity, -Infinity, -Infinity];
    for (var i = 0; i < ring.length; i++) {
      b[0] = Math.min(b[0], ring[i][0]); b[1] = Math.min(b[1], ring[i][1]);
      b[2] = Math.max(b[2], ring[i][0]); b[3] = Math.max(b[3], ring[i][1]);
    }
    return b;
  }

  function ringsWithin(rings, ring, box, gap) {
    var x0 = box[0] - gap, y0 = box[1] - gap, x1 = box[2] + gap, y1 = box[3] + gap, gap2 = gap * gap;
    for (var r = 0; r < rings.length; r++) {
      var sr = rings[r];
      for (var v = 0; v < sr.length; v++) {
        var px = sr[v][0], py = sr[v][1];
        if (px < x0 || px > x1 || py < y0 || py > y1) continue;
        for (var i = 0; i + 1 < ring.length; i++) {
          var ax = ring[i][0], ay = ring[i][1], dx = ring[i + 1][0] - ax, dy = ring[i + 1][1] - ay;
          var len2 = dx * dx + dy * dy, t = len2 > 0 ? ((px - ax) * dx + (py - ay) * dy) / len2 : 0;
          t = t < 0 ? 0 : t > 1 ? 1 : t;
          var ex = ax + t * dx - px, ey = ay + t * dy - py;
          if (ex * ex + ey * ey <= gap2) return true;
        }
      }
    }
    return false;
  }
  var ISLAND_GAP = 0.6;   // map units; about 300 m
  function pieceTouchesOthers(k, rings, box) {
    var x0 = box[0] - ISLAND_GAP, y0 = box[1] - ISLAND_GAP, x1 = box[2] + ISLAND_GAP, y1 = box[3] + ISLAND_GAP;
    for (var si = 0; si < shapes.length; si++) {
      var s = shapes[si];
      if (s.districtId === k) continue;
      var b = s.bbox;
      if (!b || b[2] < x0 || b[0] > x1 || b[3] < y0 || b[1] > y1) continue;
      for (var r = 0; r < rings.length; r++) {
        if (ringsWithin(s.rings, rings[r], ringBox(rings[r]), ISLAND_GAP)) return true;
      }
    }
    return false;
  }

  var CONNECT_GAP = 0.1;   // map units; about 50 m
  function vertsNearEdges(vertRings, edgeRings, x0, y0, x1, y1, gap) {
    var gap2 = gap * gap;
    for (var r = 0; r < vertRings.length; r++) {
      var vr = vertRings[r];
      for (var v = 0; v < vr.length; v++) {
        var px = vr[v][0], py = vr[v][1];
        if (px < x0 || px > x1 || py < y0 || py > y1) continue;
        for (var q = 0; q < edgeRings.length; q++) {
          var er = edgeRings[q];
          for (var i = 0; i + 1 < er.length; i++) {
            var ax = er[i][0], ay = er[i][1], dx = er[i + 1][0] - ax, dy = er[i + 1][1] - ay;
            var len2 = dx * dx + dy * dy, t = len2 > 0 ? ((px - ax) * dx + (py - ay) * dy) / len2 : 0;
            t = t < 0 ? 0 : t > 1 ? 1 : t;
            var ex = ax + t * dx - px, ey = ay + t * dy - py;
            if (ex * ex + ey * ey <= gap2) return true;
          }
        }
      }
    }
    return false;
  }
  function unitsTouch(a, b) {
    var ba = a.bbox, bb = b.bbox, g = CONNECT_GAP;
    var x0 = Math.max(ba[0], bb[0]) - g, x1 = Math.min(ba[2], bb[2]) + g, y0 = Math.max(ba[1], bb[1]) - g, y1 = Math.min(ba[3], bb[3]) + g;
    if (x0 > x1 || y0 > y1) return false;
    return vertsNearEdges(a.rings, b.rings, x0, y0, x1, y1, g) || vertsNearEdges(b.rings, a.rings, x0, y0, x1, y1, g);
  }
  function districtComponents(list) {
    var order = list.map(function(_, i) { return i; }).sort(function(p, q) { return list[p].bbox[0] - list[q].bbox[0]; });
    var parent = list.map(function(_, i) { return i; });
    function find(x) { while (parent[x] !== x) { parent[x] = parent[parent[x]]; x = parent[x]; } return x; }
    for (var oi = 0; oi < order.length; oi++) {
      var i = order[oi], bi = list[i].bbox;
      for (var oj = oi + 1; oj < order.length; oj++) {
        var j = order[oj], bj = list[j].bbox;
        if (bj[0] > bi[2] + CONNECT_GAP) break;
        if (bj[3] < bi[1] - CONNECT_GAP || bj[1] > bi[3] + CONNECT_GAP) continue;
        var ri = find(i), rj = find(j);
        if (ri === rj) continue;
        if (unitsTouch(list[i], list[j])) parent[ri] = rj;
      }
    }
    var groups = {};
    for (var n = 0; n < list.length; n++) {
      var root = find(n);
      (groups[root] = groups[root] || []).push(list[n]);
    }
    return Object.keys(groups).map(function(key) { return groups[key]; });
  }

  function runContiguityCheck() {
    var result = document.getElementById('tools-contig-result'), nav = document.getElementById('tools-contig-nav');
    var token = ++contigToken, k = 1, issues = [], checked = 0, islands = 0, dismissed = 0;
    nav.hidden = true;
    toolMark = null;
    draw();
    if (districtCount < 1) { result.textContent = 'Create some districts first.'; return; }
    result.textContent = 'Checking…';
    var byDistrict = {};
    for (var i = 0; i < shapes.length; i++) {
      var sh = shapes[i];
      if (sh.districtId === null || !sh.rings.length) continue;
      (byDistrict[sh.districtId] = byDistrict[sh.districtId] || []).push(sh);
    }
    function step() {
      if (token !== contigToken) return;
      var t0 = Date.now();
      while (k <= districtCount && Date.now() - t0 < 40) {
        var list = byDistrict[k];
        if (list) {
          checked++;
          var comps = districtComponents(list);
          if (comps.length > 1) {
            comps.forEach(function(c) {
              c.size = 0;
              c.forEach(function(u) { c.size += u.bboxArea || 0; });
            });
            comps.sort(function(a, b) { return b.size - a.size; });
            var totalSize = comps.reduce(function(a, c) { return a + c.size; }, 0);
            for (var q = 1; q < comps.length; q++) {
              var c = comps[q], rings = [], box = [Infinity, Infinity, -Infinity, -Infinity], people = 0;
              c.forEach(function(u) {
                people += u.pop || 0;
                u.rings.forEach(function(r) { rings.push(r); });
                box[0] = Math.min(box[0], u.bbox[0]); box[1] = Math.min(box[1], u.bbox[1]);
                box[2] = Math.max(box[2], u.bbox[2]); box[3] = Math.max(box[3], u.bbox[3]);
              });
              var okKey = k + '#' + c.map(function(u) { return u._id || (u.county + '|' + u.precinct); }).sort()[0];
              if (contigOk[okKey]) { dismissed++; continue; }
              if (!pieceTouchesOthers(k, rings, box)) { islands++; continue; }
              issues.push({ k: k, key: okKey, rings: rings, box: box, units: c.length, people: people });
            }
          }
        }
        k++;
      }
      if (k <= districtCount) { setTimeout(step, 0); return; }
      contigIssues = issues;
      contigIdx = 0;
      var districtsWith = {};
      issues.forEach(function(x) { districtsWith[x.k] = true; });
      var nWith = Object.keys(districtsWith).length;
      var msg = issues.length
        ? 'Found ' + issues.length + ' disconnected piece' + (issues.length === 1 ? '' : 's') + ' in ' + nWith + ' district' + (nWith === 1 ? '' : 's') + '.'
        : (checked ? 'All ' + checked + ' districts are contiguous.' : 'No districts have anything assigned yet.');
      if (islands) msg += ' Ignored ' + islands + ' island piece' + (islands === 1 ? '' : 's') + ' surrounded by water.';
      if (dismissed) msg += ' ' + dismissed + ' marked OK.';
      result.textContent = msg;
      syncClearOk();
      if (issues.length) { nav.hidden = false; showContigIssue(0); }
    }
    setTimeout(step, 0);
  }
  function showContigIssue(i) {
    if (!contigIssues.length) return;
    contigIdx = (i + contigIssues.length) % contigIssues.length;
    var it = contigIssues[contigIdx];
    toolMark = { box: it.box, rings: it.rings };
    document.getElementById('tools-contig-pos').textContent = (contigIdx + 1) + ' of ' + contigIssues.length + ' \u00b7 ' + districtLabel(it.k) +
      ' (separate piece: ' + it.units + ' ' + geoUnit(it.units !== 1) + ', ' + Math.round(it.people).toLocaleString() + ' people)';
    zoomToToolBox(it.box);
  }

  function findUnassigned() {
    var result = document.getElementById('tools-unassigned-result'), nav = document.getElementById('tools-unassigned-nav');
    var list = [], people = 0, totalPeople = 0;
    for (var i = 0; i < shapes.length; i++) {
      var s = shapes[i];
      totalPeople += s.pop || 0;
      if (s.districtId !== null) continue;
      if (toolSkipEmpty && !(s.pop > 0)) continue;
      list.push(s);
      people += s.pop || 0;
    }
    list.sort(function(a, b) { return (b.pop || 0) - (a.pop || 0); });
    unassignedList = list;
    unassignedIdx = 0;
    toolMark = null;
    if (!list.length) {
      nav.hidden = true;
      result.textContent = 'Every ' + geoUnit(false) + (toolSkipEmpty ? ' with people' : '') + ' is in a district.';
      draw();
      return;
    }
    result.textContent = list.length.toLocaleString() + ' unassigned ' + geoUnit(list.length !== 1) + ' \u00b7 ' + Math.round(people).toLocaleString() + ' people' +
      (totalPeople > 0 ? ' (' + (people / totalPeople * 100).toFixed(1) + '% of the map)' : '') + '. Largest first.';
    nav.hidden = false;
    showUnassigned(0);
  }
  function showUnassigned(i) {
    if (!unassignedList.length) return;
    unassignedIdx = (i + unassignedList.length) % unassignedList.length;
    var s = unassignedList[unassignedIdx];
    toolMark = { box: s.bbox, rings: s.rings };
    document.getElementById('tools-unassigned-pos').textContent = (unassignedIdx + 1).toLocaleString() + ' of ' + unassignedList.length.toLocaleString() + ' \u00b7 ' +
      s.precinct + ', ' + s.county + ' County \u00b7 ' + Math.round(s.pop || 0).toLocaleString() + ' people';
    zoomToToolBox(s.bbox);
  }
  function syncUnassignedLabels() {
    document.getElementById('tools-unassigned-title').textContent = 'Unassigned ' + capFirst(geoUnit(true));
    document.getElementById('tools-unassigned-hint').textContent = 'Finds ' + geoUnit(true) + ' that are not in any district yet. Each is zoomed to and circled; flip through them.';
    document.getElementById('tools-unassigned-skip-label').textContent = 'Ignore ' + geoUnit(true) + ' with no people';
  }
  syncUnassignedLabels();
  document.getElementById('nav-tools').addEventListener('click', syncUnassignedLabels);
  document.getElementById('tools-contig-run').addEventListener('click', runContiguityCheck);
  document.getElementById('tools-contig-ok').addEventListener('click', function() {
    if (!contigIssues.length) return;
    var gone = contigIssues.splice(contigIdx, 1)[0];
    contigOk[gone.key] = true;
    hasUnsavedChanges = true;
    syncClearOk();
    var result = document.getElementById('tools-contig-result');
    if (!contigIssues.length) {
      document.getElementById('tools-contig-nav').hidden = true;
      toolMark = null;
      result.textContent = 'No disconnected pieces left. ' + Object.keys(contigOk).length + ' marked OK.';
      draw();
      return;
    }
    result.textContent = contigIssues.length + ' disconnected piece' + (contigIssues.length === 1 ? '' : 's') + ' left. ' + Object.keys(contigOk).length + ' marked OK.';
    showContigIssue(contigIdx >= contigIssues.length ? 0 : contigIdx);
  });
  document.getElementById('tools-contig-clearok').addEventListener('click', function() {
    contigOk = {};
    hasUnsavedChanges = true;
    syncClearOk();
    runContiguityCheck();
  });
  document.getElementById('tools-contig-prev').addEventListener('click', function() { showContigIssue(contigIdx - 1); });
  document.getElementById('tools-contig-next').addEventListener('click', function() { showContigIssue(contigIdx + 1); });
  document.getElementById('tools-unassigned-run').addEventListener('click', findUnassigned);
  document.getElementById('tools-unassigned-prev').addEventListener('click', function() { showUnassigned(unassignedIdx - 1); });
  document.getElementById('tools-unassigned-next').addEventListener('click', function() { showUnassigned(unassignedIdx + 1); });
  document.getElementById('tools-unassigned-skip').addEventListener('change', function() {
    toolSkipEmpty = this.checked;
    draw();
  });
  document.getElementById('tools-unassigned-all').addEventListener('change', function() {
    toolHighlightAll = this.checked;
    draw();
  });

  var debugOn = false, debugTimer = null, debugFrames = 0, debugDrawMs = 0, debugLastMs = 0, debugRaf = 0, debugRafId = 0, debugSince = 0;
  var debugHud = document.getElementById('debug-hud');
  var debugFull = 0, debugParts = {}, dbgLast = 0, dbgNote = '';
  // ============================================================================
  // Debug and performance tools
  // Times the heavy page functions, records performance reports and shows the debug readout.
  // ============================================================================
  function dbgMark(name) {
    if (!debugOn && !perfRec) return;
    var now = performance.now(), d = now - dbgLast;
    if (debugOn) debugParts[name] = (debugParts[name] || 0) + d;
    if (perfRec) {
      var pa = perfRec.parts[name]; if (!pa) pa = perfRec.parts[name] = [];
      perfPush(pa, d);
      perfRec.cur[name] = (perfRec.cur[name] || 0) + d;   // this redraw's own steps (for the worst-moments list)
    }
    dbgLast = now;
  }
  var dbgOps = {}, dbgLongN = 0, dbgLongMax = 0, dbgLongObs = null;
  // Times a function for the debug readout and, while a performance report records, for the report.
  // perfOnly: only the report times it (keeps the debug readout's list as it was).
  function dbgWrap(name, fn, perfOnly) {
    return function() {
      var dbg = debugOn && !perfOnly, rec = !!perfRec;
      if (!dbg && !rec) return fn.apply(this, arguments);
      var t0 = performance.now();
      if (rec) perfOpEnter();
      try { return fn.apply(this, arguments); }
      finally {
        var d = performance.now() - t0;
        if (rec) perfOpExit(name, d);
        if (dbg) {
          var o = dbgOps[name] || (dbgOps[name] = { n: 0, tick: 0, last: 0, worst: 0, sum: 0 });
          o.n++; o.tick++; o.last = d; o.sum += d; if (d > o.worst) o.worst = d;
        }
      }
    };
  }
  function dbgIssueText(secs) {
    var lines = [], warn = [];
    var fps = debugRaf / secs;
    if (debugRaf > 0 && fps < 20) warn.push('Page FPS is only ' + fps.toFixed(0) + ' (the page is struggling)');
    var mem = performance.memory;
    if (mem && mem.usedJSHeapSize / mem.jsHeapSizeLimit > 0.75) warn.push('JS heap is over 75% of its limit');
    if (dbgLongN) warn.push(dbgLongN + ' long task' + (dbgLongN > 1 ? 's' : '') + ' (over 50 ms) this tick, longest ' + dbgLongMax.toFixed(0) + ' ms');
    Object.keys(dbgOps).sort(function(a, b) { return dbgOps[b].worst - dbgOps[a].worst; }).forEach(function(k) {
      var o = dbgOps[k], flag = '';
      if (o.last > 100) { flag = ' !'; warn.push(k + ' took ' + o.last.toFixed(0) + ' ms'); }
      if (o.tick >= 3) { flag += ' x'; warn.push(k + ' ran ' + o.tick + ' times in half a second (repeated work)'); }
      lines.push((k + '                         ').slice(0, 22) + o.last.toFixed(0) + ' ms (avg ' + (o.sum / o.n).toFixed(0) + ', worst ' + o.worst.toFixed(0) + ', x' + o.n + ')' + flag);
      o.tick = 0;
    });
    dbgLongN = 0; dbgLongMax = 0;
    var out = '';
    if (lines.length) out += '\n-- slow-prone functions: last / avg / worst --\n' + lines.join('\n');
    if (warn.length) out += '\n-- possible issues --\n' + warn.map(function(w) { return '! ' + w; }).join('\n');
    return out;
  }
  function debugFrame(ms) { debugFrames++; debugDrawMs += ms; debugLastMs = ms; if (ms > 0) debugFull++; }

  // ============================================================================
  // Performance report
  // While recording, every page frame, map redraw, timed function, slow input, long browser frame and memory sample
  // is logged with what the user was doing at the time (panning, zooming, painting, hovering, ...). The report then
  // ranks what took the time, so a "it lags" complaint can be traced to its cause. An automatic test runs a fixed
  // set of moves so reports from different computers can be compared.
  // ============================================================================
  var perfRec = null, perfTimer = null, perfRafId = 0, perfObservers = [], borderKind = '', borderError = '', borderSafeMode = false;
  var perfLastWheel = 0, perfLastHover = 0, perfLastUi = 0, perfLastVis = 0, perfBench = '', perfStack = [];
  var PERF_LIST_CAP = 20000;   // samples kept per list (a long recording keeps its first ones)
  ['pointerdown', 'keydown', 'input'].forEach(function(type) {
    document.addEventListener(type, function(e) { if (e.target !== canvas) perfLastUi = performance.now(); }, true);
  });
  function perfActivity() {
    if (perfBench) return 'test: ' + perfBench;
    if (shotBusy) return 'screenshot';
    var now = performance.now();
    if (isPainting) return 'painting';
    if (isPanning) return 'panning';
    if (now - perfLastWheel < 300) return 'zooming';
    if (now - perfLastUi < 600) return 'panels/buttons';
    if (now - perfLastHover < 300) return 'hovering';
    return 'idle';
  }
  function perfPush(list, v) { if (list.length < PERF_LIST_CAP) list.push(v); }
  function perfStats(a) {
    if (!a.length) return { n: 0, avg: 0, p50: 0, p95: 0, max: 0, sum: 0 };
    var s = a.slice().sort(function(x, y) { return x - y; }), sum = 0, i;
    for (i = 0; i < s.length; i++) sum += s[i];
    return { n: s.length, avg: sum / s.length, p50: s[Math.floor(s.length * 0.5)], p95: s[Math.min(s.length - 1, Math.floor(s.length * 0.95))], max: s[s.length - 1], sum: sum };
  }
  function perfKeepWorst(list, item, n) {
    if (list.length >= n && item.ms <= list[list.length - 1].ms) return;
    list.push(item);
    list.sort(function(a, b) { return b.ms - a.ms; });
    if (list.length > n) list.length = n;
  }
  function perfAct(name) {
    var a = perfRec.acts[name];
    if (!a) a = perfRec.acts[name] = { gaps: [], ms: 0, redraws: 0, redrawMs: 0, busy: 0, longMs: 0 };
    return a;
  }
  function perfSec(t) {
    var r = perfRec, i = Math.min(3600, Math.max(0, Math.floor((t - r.t0) / 1000)));
    return r.secs[i] || (r.secs[i] = { frames: 0, worstGap: 0, slow: 0, redraws: 0, redrawMs: 0, longMs: 0, acts: {} });
  }
  // What the user was doing at time t (from the per-frame log; observers report their entries a little late).
  function perfActAt(t) {
    var r = perfRec, a = r.rafT, lo = 0, hi = a.length - 1;
    if (hi < 0) return perfActivity();
    if (t < a[0]) return r.rafAct[0];
    while (lo < hi) { var mid = (lo + hi + 1) >> 1; if (a[mid] <= t) lo = mid; else hi = mid - 1; }
    return r.rafAct[lo];
  }
  // Timed functions: total time, and "self" time with the timed functions they call taken out, so nothing counts twice.
  function perfOpEnter() { perfStack.push(0); }
  function perfOpExit(name, d) {
    var child = perfStack.length ? perfStack.pop() : 0, self = Math.max(0, d - child);
    if (perfStack.length) perfStack[perfStack.length - 1] += d;
    var r = perfRec;
    if (!r) return;
    var act = perfActivity(), o = r.ops[name];
    if (!o) o = r.ops[name] = { n: 0, sum: 0, self: 0, max: 0, list: [], byAct: {} };
    o.n++; o.sum += d; o.self += self; if (d > o.max) o.max = d;
    perfPush(o.list, d);
    o.byAct[act] = (o.byAct[act] || 0) + self;
    if (!perfStack.length) perfAct(act).busy += d;   // outermost call: main-thread time the page's own code took
    if (d >= 8 && r.opLog.length < PERF_LIST_CAP) r.opLog.push({ t: performance.now() - d - r.t0, ms: d, name: name });
  }
  function perfFrame(ms, lod, lean) {
    var r = perfRec, now = performance.now(), act = perfActivity();
    var fr = { t: now - ms - r.t0, ms: ms, act: act, lod: lod, lean: lean, vis: perfLastVis, parts: r.cur };
    r.cur = {};
    perfPush(r.frames, fr);
    r.lods[lod] = (r.lods[lod] || 0) + 1;
    if (lean) r.lean++;
    var a = perfAct(act); a.redraws++; a.redrawMs += ms;
    var s = perfSec(now); s.redraws++; s.redrawMs += ms;
  }
  function perfHeapSample() {
    var mem = performance.memory, r = perfRec;
    if (!mem || !r) return;
    var mb = mem.usedJSHeapSize / 1048576, last = r.heap.length ? r.heap[r.heap.length - 1] : mb;
    if (last - mb > 8) { r.gcDrops++; r.gcFreed += last - mb; }   // the heap shrank: a garbage collection ran
    perfPush(r.heap, mb);
  }
  function perfRafLoop(t) {
    var r = perfRec;
    if (!r) return;
    var act = perfActivity();
    if (r.lastRaf) {
      var gap = t - r.lastRaf, a = perfAct(act), s = perfSec(t);
      perfPush(r.gaps, gap);
      perfPush(a.gaps, gap); a.ms += gap;
      s.frames++; if (gap > s.worstGap) s.worstGap = gap; if (gap > 50) s.slow++;
      s.acts[act] = (s.acts[act] || 0) + gap;
      if (gap > 50) perfKeepWorst(r.worstGaps, { t: r.lastRaf - r.t0, ms: gap, act: act }, 15);
    }
    r.lastRaf = t;
    if (r.rafT.length < 200000) { r.rafT.push(t); r.rafAct.push(act); }
    perfRafId = requestAnimationFrame(perfRafLoop);
  }
  function perfObserve(type, fn, extra) {
    try {
      var supported = (window.PerformanceObserver && PerformanceObserver.supportedEntryTypes) || [];
      if (supported.indexOf(type) < 0) { perfRec.unsupported.push(type); return; }
      var ob = new PerformanceObserver(function(list) {
        if (!perfRec) return;
        list.getEntries().forEach(function(en) { try { fn(en); } catch (err) {} });
      });
      var opts = { type: type, buffered: false };
      for (var k in extra || {}) opts[k] = extra[k];
      ob.observe(opts);
      perfObservers.push(ob);
    } catch (err) { perfRec.unsupported.push(type); }
  }
  // The graphics card the browser draws with. A software renderer (no GPU) makes every frame slow.
  function perfGpuInfo() {
    try {
      var c = document.createElement('canvas'), gl = c.getContext('webgl') || c.getContext('experimental-webgl');
      if (!gl) return 'WebGL unavailable (graphics acceleration may be turned off)';
      var ext = gl.getExtension('WEBGL_debug_renderer_info');
      var s = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) + '  (' + gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) + ')' : String(gl.getParameter(gl.RENDERER));
      var lose = gl.getExtension('WEBGL_lose_context');
      if (lose) lose.loseContext();
      return s;
    } catch (err) { return 'unknown (' + err + ')'; }
  }
  // A fixed drawing job on a canvas the size of the map's: lower is faster. Compare it between computers.
  function perfCanvasProbe() {
    try {
      var w = Math.max(200, canvas.width), h = Math.max(200, canvas.height), c = document.createElement('canvas');
      c.width = w; c.height = h;
      var x = c.getContext('2d'), p = new Path2D(), seed = 7;
      function rnd() { seed = (seed * 16807) % 2147483647; return seed / 2147483647; }
      for (var i = 0; i < 4000; i++) {
        var px = rnd() * w, py = rnd() * h;
        p.moveTo(px, py); p.lineTo(px + 24 * rnd(), py + 24 * rnd()); p.lineTo(px - 24 * rnd(), py + 24 * rnd()); p.closePath();
      }
      x.getImageData(0, 0, 1, 1);
      var t0 = performance.now();
      for (var k = 0; k < 6; k++) {
        x.fillStyle = 'hsl(' + (k * 60) + ', 60%, 50%)'; x.fill(p);
        x.strokeStyle = '#000000'; x.lineWidth = 1; x.stroke(p);
      }
      x.getImageData(0, 0, 1, 1);   // waits for the drawing to really finish
      var ms = performance.now() - t0;
      c.width = c.height = 1;
      return ms;
    } catch (err) { return -1; }
  }
  function perfSettings() {
    var s = [];
    function add(k, v) { try { s.push(k + ' ' + v()); } catch (err) { s.push(k + ' ?'); } }
    add('race               ', function() { return activeRace ? activeRace.year + ' ' + activeRace.label : 'none'; });
    add('colour layer       ', function() { return layerMode + (layerMode === 'population' ? ' (' + popKey + ')' : '') + ', shift mode ' + (shiftMode ? 'on' : 'off'); });
    add('districts          ', function() { return districtCount + ', colour ' + districtColorMode + ', borders ' + (mapView.borders ? 'on' : 'off') + ', split pieces ' + (mapView.pieces ? 'on' : 'off') + ', labels ' + (showDistrictLabels ? 'on' : 'off') + ', highlight ' + (highlightDistrict ? 'on' : 'off'); });
    add('county/city results', function() { return (showCountyResults ? 'county on' : 'county off') + ', ' + (showCityResults ? 'city on' : 'city off'); });
    add('overlay lines      ', function() { return 'county ' + (showCountyBorders ? 'on' : 'off') + ', city ' + (showCityBorders ? 'on' : 'off') + ', uploaded overlay ' + (overlayPath ? 'on' : 'off'); });
    add('background map     ', function() { return basemapOn ? 'on, place labels ' + (placeLabelsOn ? (placeLabelsBehind ? 'behind' : 'on top') : 'off') : 'off'; });
    add('shape opacity      ', function() { return shapeAlpha < 1 ? Math.round(shapeAlpha * 100) + '% (draws through an extra layer)' : '100%'; });
    add('tools              ', function() { return 'tool ' + activeTool + ', paint by ' + paintBy + ', brush ' + (brushRadius > 0 ? brushRadius + ' px' : 'off') + ', block editor ' + (editor && editor.opened ? 'open' : 'closed'); });
    add('debug readout      ', function() { return debugOn ? 'on (adds its own cost)' : 'off'; });
    add('map drawing        ', gpuStatusText);
    return s;
  }
  function startPerfRecording() {
    var probe = perfCanvasProbe();
    perfRec = { t0: performance.now(), wall: new Date(), frames: [], parts: {}, cur: {}, gaps: [], lastRaf: 0, rafT: [], rafAct: [], acts: {}, secs: [],
                heap: [], gcDrops: 0, gcFreed: 0, longTasks: [], realDraw: [], lods: {}, lean: 0, panFast: 0, ops: {}, opLog: [], worstGaps: [],
                events: {}, worstEvents: [], loaf: { n: 0, ms: 0, blocking: 0, script: 0, forced: 0, style: 0 }, loafScripts: {}, worstLoaf: [],
                unsupported: [], border: { same: [], scaled: [], computed: [], pending: [], background: [], empty: [], failed: [] }, errors: [], bench: null,
                probe: probe, gpu: perfGpuInfo(), settings: perfSettings(), startShapes: shapes.length };
    perfStack = [];
    perfHeapSample();
    perfTimer = setInterval(perfHeapSample, 500);
    perfRafId = requestAnimationFrame(perfRafLoop);
    perfObserve('longtask', function(en) {
      var r = perfRec;
      perfPush(r.longTasks, en.duration);
      perfSec(en.startTime).longMs += en.duration;
      perfAct(perfActAt(en.startTime)).longMs += en.duration;
    });
    // Slow responses (16 ms and over) to clicks, key presses and pointer presses, split into waiting, handling and painting.
    // (The browser does not report pointer moves or wheel turns here: those show up as slow page frames instead.)
    perfObserve('event', function(en) {
      var r = perfRec;
      if (en.startTime < r.t0) return;   // started before the recording (the click that started it)
      var e = r.events[en.name];
      if (!e) e = r.events[en.name] = { dur: [], delay: [], proc: [], present: [] };
      perfPush(e.dur, en.duration);
      perfPush(e.delay, Math.max(0, en.processingStart - en.startTime));
      perfPush(e.proc, Math.max(0, en.processingEnd - en.processingStart));
      perfPush(e.present, Math.max(0, en.startTime + en.duration - en.processingEnd));
      perfKeepWorst(r.worstEvents, { t: en.startTime - r.t0, ms: en.duration, name: en.name, act: perfActAt(en.startTime) }, 10);
    }, { durationThreshold: 16 });
    // Long browser frames (over 50 ms) with the scripts that ran in them, how much page layout they forced, and the
    // browser's own style / layout / paint work afterwards.
    perfObserve('long-animation-frame', function(en) {
      var r = perfRec, end = en.startTime + en.duration, scriptMs = 0, forced = 0, top = [];
      var style = en.styleAndLayoutStart ? Math.max(0, end - en.styleAndLayoutStart) : 0;
      (en.scripts || []).forEach(function(sc) {
        var f = sc.forcedStyleAndLayoutDuration || 0;
        scriptMs += sc.duration; forced += f;
        var key = (sc.sourceFunctionName || '(anonymous)') + '  <' + (sc.invokerType || '?') + ': ' + String(sc.invoker || '').slice(0, 60) + '>';
        var o = r.loafScripts[key] || (r.loafScripts[key] = { n: 0, ms: 0, forced: 0, max: 0 });
        o.n++; o.ms += sc.duration; o.forced += f; if (sc.duration > o.max) o.max = sc.duration;
        top.push({ key: key, ms: sc.duration });
      });
      var L2 = r.loaf;
      L2.n++; L2.ms += en.duration; L2.blocking += en.blockingDuration || 0; L2.script += scriptMs; L2.forced += forced; L2.style += style;
      top.sort(function(a, b) { return b.ms - a.ms; });
      perfKeepWorst(r.worstLoaf, { t: en.startTime - r.t0, ms: en.duration, act: perfActAt(en.startTime), script: scriptMs, forced: forced, style: style, top: top.slice(0, 3) }, 10);
    });
    borderError = '';
  }
  // Where the time goes, grouped the way a fix would be: [area, its timed functions, what usually helps].
  var PERF_AREAS = [
    ['Map redraw (filling and outlining the shapes)', ['map redraw', 'gpu shape drawing'],
      'Fewer shapes or draw calls per redraw: see "shapes on screen" in the worst moments; idea: draw all shapes of one colour in one call.'],
    ['Sliding the last picture while panning / zooming', ['slide last frame (pan/zoom)'],
      'Copying the canvas should be nearly free; if this is high the canvas is very large (pixel ratio) or the graphics card is slow.'],
    ['Background street map', ['background map', 'background map labels'],
      'Turn the background map off to confirm; then draw fewer road types or labels while moving, or keep drawn tiles as pictures.'],
    ['Background map tile decoding', ['background tile decode'],
      'Decode the tiles in a Web Worker so they stop blocking the page.'],
    ['District border tracing', ['district border tracing'],
      'Lower BORDER_SUPERSAMPLE / BORDER_PIXEL_BUDGET, or move the tracing to a Web Worker.'],
    ['Hovering (finding the shape, info panel, outline)', ['find shape under pointer', 'info panel update', 'hover outline'],
      'See which of the three is largest under TIMED FUNCTIONS; info panel time is usually page layout.'],
    ['Painting (brush and stroke work)', ['find shapes under brush', 'paint stroke step', 'finish stroke'],
      'Paint frames redraw the whole map: drawing only the newly painted shapes during a stroke is the fix.'],
    ['Recalculating districts after an edit', ['recomputeDistricts', 'district outlines rebuild', 'district list panel', 'district info panel', 'county/city recolor', 'layer controls update'],
      'Recalculate only the districts that changed, recolour only the changed shapes, rebuild the district list less often.'],
    ['Autosaving the draft', ['autosave draft'],
      'The draft is large: save it less often, in idle time, or only what changed.'],
    ['Stats pages', ['renderPrecinctStats', 'pstatsAggregate', 'renderPstatsChart', 'drawPstatsScatter', 'openStats', 'renderDistrictLean', 'renderStatsExtras'],
      'Only while a stats page is open; keep its totals between openings.'],
    ['Canvas resizing', ['canvas resize'], 'Happens when the window or a panel changes size.'],
    ['GPU preparation (pieces and triangles arriving)', ['gpu pieces rebuild', 'gpu triangles received'],
      'Mostly once after a map opens; repeated in the block editor as its shapes change.']
  ];
  function buildPerfReport() {
    var r = perfRec, secs = Math.max(0.001, (performance.now() - r.t0) / 1000), recMs = secs * 1000, L = [], i;
    function f1(v) { return (v || 0).toFixed(1); }
    function f0(v) { return String(Math.round(v || 0)); }
    function col(s, n) { s = String(s); return s.length >= n ? s.slice(0, n - 1) + ' ' : s + ' '.repeat(n - s.length); }
    function num(s, n) { s = String(s); return s.length >= n ? ' ' + s : ' '.repeat(n - s.length) + s; }
    function at(t) { return num((t / 1000).toFixed(1) + ' s', 8); }
    function head(t) { L.push(''); L.push('== ' + t + ' =='); }
    function fps(st) { return st.avg ? 1000 / st.avg : 0; }
    function over(list, ms) { var n = 0; for (var k = 0; k < list.length; k++) if (list[k] > ms) n++; return n; }

    var actNames = Object.keys(r.acts).sort(function(a, b) { return r.acts[b].ms - r.acts[a].ms; });
    var activeGaps = [], activeMs = 0, activeBusy = 0;
    actNames.forEach(function(a) {
      if (a === 'idle') return;
      activeGaps = activeGaps.concat(r.acts[a].gaps); activeMs += r.acts[a].ms; activeBusy += r.acts[a].busy;
    });
    var ag = perfStats(activeGaps), lt = perfStats(r.longTasks);
    var fr = perfStats(r.frames.map(function(f) { return f.ms; }));
    var soft = /swiftshader|llvmpipe|software|basic render|unavailable/i.test(r.gpu);

    L.push('CIVITAS PERFORMANCE REPORT' + (r.bench ? '  (automatic test)' : ''));
    L.push('Recorded ' + r.wall.toString() + ' for ' + secs.toFixed(1) + ' s, ' + (activeMs / 1000).toFixed(1) + ' s of it using the map (the rest idle).');
    L.push('Times are in milliseconds (ms). A smooth page shows a new frame every 16.7 ms (60 fps); over 33 ms (under 30 fps)');
    L.push('feels laggy; over 100 ms is a visible freeze.');

    head('SUMMARY');
    if (!ag.n) L.push('No activity was recorded: start the recording, use the map (pan, zoom, hover, paint), then stop it.');
    else {
      var afps = fps(ag), slow = over(activeGaps, 34), frozen = over(activeGaps, 100);
      L.push('Smoothness while in use  ' + f0(afps) + ' fps on average (' + (afps >= 50 ? 'smooth' : afps >= 30 ? 'usable but not smooth' : 'laggy') + ')');
      L.push('Slow frames              ' + slow + ' of ' + ag.n + ' (' + f0(100 * slow / ag.n) + '%) took over 33 ms; ' + frozen + ' froze the page for over 100 ms; worst ' + f0(ag.max) + ' ms');
      L.push('Page code busy           ' + f0(100 * activeBusy / Math.max(1, activeMs)) + '% of the active time was spent in the page\'s own timed code');
    }

    // Main-thread time per area (self time, so a function called inside another is not counted twice).
    var areas = [], usedOps = {};
    PERF_AREAS.forEach(function(ar) {
      var tot = 0, worst = 0, calls = 0;
      ar[1].forEach(function(nm) {
        usedOps[nm] = true;
        var o = r.ops[nm];
        if (!o) return;
        tot += o.self; calls += o.n; if (o.max > worst) worst = o.max;
      });
      if (calls) areas.push({ name: ar[0], ms: tot, worst: worst, calls: calls, tip: ar[2] });
    });
    Object.keys(r.ops).forEach(function(nm) {
      if (!usedOps[nm]) areas.push({ name: nm, ms: r.ops[nm].self, worst: r.ops[nm].max, calls: r.ops[nm].n, tip: '' });
    });
    if (r.loaf.forced > 0) areas.push({ name: 'Page layout forced by the page\'s code', ms: r.loaf.forced, worst: 0, calls: 0,
      tip: 'Code read a size or position right after changing the page; LONG BROWSER FRAMES names the code. Make the changes first, then read once.' });
    if (r.loaf.style > 0) areas.push({ name: 'Browser style / layout / paint (in long frames)', ms: r.loaf.style, worst: 0, calls: 0,
      tip: 'Usually panels with many elements changing, or a very large canvas.' });
    areas.sort(function(a, b) { return b.ms - a.ms; });

    head('LIKELY CAUSES AND WHAT TO TRY');
    var notes = [];
    if (soft) notes.push('The page is drawn WITHOUT a graphics card (' + r.gpu + '). Everything is slow this way: turn hardware acceleration on / update the graphics driver first.');
    if (ag.n && fps(ag) < 45 && activeBusy < 0.4 * activeMs) {
      notes.push('Frames are slow but the page\'s own code was busy only ' + f0(100 * activeBusy / Math.max(1, activeMs)) + '% of the time, so the time goes to the browser putting the canvas on screen: '
        + 'the graphics card / driver, or a large canvas (' + (canvas.width * canvas.height / 1e6).toFixed(1) + ' MP at pixel ratio ' + dpr + ').');
    }
    areas.slice(0, 3).forEach(function(a, k) {
      if (a.ms < 0.02 * recMs && a.worst < 100) return;   // under 2% of the time and never a freeze: not a cause
      notes.push('#' + (k + 1) + ' ' + a.name + ': ' + f0(a.ms) + ' ms in total (' + f1(100 * a.ms / recMs) + '% of the recording)' +
        (a.worst ? ', worst single run ' + f0(a.worst) + ' ms' : '') + '.' + (a.tip ? ' ' + a.tip : ''));
    });
    if (fr.n && fr.p95 > 33) notes.push('Full map redraws are slow: 1 in 20 took ' + f0(fr.p95) + ' ms or more (33 ms is the limit for 30 fps).');
    var bc = perfStats(r.border.computed);
    if (bc.n && bc.avg > 150) notes.push('District border tracing takes ' + f0(bc.avg) + ' ms each time (worst ' + f0(bc.max) + ' ms); it runs whenever a move stops.');
    if (r.border.failed.length) notes.push('District borders failed ' + r.border.failed.length + ' time(s) (see ERRORS).');
    if (r.heap.length > 3 && r.heap[r.heap.length - 1] - r.heap[0] > 100) notes.push('Memory grew by ' + f0(r.heap[r.heap.length - 1] - r.heap[0]) + ' MB during the recording: possibly a leak.');
    if (r.gcDrops > 5 && r.gcFreed / secs > 20) notes.push('A lot of garbage: ' + f0(r.gcFreed) + ' MB freed in ' + r.gcDrops + ' collections. Collections pause the page; fewer temporary objects per frame helps.');
    if (lt.n > 5) notes.push(lt.n + ' long tasks froze the page for ' + f0(lt.sum) + ' ms in total.');
    if (debugOn) notes.push('The debug readout was on while recording; it adds its own cost.');
    if (!notes.length) notes.push('Nothing stands out. If it still feels laggy, record again while doing exactly the thing that lags.');
    notes.forEach(function(nt) { L.push('- ' + nt); });

    if (r.bench) {
      head('AUTOMATIC TEST RESULTS (compare these between computers)');
      L.push(col('measurement', 52) + num('n', 5) + num('avg', 8) + num('p95', 8) + num('worst', 8) + '  note');
      r.bench.forEach(function(b) {
        L.push(col(b.name, 52) + num(b.n, 5) + num(b.n ? f1(b.avg) : '-', 8) + num(b.n ? f1(b.p95) : '-', 8) + num(b.n ? f1(b.max) : '-', 8) + (b.note ? '  ' + b.note : ''));
      });
      ['test: panning', 'test: zooming', 'test: settling after moving'].forEach(function(a) {
        var x = r.acts[a];
        if (!x) return;
        var st = perfStats(x.gaps);
        L.push(col(a.replace('test: ', '') + ' (frames on screen)', 52) + ' ' + f0(fps(st)) + ' fps, 1 in 20 frames over ' + f0(st.p95) + ' ms, worst ' + f0(st.max) + ' ms');
      });
    }

    head('WHAT TOOK THE TIME (biggest first)');
    L.push('Main-thread time per area over the whole recording. While the page is busy here it cannot show a new frame.');
    L.push(col('area', 56) + num('total ms', 10) + num('% of rec', 10) + num('worst 1', 9) + num('calls', 8));
    areas.forEach(function(a) {
      L.push(col(a.name, 56) + num(f0(a.ms), 10) + num(f1(100 * a.ms / recMs) + '%', 10) + num(a.worst ? f0(a.worst) : '-', 9) + num(a.calls || '-', 8));
    });
    if (!areas.length) L.push('Nothing was timed.');

    head('BY ACTIVITY');
    L.push(col('activity', 32) + num('secs', 7) + num('fps', 6) + num('p95 gap', 9) + num('>33ms', 7) + num('>100ms', 8) + num('redraws', 9) + num('avg redraw', 12) + num('code busy', 11));
    actNames.forEach(function(a) {
      var x = r.acts[a], st = perfStats(x.gaps);
      L.push(col(a, 32) + num(f1(x.ms / 1000), 7) + num(f0(fps(st)), 6) + num(f0(st.p95), 9) + num(over(x.gaps, 34), 7) + num(over(x.gaps, 100), 8) +
        num(x.redraws, 9) + num(x.redraws ? f1(x.redrawMs / x.redraws) : '-', 12) + num(x.ms >= 500 ? f0(Math.min(100, 100 * x.busy / x.ms)) + '%' : '-', 11));
    });
    L.push('fps = frames shown per second while doing it; p95 gap = 1 in 20 frames took this long or longer;');
    L.push('code busy = share of that time spent in the page\'s own timed code (low code busy + low fps = the browser / graphics card).');
    L.push('Biggest costs per activity (self time, ms):');
    actNames.forEach(function(a) {
      if (a === 'idle') return;
      var list = Object.keys(r.ops).map(function(nm) { return { nm: nm, ms: r.ops[nm].byAct[a] || 0 }; })
        .filter(function(x) { return x.ms >= 1; }).sort(function(x, y) { return y.ms - x.ms; }).slice(0, 4);
      if (list.length) L.push('  ' + col(a, 30) + list.map(function(x) { return x.nm + ' ' + f0(x.ms); }).join(', '));
    });

    head('WORST MOMENTS (frames over 50 ms, with what ran during them)');
    if (!r.worstGaps.length) L.push('None: no frame took over 50 ms.');
    r.worstGaps.forEach(function(g) {
      var t0 = g.t, t1 = g.t + g.ms, ran = [], seen = {}, parts = [], rd = null;
      r.opLog.forEach(function(o) { if (o.t < t1 && o.t + o.ms > t0) ran.push(o); });
      ran.sort(function(a, b) { return b.ms - a.ms; });
      ran.forEach(function(o) { if (seen[o.name] || parts.length >= 4) return; seen[o.name] = true; parts.push(o.name + ' ' + f0(o.ms)); });
      r.frames.forEach(function(f) { if (f.t < t1 && f.t + f.ms > t0 && (!rd || f.ms > rd.ms)) rd = f; });
      L.push(at(g.t) + num(f0(g.ms) + ' ms', 9) + '  ' + col(g.act, 26) + (parts.length ? parts.join(', ') : 'no timed page code ran: browser drawing, garbage collection or untimed code'));
      if (rd) {
        var steps = Object.keys(rd.parts).map(function(k) { return [k.trim(), rd.parts[k]]; }).sort(function(a, b) { return b[1] - a[1]; }).slice(0, 4);
        L.push(' '.repeat(19) + 'redraw ' + f0(rd.ms) + ' ms, ' + rd.vis.toLocaleString() + ' shapes on screen, detail level ' + rd.lod + (rd.lean ? ' (lean)' : '') +
          (steps.length ? ': ' + steps.map(function(s) { return s[0] + ' ' + f0(s[1]); }).join(', ') : ''));
      }
    });

    head('INSIDE A FULL MAP REDRAW (ms per step)');
    L.push('Full redraws ' + fr.n + ' (' + f1(fr.n / secs) + ' per second), pictures slid instead of redrawn ' + r.panFast + ', lean redraws ' + r.lean);
    L.push('Redraw time: average ' + f1(fr.avg) + ', median ' + f1(fr.p50) + ', 1 in 20 over ' + f1(fr.p95) + ', worst ' + f1(fr.max));
    var rdr = perfStats(r.realDraw);
    if (rdr.n) L.push('Real redraw time (until the next frame, so including the browser putting it on screen): average ' + f1(rdr.avg) + ', median ' + f1(rdr.p50) +
      ', 1 in 20 over ' + f1(rdr.p95) + ', worst ' + f1(rdr.max));
    L.push('Detail levels used: ' + (Object.keys(r.lods).map(function(l) { return 'level ' + l + ' x' + r.lods[l]; }).join(', ') || 'none'));
    L.push(col('step', 32) + num('n', 7) + num('avg', 9) + num('p95', 9) + num('max', 9) + num('share', 9));
    var names = Object.keys(r.parts), total = 0, ps = {};
    names.forEach(function(nm) { ps[nm] = perfStats(r.parts[nm]); total += ps[nm].sum; });
    names.sort(function(a, b) { return ps[b].sum - ps[a].sum; }).forEach(function(nm) {
      var st = ps[nm];
      L.push(col(nm, 32) + num(st.n, 7) + num(f1(st.avg), 9) + num(f1(st.p95), 9) + num(f1(st.max), 9) + num(f1(100 * st.sum / (total || 1)) + '%', 9));
    });
    if (names.length) L.push('(Steps starting with "b:" are parts of the district border tracing.)');

    head('TIMED FUNCTIONS');
    L.push(col('function', 34) + num('calls', 7) + num('total', 9) + num('self', 9) + num('avg', 8) + num('p95', 8) + num('worst', 8));
    Object.keys(r.ops).sort(function(a, b) { return r.ops[b].self - r.ops[a].self; }).forEach(function(nm) {
      var o = r.ops[nm], st = perfStats(o.list);
      L.push(col(nm, 34) + num(o.n, 7) + num(f0(o.sum), 9) + num(f0(o.self), 9) + num(f1(o.sum / o.n), 8) + num(f1(st.p95), 8) + num(f1(o.max), 8));
    });
    L.push('("self" leaves out time spent in other timed functions it called, e.g. the map redraw without its border tracing.)');

    head('SLOW RESPONSES TO CLICKS AND KEYS (16 ms and over)');
    var evNames = Object.keys(r.events);
    if (r.unsupported.indexOf('event') >= 0) L.push('Not reported by this browser.');
    else if (!evNames.length) L.push('None.');
    else {
      L.push(col('event', 18) + num('count', 7) + num('avg', 8) + num('worst', 8) + num('waiting', 9) + num('handler', 9) + num('painting', 10));
      evNames.sort(function(a, b) { return r.events[b].dur.length - r.events[a].dur.length; }).forEach(function(nm) {
        var e = r.events[nm], d = perfStats(e.dur);
        L.push(col(nm, 18) + num(d.n, 7) + num(f0(d.avg), 8) + num(f0(d.max), 8) + num(f0(perfStats(e.delay).avg), 9) + num(f0(perfStats(e.proc).avg), 9) + num(f0(perfStats(e.present).avg), 10));
      });
      L.push('waiting = the page was busy with something else first; handler = the page\'s code for it; painting = until the result was on screen.');
      r.worstEvents.forEach(function(w) { L.push(at(w.t) + num(f0(w.ms) + ' ms', 9) + '  ' + col(w.name, 14) + 'while ' + w.act); });
    }

    head('LONG BROWSER FRAMES (over 50 ms, the browser\'s own breakdown)');
    if (r.unsupported.indexOf('long-animation-frame') >= 0) L.push('Not reported by this browser (needs Chromium 123 or newer).');
    else if (!r.loaf.n) L.push('None.');
    else {
      L.push(r.loaf.n + ' long frames, ' + f0(r.loaf.ms) + ' ms in total: scripts ' + f0(r.loaf.script) + ', layout forced by scripts ' + f0(r.loaf.forced) +
        ', style/layout/paint ' + f0(r.loaf.style) + ' (blocking input for ' + f0(r.loaf.blocking) + ')');
      var keys = Object.keys(r.loafScripts).sort(function(a, b) { return r.loafScripts[b].ms - r.loafScripts[a].ms; }).slice(0, 15);
      if (keys.length) {
        L.push(col('script: function <how it was started>', 72) + num('count', 7) + num('total', 9) + num('worst', 8) + num('forced layout', 15));
        keys.forEach(function(k) { var o = r.loafScripts[k]; L.push(col(k, 72) + num(o.n, 7) + num(f0(o.ms), 9) + num(f0(o.max), 8) + num(f0(o.forced), 15)); });
      }
      L.push('Longest frames:');
      r.worstLoaf.forEach(function(w) {
        L.push(at(w.t) + num(f0(w.ms) + ' ms', 9) + '  ' + col(w.act, 26) + 'scripts ' + f0(w.script) + ', forced layout ' + f0(w.forced) + ', style/layout/paint ' + f0(w.style) +
          (w.top.length ? '  | ' + w.top.map(function(s) { return s.key + ' ' + f0(s.ms); }).join('; ') : ''));
      });
    }

    head('DISTRICT BORDERS');
    var borderLabels = { computed: 'traced on the page', pending: 'GPU trace started / waiting', background: 'GPU + worker trace, start to lines',
                         same: 'reused (same view)', scaled: 'reused, scaled while moving', empty: 'nothing to draw', failed: 'failed, fell back to outlines' };
    ['computed', 'pending', 'background', 'same', 'scaled', 'empty', 'failed'].forEach(function(kind) {
      var st = perfStats(r.border[kind] || []);
      L.push(col(borderLabels[kind], 36) + num(st.n, 5) + ' times' + (st.n && kind !== 'empty' ? ', avg ' + f1(st.avg) + ' ms, worst ' + f1(st.max) + ' ms' : '') +
        (kind === 'background' && st.n ? ' (not page time: the borders appear this long after the map stops)' : ''));
    });

    head('MEMORY');
    var mem = performance.memory, heapMax = 0;
    for (i = 0; i < r.heap.length; i++) if (r.heap[i] > heapMax) heapMax = r.heap[i];
    if (mem && r.heap.length) {
      var h0 = r.heap[0], h1 = r.heap[r.heap.length - 1];
      L.push('JS heap            start ' + f0(h0) + ' MB, end ' + f0(h1) + ' MB (' + (h1 - h0 >= 0 ? '+' : '') + f0(h1 - h0) + '), peak ' + f0(heapMax) + ' MB, limit ' + f0(mem.jsHeapSizeLimit / 1048576) + ' MB');
      L.push('Garbage collection ' + r.gcDrops + ' big clean-ups seen, ' + f0(r.gcFreed) + ' MB freed (' + f1(r.gcFreed / secs) + ' MB per second)');
    } else L.push('Not reported by this browser (Chrome, Edge and the desktop app do).');
    var bufMB = ((borderIds ? borderIds.length * 4 : 0) + (borderField ? borderField.length * 4 : 0)) / 1048576;
    L.push('Border work buffers ~' + bufMB.toFixed(0) + ' MB (picture ' + (borderIdCanvas ? borderIdCanvas.width + 'x' + borderIdCanvas.height : 'none') + ')');

    head('COMPUTER AND MAP');
    var nav = navigator, ua = nav.userAgent, el = /Electron\/([\d.]+)/.exec(ua), chv = /Chrome\/([\d.]+)/.exec(ua);
    L.push('App                ' + (el ? 'desktop app (Electron ' + el[1] + ')' : 'web browser') + (chv ? ', Chromium ' + chv[1] : ''));
    L.push('Browser            ' + ua);
    L.push('Graphics           ' + r.gpu + (soft ? '   <-- NO GRAPHICS CARD IN USE' : ''));
    L.push('CPU threads        ' + (nav.hardwareConcurrency || 'unknown') + (nav.deviceMemory ? ', device memory ~' + nav.deviceMemory + ' GB' : ''));
    L.push('Screen             ' + screen.width + 'x' + screen.height + ', pixel ratio ' + dpr + ', map canvas ' + canvas.width + 'x' + canvas.height + ' px (' + (canvas.width * canvas.height / 1e6).toFixed(1) + ' MP)');
    L.push('Canvas speed probe ' + (r.probe >= 0 ? f1(r.probe) + ' ms for a fixed drawing job on a canvas this size (lower is faster; compare between computers)' : 'failed'));
    var nDist = 0, k;
    for (k in districtFillLod[0] || {}) nDist++;
    L.push('Map                ' + shapes.length.toLocaleString() + ' shapes (' + r.startShapes.toLocaleString() + ' at the start), ' + nDist + ' district outlines, zoom x' + (base.w / view.w).toFixed(2) + ', detail level ' + lodForScale(baseScale * (base.w / view.w)));
    L.push('Border settings    district ' + districtBorderBase + ' px, units ' + borderBase + ' px, picture scale cap ' + BORDER_SUPERSAMPLE + 'x, budget ' + (BORDER_PIXEL_BUDGET / 1e6) + ' MP' + (borderSafeMode ? ', SAFE MODE' : ''));
    L.push('Settings at the start of the recording:');
    r.settings.forEach(function(s) { L.push('  ' + s); });
    if (r.unsupported.length) L.push('Not available in this browser: ' + r.unsupported.join(', '));

    head('TIMELINE (one line per second)');
    L.push(col('second', 8) + col('mostly', 28) + num('fps', 5) + num('worst', 7) + num('>50ms', 7) + num('redraws', 9) + num('redraw ms', 11) + num('long tasks', 12));
    for (i = 0; i < r.secs.length && i <= 900; i++) {
      var sx = r.secs[i];
      if (!sx) continue;
      var mostly = Object.keys(sx.acts).sort(function(a, b) { return sx.acts[b] - sx.acts[a]; })[0] || '-';
      L.push(col(i + ' s', 8) + col(mostly, 28) + num(sx.frames, 5) + num(f0(sx.worstGap), 7) + num(sx.slow, 7) + num(sx.redraws, 9) + num(f0(sx.redrawMs), 11) + num(f0(sx.longMs), 12));
    }

    if (r.errors.length) { head('ERRORS'); r.errors.forEach(function(e) { L.push('- ' + e); }); }
    return L.join('\n') + '\n';
  }
  function stopPerfRecording(name) {
    var text = '';
    try { text = buildPerfReport(); } catch (err) { text = 'Report failed: ' + err + '\n' + (err && err.stack || '') + '\n'; }
    clearInterval(perfTimer); cancelAnimationFrame(perfRafId);
    perfObservers.forEach(function(ob) { try { ob.disconnect(); } catch (err) {} });
    perfObservers = [];
    perfRec = null; perfStack = []; perfBench = '';
    var a = document.createElement('a'), url = URL.createObjectURL(new Blob([text], { type: 'text/plain' })), d = new Date();
    a.href = url;
    a.download = 'civitas-' + (name || 'performance') + '-' + d.getFullYear() + String(d.getMonth() + 1).padStart(2, '0') + String(d.getDate()).padStart(2, '0') + '-' +
      String(d.getHours()).padStart(2, '0') + String(d.getMinutes()).padStart(2, '0') + '.txt';
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    setTimeout(function() { URL.revokeObjectURL(url); }, 2000);
  }

  // The automatic test: the same moves on every computer (still redraws at three zoom levels, a pan, a zoom in and out,
  // hovering, a brush and a district recalculation), recorded like a normal session. The view is put back afterwards.
  function perfNextFrame() { return new Promise(function(res) { requestAnimationFrame(res); }); }
  function perfWait(ms) { return new Promise(function(res) { setTimeout(res, ms); }); }
  async function perfRunBenchmark(say) {
    var r = perfRec, saved = { x: view.x, y: view.y, w: view.w, h: view.h }, aspect = view.h / view.w;
    var savedDetail = detailShape, savedHoverWorld = hoverWorld, savedBrush = brushRadius, savedTool = activeTool;
    var cx = base.x + base.w / 2, cy = base.y + base.h / 2, rows = [];
    r.bench = rows;
    function stage(name) { perfBench = name; say('Automatic test: ' + name + '...'); }
    function zoomTo(z) {
      var w = base.w / z, h = w * aspect;
      view = { x: cx - w / 2, y: cy - h / 2, w: w, h: h };
      clampView();
    }
    function settle() { motionUntil = 0; borderHoldUntil = 0; borderFineAfter = 0; }
    function addRow(name, list, note) { var st = perfStats(list); rows.push({ name: name, n: st.n, avg: st.avg, p95: st.p95, max: st.max, note: note || '' }); }
    try {
      var rect = canvasRect(), i, t0;
      for (var zi = 0; zi < 3; zi++) {
        var z = [1, 4, 16][zi];
        stage('still map at zoom x' + z);
        zoomTo(z); settle(); borderCache = null;
        await perfNextFrame();
        t0 = performance.now(); draw(); var first = performance.now() - t0;
        var again = [];
        for (i = 0; i < 6; i++) { await perfNextFrame(); settle(); t0 = performance.now(); draw(); again.push(performance.now() - t0); }
        addRow('full redraw, zoom x' + z + ', first (traces borders)', [first]);
        addRow('full redraw, zoom x' + z + ', repeated', again, perfLastVis.toLocaleString() + ' shapes on screen');
      }
      stage('panning');
      zoomTo(4); settle(); draw();
      var panMs = [];
      for (i = 0; i < 90; i++) {
        await perfNextFrame();
        panDX += (Math.floor(i / 30) % 2 ? -14 : 14); panPending = true;
        markBasemapBusy(); noteMotion();
        t0 = performance.now(); flushFrame(); panMs.push(performance.now() - t0);
      }
      addRow('pan step (page code per frame)', panMs);
      await perfWait(250);
      stage('zooming');
      var zoomMs = [];
      for (i = 0; i < 60; i++) {
        await perfNextFrame();
        wheelFactor = i < 30 ? 1.05 : 1 / 1.05; wheelX = rect.left + rect.width / 2; wheelY = rect.top + rect.height / 2; wheelPending = true;
        perfLastWheel = performance.now(); markBasemapBusy(); noteMotion();
        t0 = performance.now(); flushFrame(); zoomMs.push(performance.now() - t0);
      }
      addRow('zoom step (page code per frame)', zoomMs);
      await perfWait(250);
      stage('settling after moving');
      await perfWait(1500);   // the sharp redraw and border tracing that follow a move (timers in noteMotion)
      stage('hovering');
      zoomTo(4); settle(); draw();
      activeTool = savedTool === 'cursor' ? 'paint' : savedTool;   // the outline is only drawn for the paint tools
      brushRadius = 0;                                              // a single-shape outline, not the brush's
      var pickMs = [], detailMs = [], outlineMs = [];
      for (i = 0; i < 160; i++) {
        if (i % 20 === 0) await perfNextFrame();
        var px = rect.left + rect.width * (0.1 + 0.8 * ((i * 37) % 160) / 160), py = rect.top + rect.height * (0.1 + 0.8 * ((i * 61) % 160) / 160);
        t0 = performance.now(); var s = pickAt(px, py, true); pickMs.push(performance.now() - t0);
        if (!s) continue;
        hoverWorld = screenToWorld(px, py);
        t0 = performance.now(); showDetail(s); detailMs.push(performance.now() - t0);
        t0 = performance.now(); setHoverShape(s); outlineMs.push(performance.now() - t0);
      }
      addRow('find shape under pointer', pickMs);
      addRow('info panel update', detailMs);
      addRow('hover outline', outlineMs);
      setHoverShape(null);
      activeTool = savedTool;
      stage('brush');
      brushRadius = 30;
      var brushMs = [];
      for (i = 0; i < 100; i++) {
        var bx = rect.left + rect.width * (0.1 + 0.8 * ((i * 53) % 100) / 100), by = rect.top + rect.height * (0.1 + 0.8 * ((i * 29) % 100) / 100);
        t0 = performance.now(); shapesUnderBrush(bx, by); brushMs.push(performance.now() - t0);
      }
      brushRadius = savedBrush;
      addRow('shapes under a 30 px brush', brushMs);
      stage('district recalculation');
      var anyDistrict = false;
      for (i = 0; i < shapes.length; i++) if (shapes[i].districtId !== null) { anyDistrict = true; break; }
      if (anyDistrict) {
        t0 = performance.now(); recomputeDistricts(); addRow('district recalculation (after each stroke)', [performance.now() - t0]);
      } else rows.push({ name: 'district recalculation', n: 0, note: 'skipped: no districts painted on this map' });
    } catch (err) {
      if (r.errors.length < 5) r.errors.push('automatic test: ' + (err && err.message || err));
    } finally {
      brushRadius = savedBrush; activeTool = savedTool;
      hoverWorld = savedHoverWorld;
      if (savedDetail) showDetail(savedDetail);
      else { detailShape = null; placeholder.hidden = false; detail.hidden = true; }
      perfBench = '';
      view = saved;
      settle();
      draw();
    }
  }

  function gpuStatusText() {
    if (!gpuWanted) return 'canvas 2D (GPU drawing turned off in Settings)';
    if (!glr) return 'GPU (WebGL2), not started yet';
    if (!glr.ok) return 'canvas 2D (GPU drawing unavailable: ' + (glFailReason || 'unknown reason') + ')';
    return 'GPU (WebGL2)' + (glr.lastGL ? '' : ', last frame on the 2D canvas (shapes still being prepared)') +
      ', ' + glr.workers.length + ' triangle worker' + (glr.workers.length === 1 ? '' : 's') + (glr.bad && glr.bad.length ? ', ' + glr.bad.length + ' outline(s) drawn by the stencil method' : '');
  }
  var gpuToggle = document.getElementById('gpu-render-toggle'), gpuStatusEl = document.getElementById('gpu-render-status');
  function showGpuStatus() { if (gpuStatusEl) gpuStatusEl.textContent = 'Now: ' + gpuStatusText(); }
  if (gpuToggle) {
    gpuToggle.checked = gpuWanted;
    gpuToggle.addEventListener('change', function() {
      gpuWanted = this.checked;
      try { CivStore.setItem(GPU_STORE_KEY, gpuWanted ? 'on' : 'off'); } catch (err) {}
      if (!gpuWanted) glShow(false);
      else if (glr && !glr.ok) glTeardown();   // try setting it up again
      draw();
      showGpuStatus();
    });
    setInterval(function() { if (gpuStatusEl && gpuStatusEl.offsetParent) showGpuStatus(); }, 1000);
  }

  var perfBtn = document.getElementById('perf-rec-btn'), perfStatus = document.getElementById('perf-rec-status'), perfStatusTimer = null;
  var perfTestBtn = document.getElementById('perf-test-btn');
  if (perfBtn) perfBtn.addEventListener('click', function() {
    if (!perfRec) {
      startPerfRecording();
      perfBtn.textContent = 'Stop and save report (.txt)';
      if (perfTestBtn) perfTestBtn.disabled = true;
      perfStatusTimer = setInterval(function() {
        if (perfRec) perfStatus.textContent = 'Recording ' + ((performance.now() - perfRec.t0) / 1000).toFixed(0) + ' s, ' + perfRec.frames.length + ' redraws, now: ' + perfActivity();
      }, 500);
      perfStatus.textContent = 'Recording... use the map the way that feels laggy (pan, zoom, hover, paint, open panels), then stop.';
    } else {
      clearInterval(perfStatusTimer);
      stopPerfRecording();
      perfBtn.textContent = 'Start recording';
      if (perfTestBtn) perfTestBtn.disabled = false;
      perfStatus.textContent = 'Report saved to your downloads.';
    }
  });
  if (perfTestBtn) perfTestBtn.addEventListener('click', function() {
    if (perfRec || !shapes.length || shotBusy) {
      perfStatus.textContent = !shapes.length ? 'Open a map first.' : 'Stop the recording first.';
      return;
    }
    perfTestBtn.disabled = true; perfBtn.disabled = true;
    startPerfRecording();
    perfRunBenchmark(function(t) { perfStatus.textContent = t + ' (please don\'t touch the map)'; }).then(function() {
      stopPerfRecording('performance-test');
      perfStatus.textContent = 'Automatic test done: report saved to your downloads.';
    }, function(err) {
      stopPerfRecording('performance-test');
      perfStatus.textContent = 'Automatic test stopped early (' + (err && err.message || err) + '); report saved.';
    }).then(function() { perfTestBtn.disabled = false; perfBtn.disabled = false; });
  });
  function debugRafLoop() { debugRaf++; placeDebugHud(); debugRafId = requestAnimationFrame(debugRafLoop); }
  function debugTick() {
    var now = performance.now(), secs = (now - debugSince) / 1000 || 1;
    var text = 'Map frames/s  ' + (debugFrames / secs).toFixed(1) +
      '\nAvg frame ms  ' + (debugFrames ? (debugDrawMs / debugFrames).toFixed(1) : '-') +
      '\nLast frame ms ' + debugLastMs.toFixed(1) +
      '\nPage FPS      ' + (debugRaf / secs).toFixed(0);
    var mem = performance.memory;
    text += mem ? '\nJS heap       ' + (mem.usedJSHeapSize / 1048576).toFixed(0) + ' MB of ' + (mem.jsHeapSizeLimit / 1048576).toFixed(0) + ' MB'
                : '\nJS heap       not available in this browser';
    text += '\nShapes        ' + shapes.length.toLocaleString();
    if (dbgNote) text += '\n' + dbgNote;
    if (dbgBorder) text += '\n' + dbgBorder;
    text += dbgIssueText(secs);
    debugBase = text;
    if (debugFull) {
      text += '\n-- per full redraw (ms) --';
      Object.keys(debugParts).forEach(function(k) { text += '\n' + (k + '                         ').slice(0, 24) + (debugParts[k] / debugFull).toFixed(1); });
    }
    debugParts = {}; debugFull = 0;
    debugFrames = 0; debugDrawMs = 0; debugRaf = 0; debugSince = now;
    debugHud.textContent = text + (dbgProbe ? '\n' + dbgProbe : '');
  }
  function placeDebugHud() {
    var dock = document.getElementById('dock');
    var b = Math.round((dock ? dock.getBoundingClientRect().height : 0) + 8) + 'px';
    if (debugHud.style.bottom !== b) debugHud.style.bottom = b;
  }
  var dbgProbe = '', debugBase = '', probeFrozen = false;
  var probeMarker = document.createElement('div');
  probeMarker.style.cssText = 'position:fixed;width:13px;height:13px;margin:-7px 0 0 -7px;border:2px solid #ffe600;border-radius:50%;' +
    'box-shadow:0 0 0 1px #000;pointer-events:none;z-index:199;display:none';
  document.body.appendChild(probeMarker);
  document.addEventListener('keydown', function(e) {
    if (e.key !== 'F8' || !borderDiag) return;
    probeFrozen = !probeFrozen;
    probeMarker.style.borderColor = probeFrozen ? '#ff3b3b' : '#ffe600';
    e.preventDefault();
  });
  function borderProbe(e) {
    var bc = borderCache;
    if (probeFrozen && borderDiag) return;
    if (!borderDiag || !bc || bc.empty || !bc.cropW) { probeMarker.style.display = 'none'; if (dbgProbe) { dbgProbe = ''; if (debugOn) debugHud.textContent = debugBase; } return; }
    probeMarker.style.display = 'block';
    probeMarker.style.left = e.clientX + 'px';
    probeMarker.style.top = e.clientY + 'px';
    var r = canvas.getBoundingClientRect();
    var ix = Math.floor((e.clientX - r.left) * dpr * bc.sc - bc.cx0), iy = Math.floor((e.clientY - r.top) * dpr * bc.sc - bc.cy0);
    var out;
    if (!borderIds || borderIds.length < bc.cropW * bc.cropH) out = 'PROBE  no picture data yet (move the map once with the diagnostics on)';
    else if (ix < 0 || iy < 0 || ix >= bc.cropW || iy >= bc.cropH) out = 'PROBE  pointer is outside the border picture';
    else {
      var pad = function(v, n) { v = String(v); while (v.length < n) v = ' ' + v; return v; };
      out = 'PROBE' + (probeFrozen ? ' (frozen, F8)' : ' (F8 freezes)') + '  pixel ' + ix + ',' + iy + ' of ' + bc.cropW + 'x' + bc.cropH + '   (district | cover | S)';
      for (var yy = -2; yy <= 2; yy++) {
        var a = '', b2 = '', c2 = '';
        for (var xx = -3; xx <= 3; xx++) {
          var px = ix + xx, py = iy + yy;
          if (px < 0 || py < 0 || px >= bc.cropW || py >= bc.cropH) { a += '  #'; b2 += '  #'; c2 += ' '; continue; }
          var at = py * bc.cropW + px, idv = borderIds[at];
          a += pad(idv > 0 ? idv : idv === 0 ? '.' : '~', 3);
          b2 += pad(borderField[at], 4);
          c2 += borderSkip[at] ? 'S' : '-';
        }
        out += '\n  ' + (yy === 0 ? '>' : ' ') + a + '  |' + b2 + '  | ' + c2;
      }
    }
    dbgProbe = out;
    if (debugOn) debugHud.textContent = debugBase + '\n' + dbgProbe;
  }
  canvas.addEventListener('pointermove', borderProbe);
  function setDebug(on, save) {
    debugOn = !!on;
    document.querySelectorAll('.debug-toggle').forEach(function(box) { box.checked = debugOn; });
    debugHud.hidden = !debugOn;
    clearInterval(debugTimer); cancelAnimationFrame(debugRafId);
    debugTimer = null;
    if (debugOn) {
      debugFrames = 0; debugDrawMs = 0; debugRaf = 0; debugSince = performance.now();
      dbgOps = {};
      if (!dbgLongObs && window.PerformanceObserver) {
        try {
          dbgLongObs = new PerformanceObserver(function(list) {
            if (!debugOn) return;
            list.getEntries().forEach(function(e) { dbgLongN++; if (e.duration > dbgLongMax) dbgLongMax = e.duration; });
          });
          dbgLongObs.observe({ entryTypes: ['longtask'] });
        } catch (err) { dbgLongObs = null; }
      }
      debugRafLoop();
      debugTimer = setInterval(debugTick, 500);
    }
    if (save) { try { CivStore.setItem('civitas-debug', debugOn ? '1' : '0'); } catch (err) {} }
  }
  document.querySelectorAll('.debug-toggle').forEach(function(box) {
    box.addEventListener('change', function() { setDebug(box.checked, true); });
  });
  document.getElementById('home-settings-btn').addEventListener('click', function() {
    var box = document.getElementById('home-settings-box');
    box.hidden = !box.hidden;
  });
  try { if (CivStore.getItem('civitas-debug') === '1') setDebug(true, false); } catch (err) {}
  function setBorderDiag(on) {
    borderDiag = !!on;
    if (!borderDiag) { probeFrozen = false; probeMarker.style.display = 'none'; probeMarker.style.borderColor = '#ffe600'; dbgProbe = ''; }
    document.querySelectorAll('.border-diag-toggle').forEach(function(box) { box.checked = borderDiag; });
    if (borderDiag && !debugOn) setDebug(true, false);
    borderCache = null;
    draw();
  }
  document.querySelectorAll('.border-diag-toggle').forEach(function(box) {
    box.addEventListener('change', function() { setBorderDiag(box.checked); });
  });
  document.querySelectorAll('.border-pic-toggle').forEach(function(box) {
    box.addEventListener('change', function() {
      borderPic = box.checked;
      document.querySelectorAll('.border-pic-toggle').forEach(function(b) { b.checked = borderPic; });
      draw();
    });
  });

  var slider = document.getElementById('border-slider');
  var valueLabel = document.getElementById('border-value');
  slider.addEventListener('input', function() {
    borderBase = parseFloat(slider.value);
    valueLabel.textContent = borderBase.toFixed(2) + 'px';
    draw();
  });

  // ============================================================================
  // Display settings
  // Wires up the settings panel: colors, border widths and map options.
  // ============================================================================
  function setupColorSetting(pickerId, hexId, onChange) {
    var picker = document.getElementById(pickerId), hex = document.getElementById(hexId);
    picker.addEventListener('input', function() {
      hex.value = picker.value;
      hex.classList.remove('input-error');
      onChange(picker.value);
    });
    hex.addEventListener('input', function() {
      var v = hex.value.trim();
      if (v.charAt(0) !== '#') v = '#' + v;
      if (/^#[0-9a-fA-F]{6}$/.test(v)) {
        v = v.toLowerCase();
        picker.value = v;
        hex.classList.remove('input-error');
        onChange(v);
      } else {
        hex.classList.add('input-error');
      }
    });
    hex.addEventListener('blur', function() {
      hex.value = picker.value;
      hex.classList.remove('input-error');
    });
  }
  setupColorSetting('border-color', 'border-color-hex', function(c) { borderColor = c; draw(); });
  setupColorSetting('district-border-color', 'district-border-color-hex', function(c) { districtBorderColor = c; draw(); });
  setupColorSetting('county-border-color', 'county-border-color-hex', function(c) { countyBorderColor = c; draw(); });
  setupColorSetting('city-border-color', 'city-border-color-hex', function(c) { cityBorderColor = c; draw(); });

  setupColorSetting('overlay-color', 'overlay-color-hex', function(c) { overlayColor = c; draw(); });
  var overlayWidthSlider = document.getElementById('overlay-width-slider');
  var overlayWidthValue = document.getElementById('overlay-width-value');
  overlayWidthSlider.addEventListener('input', function() {
    overlayWidth = parseFloat(overlayWidthSlider.value);
    overlayWidthValue.textContent = overlayWidth.toFixed(2) + 'px';
    draw();
  });

  var countyBorderSlider = document.getElementById('county-border-slider');
  var countyBorderValueLabel = document.getElementById('county-border-value');
  countyBorderSlider.addEventListener('input', function() {
    countyBorderBase = parseFloat(countyBorderSlider.value);
    countyBorderValueLabel.textContent = countyBorderBase.toFixed(2) + 'px';
    draw();
  });

  var cityBorderSlider = document.getElementById('city-border-slider');
  var cityBorderValueLabel = document.getElementById('city-border-value');
  cityBorderSlider.addEventListener('input', function() {
    cityBorderBase = parseFloat(cityBorderSlider.value);
    cityBorderValueLabel.textContent = cityBorderBase.toFixed(2) + 'px';
    draw();
  });

  var districtBorderSlider = document.getElementById('district-border-slider');
  var districtBorderValueLabel = document.getElementById('district-border-value');
  districtBorderSlider.addEventListener('input', function() {
    districtBorderBase = parseFloat(districtBorderSlider.value);
    districtBorderValueLabel.textContent = districtBorderBase.toFixed(2) + 'px';
    draw();
  });

  var showCdpCheckbox = document.getElementById('show-cdp-places');
  showCdpCheckbox.addEventListener('change', function() {
    showCdpPlaces = showCdpCheckbox.checked;
    applyCityLayer();
    for (var ci = 0; ci < shapes.length; ci++) shapes[ci]._inCityArea = undefined;
    refreshGroupColors();
    draw();
  });

  var showDistrictLabelsCheckbox = document.getElementById('show-district-labels');
  showDistrictLabelsCheckbox.addEventListener('change', function() {
    showDistrictLabels = showDistrictLabelsCheckbox.checked;
    draw();
  });

  var showUnitsInDistrictCheckbox = document.getElementById('show-units-in-district');
  showUnitsInDistrictCheckbox.addEventListener('change', function() {
    showUnitsInDistrict = showUnitsInDistrictCheckbox.checked;
    refreshHighlight();
  });

  var paintBy = 'unit';
  var paintByButtons = { unit: document.getElementById('paintby-unit'), county: document.getElementById('paintby-county'), block: document.getElementById('paintby-block') };
  Object.keys(paintByButtons).forEach(function(k) {
    paintByButtons[k].addEventListener('click', function() {
      if (editor && paintBy !== k) editor.closeBlocks();
      paintBy = k;
      if (k === 'block' && editor) {
        editor.probe().then(function(ok) {
          editor.notice(ok ? 'Click a ' + geoUnit(false) + ' to open its census blocks.' : 'Block data has not been built yet. Run build_all.py to create it.', !ok);
        });
      }
      drawHoverOutline();
      Object.keys(paintByButtons).forEach(function(o) { paintByButtons[o].classList.toggle('active', o === k); });
      if (k === 'county' && !showCountyBordersCheckbox.checked) {
        showCountyBordersCheckbox.checked = true;
        showCountyBorders = true;
        draw();
      }
      if (k === 'city' && !showCityBordersCheckbox.checked) {
        showCityBordersCheckbox.checked = true;
        showCityBorders = true;
        draw();
      }
      updateDetailHeading();
      if (detailShape) showDetail(detailShape);
    });
  });

  function refreshHighlight() {
    for (var i = 0; i < shapes.length; i++) recolorShape(shapes[i]);
    draw();
  }
  var showBasemapCheckbox = document.getElementById('show-basemap');
  showBasemapCheckbox.addEventListener('change', function() {
    basemapOn = showBasemapCheckbox.checked;
    document.getElementById('basemap-attribution').hidden = !basemapOn;
    updateBasemapHint();
    draw();
  });
  var showPlaceNamesCheckbox = document.getElementById('show-place-names');
  showPlaceNamesCheckbox.addEventListener('change', function() {
    placeLabelsOn = showPlaceNamesCheckbox.checked;
    draw();
  });
  var placeNamesFrontCheckbox = document.getElementById('place-names-front');
  placeNamesFrontCheckbox.addEventListener('change', function() {
    placeLabelsBehind = !placeNamesFrontCheckbox.checked;
    draw();
  });
  var shapeOpacitySlider = document.getElementById('shape-opacity');
  shapeOpacitySlider.addEventListener('input', function() {
    shapeAlpha = parseFloat(shapeOpacitySlider.value);
    document.getElementById('shape-opacity-value').textContent = Math.round(shapeAlpha * 100) + '%';
    draw();
  });
  updateBasemapHint();

  var hoverDistrictCheckbox = document.getElementById('hover-district');
  hoverDistrictCheckbox.addEventListener('change', function() {
    hoverDistrictMode = hoverDistrictCheckbox.checked;
    updateDistrictInfo();
  });
  var highlightDistrictCheckbox = document.getElementById('highlight-district');
  highlightDistrictCheckbox.addEventListener('change', function() {
    highlightDistrict = highlightDistrictCheckbox.checked;
    refreshHighlight();
  });

  var showCountyBordersCheckbox = document.getElementById('show-county-borders');
  showCountyBordersCheckbox.addEventListener('change', function() {
    showCountyBorders = showCountyBordersCheckbox.checked;
    draw();
  });
  var showCityBordersCheckbox = document.getElementById('show-city-borders');
  showCityBordersCheckbox.addEventListener('change', function() {
    showCityBorders = showCityBordersCheckbox.checked;
    draw();
  });
  document.getElementById('show-county-results').addEventListener('change', function() {
    showCountyResults = this.checked;
    if (this.checked && !showCountyBordersCheckbox.checked) { showCountyBordersCheckbox.checked = true; showCountyBorders = true; }
    refreshGroupColors();
  });
  document.getElementById('show-city-results').addEventListener('change', function() {
    showCityResults = this.checked;
    if (this.checked && !showCityBordersCheckbox.checked) { showCityBordersCheckbox.checked = true; showCityBorders = true; }
    refreshGroupColors();
    if (this.checked) requestAllCityShares();
  });

  // ============================================================================
  // Boundary overlay
  // Draws the borders from an uploaded GeoJSON file on top of the map (view only).
  // ============================================================================
  var overlayUploadBtn = document.getElementById('overlay-upload');
  var overlayClearBtn = document.getElementById('overlay-clear');
  var overlayFileInput = document.getElementById('overlay-file');
  var overlayNameEl = document.getElementById('overlay-name');

  function overlayCollect(g, out) {
    if (!g || typeof g !== 'object') return;
    var i;
    switch (g.type) {
      case 'FeatureCollection': for (i = 0; i < (g.features || []).length; i++) overlayCollect(g.features[i], out); break;
      case 'Feature': overlayCollect(g.geometry, out); break;
      case 'GeometryCollection': for (i = 0; i < (g.geometries || []).length; i++) overlayCollect(g.geometries[i], out); break;
      case 'Polygon': for (i = 0; i < g.coordinates.length; i++) out.push(g.coordinates[i]); break;
      case 'MultiPolygon': g.coordinates.forEach(function(poly) { poly.forEach(function(r) { out.push(r); }); }); break;
      case 'LineString': out.push(g.coordinates); break;
      case 'MultiLineString': g.coordinates.forEach(function(l) { out.push(l); }); break;
    }
  }
  function makeAlbersInverse(lat1d, lat2d, lat0d, lon0d, fe, fn) {
    var D = Math.PI / 180, a = 6378137, e2 = 0.00669438002290, e = Math.sqrt(e2);
    function q(phi) { var sn = Math.sin(phi); return (1 - e2) * (sn / (1 - e2 * sn * sn) - Math.log((1 - e * sn) / (1 + e * sn)) / (2 * e)); }
    function m(phi) { var sn = Math.sin(phi); return Math.cos(phi) / Math.sqrt(1 - e2 * sn * sn); }
    var m1 = m(lat1d * D), m2 = m(lat2d * D), q0 = q(lat0d * D), q1 = q(lat1d * D), q2 = q(lat2d * D);
    var n = (m1 * m1 - m2 * m2) / (q2 - q1), C = m1 * m1 + n * q1, rho0 = a * Math.sqrt(C - n * q0) / n;
    return function(X, Y) {
      var x = X - fe, y = Y - fn, dy = rho0 - y, rho = Math.sqrt(x * x + dy * dy);
      var qq = (C - (rho * n / a) * (rho * n / a)) / n;
      var th = Math.atan2(x, dy), phi = Math.asin(Math.max(-1, Math.min(1, qq / 2)));
      for (var i = 0; i < 8; i++) {
        var sn = Math.sin(phi), cs = Math.cos(phi), w = 1 - e2 * sn * sn;
        var dphi = w * w / (2 * cs) * (qq / (1 - e2) - sn / w + Math.log((1 - e * sn) / (1 + e * sn)) / (2 * e));
        phi += dphi;
        if (Math.abs(dphi) < 1e-11) break;
      }
      return [lon0d + th / n / D, phi / D];
    };
  }
  function overlayConverterFor(doc) {
    var crs = doc && doc.crs && doc.crs.properties && doc.crs.properties.name;
    crs = typeof crs === 'string' ? crs : '';
    if (/3310/.test(crs)) return makeAlbersInverse(34, 40.5, 0, -120, 0, -4000000);
    if (/3857|900913/.test(crs)) return function(X, Y) { var R = 6378137; return [X / R * 180 / Math.PI, Math.atan(Math.sinh(Y / R)) * 180 / Math.PI]; };
    return null;
  }
  function overlayBuildPath() {
    overlayPath = null;
    if (!overlayLines || !geoProj) return;
    var paths = [new Path2D(), new Path2D(), new Path2D()], polys = [];
    overlayLines.forEach(function(line) {
      var pts = line.map(function(ll) { return geoProj.fwd(ll[0], ll[1]); });
      polys.push(pts);
      for (var l = 0; l < 3; l++) {
        var e2 = LOD_EPS[l] * LOD_EPS[l], lx = pts[0][0], ly = pts[0][1];
        paths[l].moveTo(lx, ly);
        for (var i = 1; i < pts.length; i++) {
          var dx = pts[i][0] - lx, dy = pts[i][1] - ly;
          if (i === pts.length - 1 || dx * dx + dy * dy >= e2) { paths[l].lineTo(pts[i][0], pts[i][1]); lx = pts[i][0]; ly = pts[i][1]; }
        }
      }
    });
    overlayPath = paths;
    overlayPolys = polys;
  }
  function overlayClear() {
    overlayLines = null;
    overlayPath = null;
    overlayLabel = '';
    overlayNameEl.textContent = '';
    overlayClearBtn.style.display = 'none';
    overlayUploadBtn.textContent = 'Upload';
    draw();
  }
  function overlayLoadFile(file) {
    var reader = new FileReader();
    reader.onload = function() {
      var doc;
      try { doc = JSON.parse(reader.result); } catch (err) { doc = null; }
      if (!doc) { alert('That file is not valid GeoJSON.'); return; }
      var lines = [];
      try { overlayCollect(doc, lines); } catch (err) { lines = []; }
      lines = lines.filter(function(l) { return Array.isArray(l) && l.length > 1 && l.every(function(pt) { return Array.isArray(pt) && isFinite(pt[0]) && isFinite(pt[1]); }); });
      if (!lines.length) { alert('That file has no polygon or line boundaries to show.'); return; }
      var convert = overlayConverterFor(doc);
      if (convert) lines = lines.map(function(l) { return l.map(function(pt) { return convert(pt[0], pt[1]); }); });
      var inRange = lines.every(function(l) { return l.every(function(pt) { return Math.abs(pt[0]) <= 180 && Math.abs(pt[1]) <= 90; }); });
      if (!inRange) { alert('That file does not use longitude/latitude coordinates (WGS 84) or a coordinate system Civitas can convert (California Albers EPSG:3310 or Web Mercator EPSG:3857), so it cannot be placed on the map. Re-export it as standard GeoJSON.'); return; }
      overlayLines = lines;
      overlayLabel = file.name;
      loadGeometry().then(function() {
        overlayBuildPath();
        if (!overlayPath) { alert('The map is not ready for an overlay yet. Try again in a moment.'); overlayLines = null; return; }
        overlayNameEl.textContent = file.name + ' (' + lines.length.toLocaleString() + ' boundaries)';
        overlayClearBtn.style.display = '';
        overlayUploadBtn.textContent = 'Replace';
        draw();
      });
    };
    reader.readAsText(file);
  }
  overlayUploadBtn.addEventListener('click', function() { overlayFileInput.click(); });
  overlayClearBtn.addEventListener('click', overlayClear);
  overlayFileInput.addEventListener('change', function() {
    if (overlayFileInput.files && overlayFileInput.files[0]) overlayLoadFile(overlayFileInput.files[0]);
    overlayFileInput.value = '';
  });

  var legendTitle = document.getElementById('legend-title');
  // The legend's title (an election, or "Shift From ... → ...") always stays on one line. When the full text is too wide, its font first
  // gets a little smaller (down to 80%); if it still does not fit, the short text (data-short) is used, shrinking further if it must.
  function fitOneLine(el, reset) {
    var full = el.dataset.full !== undefined ? el.dataset.full : el.textContent, short = el.dataset.short || '';
    if (el.textContent !== full) el.textContent = full;
    if (reset) el.style.fontSize = '';
    if (!el.clientWidth) return;   // hidden right now: fitted again when it is shown (ResizeObserver below)
    function shrink(minPx) {
      var fs = parseFloat(getComputedStyle(el).fontSize);
      while (el.scrollWidth > el.clientWidth + 1 && fs > minPx) { fs -= 0.5; el.style.fontSize = fs + 'px'; }
      return el.scrollWidth <= el.clientWidth + 1;
    }
    var base = parseFloat(getComputedStyle(el).fontSize);
    if (!short) { shrink(6); return; }
    if (shrink(base * 0.8)) return;
    el.textContent = short;
    el.style.fontSize = reset ? '' : base + 'px';
    shrink(6);
  }
  function setLegendTitle(full, short) {
    legendTitle.dataset.full = full;
    legendTitle.dataset.short = short || '';
    legendTitle.textContent = full;
    fitOneLine(legendTitle, true);
  }
  try {
    new ResizeObserver(function() { fitOneLine(legendTitle, true); }).observe(legendTitle);
  } catch (err) {}

  // ============================================================================
  // Sidebars and layer panels
  // Opens, closes and fills the sidebars and the demographic layer panels.
  // ============================================================================
  function setupSidebarToggle(sidebarId, buttonId, cssVar, expandedWidth, collapsedWidth, openGlyph, closedGlyph) {
    var panel = document.getElementById(sidebarId);
    var btn = document.getElementById(buttonId);
    var collapsed = false;
    btn.textContent = openGlyph;
    btn.addEventListener('click', function() {
      collapsed = !collapsed;
      panel.classList.toggle('collapsed', collapsed);
      document.documentElement.style.setProperty(cssVar, collapsed ? collapsedWidth : (typeof expandedWidth === 'function' ? expandedWidth() : expandedWidth));
      btn.textContent = collapsed ? closedGlyph : openGlyph;
    });
  }
  var DISTRICT_SIDEBAR_MIN_W = 310;
  var DISTRICT_SIDEBAR_MAX_W = 560;
  var districtSidebarW = DISTRICT_SIDEBAR_MIN_W;
  function fitDistrictSidebar() {
    var panel = document.getElementById('district-sidebar');
    var rows = districtList.children;
    var widest = 0;
    districtList.classList.add('measuring');   // names take their natural width (not the stretched one), so the measure does not grow with the panel
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      var rs = getComputedStyle(row);
      var gap = parseFloat(rs.columnGap) || 0;
      var w = parseFloat(rs.paddingLeft) + parseFloat(rs.paddingRight) + parseFloat(rs.borderLeftWidth) + parseFloat(rs.borderRightWidth);
      for (var c = 0; c < row.children.length; c++) {
        var ch = row.children[c];
        var cs = getComputedStyle(ch);
        var natural = ch.classList.contains('district-name') ? ch.scrollWidth + 1 : (ch.tagName === 'INPUT' ? 150 : ch.offsetWidth);
        w += natural + (parseFloat(cs.marginLeft) || 0) + (parseFloat(cs.marginRight) || 0);
      }
      w += gap * Math.max(0, row.children.length - 1);
      if (w > widest) widest = w;
    }
    districtList.classList.remove('measuring');
    var chrome = 17;
    for (var el = districtList; el && el !== panel.parentNode; el = el.parentNode) {
      var s = getComputedStyle(el);
      chrome += (parseFloat(s.paddingLeft) || 0) + (parseFloat(s.paddingRight) || 0) + (parseFloat(s.borderLeftWidth) || 0) + (parseFloat(s.borderRightWidth) || 0);
      if (el !== districtList) chrome += (parseFloat(s.marginLeft) || 0) + (parseFloat(s.marginRight) || 0);
    }
    districtSidebarW = Math.max(districtSidebarW, DISTRICT_SIDEBAR_MIN_W, Math.min(DISTRICT_SIDEBAR_MAX_W, Math.ceil(widest + chrome)));
    if (!panel.classList.contains('collapsed')) {
      document.documentElement.style.setProperty('--district-sidebar-w', districtSidebarW + 'px');
      for (var pass = 0; pass < 3 && districtSidebarW < DISTRICT_SIDEBAR_MAX_W; pass++) {
        var deficit = 0;
        var names = districtList.querySelectorAll('.district-name');
        for (var n = 0; n < names.length; n++) deficit = Math.max(deficit, names[n].scrollWidth - names[n].clientWidth);
        if (deficit <= 1.5) break;   // a pixel of rounding is not a clipped name (it used to add 2-3 px at every redraw)
        districtSidebarW = Math.min(DISTRICT_SIDEBAR_MAX_W, districtSidebarW + Math.ceil(deficit));
        document.documentElement.style.setProperty('--district-sidebar-w', districtSidebarW + 'px');
      }
    }
  }
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(function() { fitDistrictSidebar(); });
  setupSidebarToggle('district-sidebar', 'toggle-district-sidebar', '--district-sidebar-w', function() { return districtSidebarW + 'px'; }, '0px', '<', '>');
  setupSidebarToggle('detail-sidebar', 'toggle-detail-sidebar', '--right-sidebar-w', '270px', '0px', '>', '<');

  var layerPanels = {
    elections: { panel: document.getElementById('race-sidebar'), btn: document.getElementById('layer-elections') },
    demographics: { panel: document.getElementById('demo-sidebar'), btn: document.getElementById('layer-demographics') },
  };
  var openLayerPanel = null;   // the layer panel chosen with the Elections / Demographics buttons
  var layerHidden = false;     // ... and whether its arrow has tucked it away (the arrow stays, to bring it back)
  var layerToggle = document.getElementById('toggle-layer-sidebar');
  function placeLayerToggle() {   // the arrow sits on the right edge of the open panel, or just right of the left menu when the panel is tucked away
    var p = openLayerPanel && layerPanels[openLayerPanel].panel;
    layerToggle.hidden = !p;
    if (!p) return;
    var r = p.getBoundingClientRect();
    layerToggle.textContent = layerHidden ? '>' : '<';
    layerToggle.style.left = (layerHidden ? r.left + 36 : r.right + 8) + 'px';   // outside the panel's scroll bar; tucked away: right of the left menu's arrow
  }
  function showLayerPanels() {
    Object.keys(layerPanels).forEach(function(k) {
      var open = k === openLayerPanel;
      layerPanels[k].panel.classList.toggle('collapsed', !open || layerHidden);
      layerPanels[k].btn.classList.toggle('active', open);
    });
    placeLayerToggle();
  }
  function toggleLayerPanel(which) {
    openLayerPanel = openLayerPanel === which ? null : which;
    layerHidden = false;
    showLayerPanels();
  }
  Object.keys(layerPanels).forEach(function(k) {
    layerPanels[k].btn.addEventListener('click', function() { toggleLayerPanel(k); });
  });
  layerToggle.addEventListener('click', function() { layerHidden = !layerHidden; showLayerPanels(); });
  try {
    var layerRO = new ResizeObserver(placeLayerToggle);   // the panels are as wide as their contents, and the left menu moves them
    Object.keys(layerPanels).forEach(function(k) { layerRO.observe(layerPanels[k].panel); });
    layerRO.observe(document.getElementById('district-sidebar'));
  } catch (err) {}
  document.getElementById('toggle-district-sidebar').addEventListener('click', function() { setTimeout(placeLayerToggle, 0); setTimeout(placeLayerToggle, 260); });
  window.addEventListener('resize', placeLayerToggle);

  var demoButtons = {};
  var demoValueEls = {};
  var demoList = document.getElementById('demo-list');
  function addDemoButtons(layers, parent) {
    layers.forEach(function(L) {
      var b = document.createElement('button');
      b.className = 'race-box';
      b.type = 'button';
      var lbl = document.createElement('span');
      lbl.className = 'race-label';
      lbl.textContent = L.label;
      b.title = L.label;
      b.appendChild(lbl);
      var v = document.createElement('span');
      v.className = 'race-margin';
      b.appendChild(v);
      b.addEventListener('click', function() {
        if (layerMode === 'population' && popKey === L.key) return;
        popKey = L.key;
        setLayerMode('population');
      });
      demoButtons[L.key] = b;
      demoValueEls[L.key] = v;
      (parent || demoList).appendChild(b);
    });
  }
  addDemoButtons(POP_LAYERS);
  addDemoSection(POP_MORE_LAYERS, 0, 'More population categories');
  var chgHeading = document.createElement('div');
  chgHeading.className = 'race-year-label';
  chgHeading.textContent = 'Population Change';
  demoList.appendChild(chgHeading);
  var chgRow = document.createElement('div');
  chgRow.style.cssText = 'display:flex;gap:8px;margin:2px 0 8px;';
  function makeChgSelect(initial, text) {
    var wrap = document.createElement('div');
    wrap.className = 'district-controls';   // same look as the Year dropdown
    wrap.style.cssText = 'flex:1;margin-bottom:0;';
    var lab = document.createElement('label');
    lab.textContent = text;
    wrap.appendChild(lab);
    var sel = document.createElement('select');
    sel.wrap = wrap;
    wrap.appendChild(sel);
    ['2000', '2010', '2020', '2024'].forEach(function(y) {
      var op = document.createElement('option');
      op.value = y;
      op.textContent = y;
      sel.appendChild(op);
    });
    sel.value = initial;
    return sel;
  }
  var chgFromSel = makeChgSelect(chgFrom, 'From'), chgToSel = makeChgSelect(chgTo, 'To');
  function chgSyncButton() {
    syncChgLabels();
    var C = POP_CHANGE_LAYERS[0];
    var b = demoButtons.popchg;
    if (b) { b.title = C.label; b.querySelector('.race-label').textContent = C.label; }
  }
  function chgChanged() {
    chgFrom = chgFromSel.value;
    chgTo = chgToSel.value;
    chgSyncButton();
    if (layerMode === 'population' && popKey === 'popchg') {
      setLayerMode('population');
      syncLayerUI();
    }
  }
  chgFromSel.addEventListener('change', chgChanged);
  chgToSel.addEventListener('change', chgChanged);
  chgRow.appendChild(chgFromSel.wrap);
  chgRow.appendChild(chgToSel.wrap);
  demoList.appendChild(chgRow);
  addDemoButtons(POP_CHANGE_LAYERS);
  var tabulaHeading = document.createElement('div');
  tabulaHeading.className = 'race-year-label';
  tabulaHeading.textContent = 'Tabula America Index';
  demoList.appendChild(tabulaHeading);
  addDemoButtons(TABULA_LAYERS);
  var ethHeading = document.createElement('div');
  ethHeading.className = 'race-year-label';
  ethHeading.textContent = 'Ethnicity (' + demoSource('eth') + ')';
  demoList.appendChild(ethHeading);
  addDemoButtons(ETH_LAYERS);
  var eduHeading = document.createElement('div');
  eduHeading.className = 'race-year-label';
  eduHeading.textContent = 'Education (' + demoSource('edu') + ')';
  demoList.appendChild(eduHeading);
  function addDemoSection(layers, shown, moreText) {
    addDemoButtons(layers.slice(0, shown));
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'edu-more-btn';
    var list = document.createElement('div');
    list.hidden = true;
    function sync() { btn.textContent = (list.hidden ? '▸ ' : '▾ ') + moreText; }
    btn.addEventListener('click', function() { list.hidden = !list.hidden; sync(); });
    sync();
    demoList.appendChild(btn);
    demoList.appendChild(list);
    addDemoButtons(layers.slice(shown), list);
  }
  addDemoSection(EDU_LAYERS, 2, 'More education categories');
  var incHeading = document.createElement('div');
  incHeading.className = 'race-year-label';
  incHeading.textContent = 'Income (' + demoSource('inc') + ')';
  demoList.appendChild(incHeading);
  addDemoSection(INC_LAYERS, 4, 'More income categories');
  var densHeading = document.createElement('div');
  densHeading.className = 'race-year-label';
  densHeading.textContent = 'Population Density (' + demoSource('eth') + ')';
  demoList.appendChild(densHeading);
  addDemoButtons(DENSITY_LAYERS);
  var ageHeading = document.createElement('div');
  ageHeading.className = 'race-year-label';
  ageHeading.textContent = 'Age (' + demoSource('age') + ')';
  demoList.appendChild(ageHeading);
  addDemoButtons(AGE_LAYERS);
  var originHeading = document.createElement('div');
  originHeading.className = 'race-year-label';
  originHeading.textContent = 'Place of Origin (' + demoSource('origin') + ')';
  demoList.appendChild(originHeading);
  addDemoButtons(ORIGIN_LAYERS);
  var engHeading = document.createElement('div');
  engHeading.className = 'race-year-label';
  engHeading.textContent = 'English Proficiency (' + demoSource('lang') + ')';
  demoList.appendChild(engHeading);
  addDemoButtons(ENG_LAYERS);
  var langHeading = document.createElement('div');
  langHeading.className = 'race-year-label';
  langHeading.textContent = 'Language at Home (' + demoSource('lang') + ')';
  demoList.appendChild(langHeading);
  addDemoButtons(LANG_LAYERS);
  var housHeading = document.createElement('div');
  housHeading.className = 'race-year-label';
  housHeading.textContent = 'Housing (' + demoSource('hous') + ')';
  demoList.appendChild(housHeading);
  addDemoButtons(HOUS_LAYERS);
  var demoYearSelect = document.getElementById('demo-year-select');
  function syncDemoLabels() {
    ethHeading.textContent = 'Ethnicity (' + demoSource('eth') + ')';
    eduHeading.textContent = 'Education (' + demoSource('edu') + ')';
    incHeading.textContent = 'Income (' + demoSource('inc') + ')';
    densHeading.textContent = 'Population Density (' + demoSource('eth') + ')';
    ageHeading.textContent = 'Age (' + demoSource('age') + ')';
    originHeading.textContent = 'Place of Origin (' + demoSource('origin') + ')';
    engHeading.textContent = 'English Proficiency (' + demoSource('lang') + ')';
    langHeading.textContent = 'Language at Home (' + demoSource('lang') + ')';
    housHeading.textContent = 'Housing (' + demoSource('hous') + ')';
    var cv = POP_MORE_LAYERS.filter(function(L) { return L.key === 'cvap'; })[0];
    cv.label = 'Citizen VAP \u00b7 ' + (demoYear === '2020' ? 'ACS (2021)' : 'ACS (2024)');
    cv.rowLabel = demoYear === '2020' ? 'CVAP ACS (2021)' : 'CVAP ACS (2024)';
    if (demoButtons.cvap) {
      demoButtons.cvap.title = cv.label;
      demoButtons.cvap.querySelector('.race-label').textContent = cv.label;
    }
    demoYearSelect.value = demoYear;
  }
  function setDemoYear(y) {
    y = y === '2020' ? '2020' : '2024';
    if (y === demoYear) { demoYearSelect.value = demoYear; return; }
    var seen = new Set();
    function visit(o) { if (!o || seen.has(o)) return; seen.add(o); swapDemoValues(o); }
    shapes.forEach(visit);
    if (editor) editor.swapStatic(visit);
    demoYear = y;
    mapTotalsCache = null;
    countyAggCache = {};
    syncDemoLabels();
    if (layerMode === 'population') computePopScale();
    recomputeDistricts();
    if (typeof statsPage !== 'undefined' && !statsPage.hidden) renderStatsExtras();
  }
  demoYearSelect.addEventListener('change', function() { setDemoYear(demoYearSelect.value); });
  syncDemoLabels();
  var legendCat = document.getElementById('legend-cat');
  ETH_GROUPS.forEach(function(g) {
    var row = document.createElement('div');
    row.className = 'legend-cat-row';
    var lab = document.createElement('span');
    lab.className = 'legend-cat-label';
    lab.textContent = g.label;
    var sw = document.createElement('span');
    sw.className = 'legend-cat-swatch';
    sw.style.background = 'linear-gradient(to right, ' + shadeStops(g.color).join(', ') + ')';
    row.appendChild(lab);
    row.appendChild(sw);
    legendCat.appendChild(row);
  });
  var legendCatEnds = document.createElement('div');
  legendCatEnds.className = 'legend-ticks';
  legendCatEnds.style.marginLeft = '66px';
  legendCatEnds.innerHTML = '<span>&lt;30%</span><span>100%</span>';
  legendCat.appendChild(legendCatEnds);
  var legendTabula = document.createElement('div');
  legendTabula.id = 'legend-tabula';
  legendTabula.hidden = true;
  (function() {
    var head = document.createElement('div');
    head.className = 'legend-cat-row';
    var spacer = document.createElement('span');
    spacer.className = 'legend-cat-label';
    spacer.style.width = '118px';
    head.appendChild(spacer);
    ['Urban', 'Suburban', 'Rural'].forEach(function(t) {
      var h = document.createElement('span');
      h.className = 'legend-cat-swatch';
      h.style.height = 'auto';
      h.style.textAlign = 'center';
      h.textContent = t;
      head.appendChild(h);
    });
    legendTabula.appendChild(head);
    [['White Educated', 'White Educated'], ['White Non-Educated', 'White Non-Educated'], ['Black', 'Black'], ['Latino', 'Latino'],
     ['Asian Educated', 'Asian Educated'], ['Asian Non-Educated', 'Asian Non-Educated'], ['Native', 'Native'],
     ['No Majority Educated', 'No-Maj. Educated'], ['No Majority Non-Educated', 'No-Maj. Non-Edu.']].forEach(function(row) {
      var line = document.createElement('div');
      line.className = 'legend-cat-row';
      var lab = document.createElement('span');
      lab.className = 'legend-cat-label';
      lab.style.width = '118px';
      lab.textContent = row[1];
      line.appendChild(lab);
      TABULA_COLORS[row[0]].forEach(function(c) {
        var sw = document.createElement('span');
        sw.className = 'legend-cat-swatch';
        sw.style.background = c;
        line.appendChild(sw);
      });
      legendTabula.appendChild(line);
    });
    var note = document.createElement('div');
    note.className = 'legend-ticks';
    note.style.marginTop = '8px';
    note.textContent = 'Race over 50% of the population \u00b7 educated or not \u00b7 density';
    legendTabula.appendChild(note);
  })();
  legendCat.parentNode.appendChild(legendTabula);
  function updateDemoBubbles() {
    var infoId = infoDistrictId();
    var src = (infoId !== null && districtStats[infoId]) ? districtStats[infoId] : mapTotals;
    POP_LAYERS.concat(POP_MORE_LAYERS, POP_CHANGE_LAYERS, ETH_LAYERS, AGE_LAYERS, ORIGIN_LAYERS, ENG_LAYERS, LANG_LAYERS, EDU_LAYERS, INC_LAYERS, HOUS_LAYERS, TABULA_LAYERS, DENSITY_LAYERS).forEach(function(L) {
      demoValueEls[L.key].textContent = L.tabula ? tabulaShort(tabulaClass(src)) : layerText(src, L);
    });
  }
  var legendElection = document.getElementById('legend-election');
  var legendPop = document.getElementById('legend-pop');
  function syncLayerUI() {
    var pop = layerMode === 'population';
    Object.keys(demoButtons).forEach(function(k) { demoButtons[k].classList.toggle('active', pop && k === popKey); });
    legendElection.hidden = pop;
    legendPop.hidden = !pop;
    var shiftView = !pop && shiftActive();
    var turnoutView = !pop && electionView === 'turnout';
    ['d', 'di'].forEach(function(i) {
      document.getElementById(i + '-turnout-row').hidden = !turnoutView || shiftView;
      document.getElementById(i + '-margin-row').hidden = turnoutView || shiftView;
    });
    document.getElementById('legend-turnout').hidden = !turnoutView || shiftView;
    document.getElementById('legend-margin').hidden = turnoutView || shiftView;
    document.getElementById('legend-shift').hidden = !shiftView;
    if (shiftView) renderShiftLegend();
    document.getElementById('election-view-margin').classList.toggle('active', electionView === 'margin');
    document.getElementById('election-view-turnout').classList.toggle('active', electionView === 'turnout');
    if (activeRace) setLegendTitle(turnoutView ? activeRace.legend.replace(/margin$/, 'turnout') : activeRace.legend);
    if (shiftView) setLegendTitle(shiftTitle(false), shiftTitle(true));
    Array.prototype.forEach.call(document.querySelectorAll('.legend-bar-pop'), function(b) { b.style.background = schemeGradientCss(); });
    updateRaceButtons();
    if (turnoutView) {
      document.getElementById('legend-turnout-lo').textContent = '0%';
      document.getElementById('legend-turnout-mid').textContent = '50%';
      document.getElementById('legend-turnout-hi').textContent = '100%';
    }
    if (pop) {
      Array.prototype.forEach.call(document.querySelectorAll('#race-list .race-box'), function(b) { b.classList.remove('active'); });
      Array.prototype.forEach.call(document.querySelectorAll('.legend-bar-pop'), function(b) { b.style.background = schemeGradientCss(); });
      var L = popLayerFor(popKey);
      if (L.chg) {
        document.querySelector('#legend-pop-bars > .legend-bar-pop').style.background = chgGradientCss(popScale);
        document.querySelector('#legend-dpop-block .legend-bar-pop').style.background = chgGradientCss(districtPopScale);
      }
      document.getElementById('legend-pop-title').textContent = (L.title ? L.title.charAt(0).toUpperCase() + L.title.slice(1) + ' (' + demoSource('lang') + ') \u00b7 ' : L.inc ? 'Household income (' + demoSource('inc') + ') \u00b7 ' : L.edu ? 'Education (' + demoSource('edu') + ') \u00b7 ' : L.age ? 'Age (' + demoSource('age') + ') \u00b7 ' : L.origin ? 'Place of origin (' + demoSource('origin') + ') \u00b7 ' : L.hous ? 'Housing (' + demoSource('hous') + ') \u00b7 ' : L.density ? 'Population density (' + demoSource('eth') + ') \u00b7 ' : L.pct || L.cat ? 'Ethnicity (' + demoSource('eth') + ') \u00b7 ' : 'Population \u00b7 ') + L.label;
      document.getElementById('legend-pop-bars').hidden = !!(L.cat || L.tabula);
      document.getElementById('legend-cat').hidden = !L.cat;
      document.getElementById('legend-tabula').hidden = !L.tabula;
      document.getElementById('legend-dpop-block').hidden = !!(L.pct || L.tabula);
      if (L.tabula) document.getElementById('legend-pop-title').textContent = 'Tabula America Index';
      document.getElementById('legend-pop-scale-label').textContent = L.median ? capFirst(geoUnit(false)) + ' median household income' : L.avg ? capFirst(geoUnit(false)) + ' average age' : L.density ? capFirst(geoUnit(false)) + ' people per km\u00b2' : L.hous ? (L.dollar ? capFirst(geoUnit(false)) + ' median home value' : L.year ? capFirst(geoUnit(false)) + ' average year built' : L.den === 'hu_total' ? 'Share of housing units (%)' : 'Share of occupied housing units (%)') : L.inc ? 'Share of households (%)' : L.edu ? 'Share of adults 25+ (%)' : L.pop5 ? 'Share of population 5+ (%)' : L.pct ? 'Share of population (%)' : L.chg ? capFirst(geoUnit(false)) + ' population change (%)' : capFirst(geoUnit(false)) + ' population';
      document.getElementById('legend-dpop-scale-label').textContent = L.median ? 'District median household income' : L.avg ? 'District average age' : L.density ? 'District people per km\u00b2' : L.hous && L.dollar ? 'District median home value' : L.year ? 'District average year built' : L.chg ? 'District population change (%)' : 'District population';
      if (L.pct) {
        ['legend-pop-', 'legend-dpop-'].forEach(function(pre) {
          document.getElementById(pre + 'lo').textContent = '0%';
          document.getElementById(pre + 'mid').textContent = '50%';
          document.getElementById(pre + 'hi').textContent = '100%';
        });
      } else {
        var dHas = districtPopScale.hi > 0;
        var tick = function(v) { return L.chg ? (v > 0 ? '+' : '') + v.toFixed(0) + '%' : L.density ? densityText(v) : L.year ? String(Math.round(v)) : L.dollar ? (v >= 1e6 ? '$' + (v / 1e6).toFixed(1) + 'M' : '$' + Math.round(v / 1000) + 'K') : Math.round(v).toLocaleString(); };
        var dMid = districtPopScale.mid !== undefined ? districtPopScale.mid : (districtPopScale.lo + districtPopScale.hi) / 2;
        if (L.chg) dHas = districtPopScale.hi > 0 || districtPopScale.lo < 0;
        document.getElementById('legend-dpop-lo').textContent = dHas ? tick(districtPopScale.lo) : '';
        document.getElementById('legend-dpop-mid').textContent = L.chg ? '0%' : dHas ? tick(dMid) : '';
        document.getElementById('legend-dpop-hi').textContent = dHas ? tick(districtPopScale.hi) : '';
        document.getElementById('legend-pop-lo').textContent = '≤' + tick(popScale.lo);
        document.getElementById('legend-pop-mid').textContent = L.chg ? '0%' : tick(popScale.mid !== undefined ? popScale.mid : (popScale.lo + popScale.hi) / 2);
        document.getElementById('legend-pop-hi').textContent = tick(popScale.hi) + '+';
      }
    }
  }
  function cardRace() {
    if (layerMode === 'election' && selectedRaceKey) return raceByKey(selectedRaceKey);
    return raceByKey('president-2024') || allRaces[0] || null;
  }
  function raceByKey(key) {
    for (var i = 0; i < allRaces.length; i++) if (allRaces[i].key === key) return allRaces[i];
    return null;
  }
  function syncCardRace() {
    var want = cardRace();
    if (want && (!activeRace || activeRace.key !== want.key)) loadRace(want);
  }
  function setLayerMode(mode) {
    layerMode = mode;
    if (mode === 'population') computePopScale();
    syncLayerUI();
    syncCardRace();
    recomputeDistricts();
  }
  ['margin', 'turnout'].forEach(function(v) {
    document.getElementById('election-view-' + v).addEventListener('click', function() {
      electionView = v;
      if (v === 'turnout') ensureRaceTurnouts();
      if (layerMode !== 'election') setLayerMode('election');
      else recomputeDistricts();
    });
  });
  var demoSchemeSelect = document.getElementById('demo-scheme');
  Object.keys(POP_SCHEMES).forEach(function(k) {
    var opt = document.createElement('option');
    opt.value = k;
    opt.textContent = POP_SCHEMES[k].label;
    demoSchemeSelect.appendChild(opt);
  });
  demoSchemeSelect.value = popSchemeKey;
  demoSchemeSelect.addEventListener('change', function() {
    popSchemeKey = demoSchemeSelect.value;
    syncLayerUI();
    recomputeDistricts();
  });

  var shapesIndex = null;
  var shapesByCounty = {};
  var shapesByCity = {};   // city name -> its units (units in no city are not listed)
  var mapTotalsCache = null;
  var MAX_CONCURRENT = IS_DESKTOP ? 16 : 4, activeFetches = 0, fetchWaiting = [];   // files are local in the desktop app

  var BUILD_ID = '__BUILD_ID__';
  // ============================================================================
  // Loading geometry and races
  // Fetches the geometry and race files and builds the shapes from them.
  // ============================================================================
  function versioned(url) { return url + (url.indexOf('?') < 0 ? '?v=' : '&v=') + BUILD_ID; }

  function fetchJSON(url) {
    return new Promise(function(resolve, reject) {
      var attempt = 0;
      function run() {
        activeFetches++;
        fetch(versioned(url)).then(function(r) {
          if (r.status === 429 || r.status >= 500) { var e = new Error('HTTP ' + r.status); e.retry = true; throw e; }
          if (!r.ok) throw new Error('HTTP ' + r.status + ' for ' + url);
          return r.json();
        }).then(function(j) { done(); resolve(j); }, function(err) {
          done();
          if (err instanceof TypeError || err instanceof SyntaxError) err.retry = true;
          if (err.retry && attempt < 8) { setTimeout(function() { fetchWaiting.push(run); pump(); }, 500 * Math.pow(1.7, attempt++)); }
          else {
            if (err instanceof TypeError) err.message = 'the connection was interrupted loading ' + url.split('/').slice(-2).join('/') + '. Please reload to try again';
            reject(err);
          }
        });
      }
      fetchWaiting.push(run);
      pump();
    });
  }

  function done() { activeFetches--; pump(); }

  function pump() {
    while (activeFetches < MAX_CONCURRENT && fetchWaiting.length) fetchWaiting.shift()();
  }

  var geometryReady = null;

  function loadGeometry() {
    if (geometryReady) return geometryReady;
    var geoDir = currentState.dataDir + 'geometry/';
    geometryReady = fetchJSON(geoDir + 'manifest.json')
      .then(function(manifest) {
        base = { x: 0, y: 0, w: manifest.width, h: manifest.height };
        geoProj = manifest.projection ? makeProjection(manifest.projection) : null;
        KM2_PER_UNIT = manifest.projection && manifest.projection.scale ? Math.pow(6371.0088 / manifest.projection.scale, 2) : 0;
        tileCache = {};
        tileQueue = [];
        basemapDrawn = [];
        updateBasemapHint();
        var vw = base.w / defaultScale, vh = base.h / defaultScale;
        view = { x: base.x - (vw - base.w) / 2, y: base.y - (vh - base.h) / 2, w: vw, h: vh };
        if (manifest.counties) {
          fetchJSON(geoDir + manifest.counties)
            .then(function(c) {
              countyBorderPath = new Path2D();
              countyRecordPaths = [];
              countyOutlineCache = {};
              var countyRings = [], runs = c.lines && c.lines.length ? c.lines : null;
              c.records.forEach(function(rec) {
                var cp = new Path2D(rec.d);
                if (!runs) parseRings(rec.d).forEach(function(r) { countyRings.push(r); });
                countyRecordPaths.push(cp);
                if (!runs) countyBorderPath.addPath(cp);
              });
              // A build that wrote "lines" (every shared border once) is stroked from those: no doubled lines between counties.
              if (runs) runs.forEach(function(d) { countyBorderPath.addPath(new Path2D(d)); parseRings(d).forEach(function(r) { countyRings.push(r); }); });
              countyLinesOpen = !!runs;
              countyLineRings = countyRings;
              draw();
            })
            .catch(function() {});
        }
        if (manifest.cities) {
          fetchJSON(geoDir + manifest.cities)
            .then(function(c) {
              cityData = c;
              cdpNames = {};
              c.records.forEach(function(rec) { if (rec.cdp) cdpNames[rec.name] = true; });
              document.getElementById('show-cdp-row').hidden = !Object.keys(cdpNames).length;
              applyCityLayer();
              draw();
            })
            .catch(function() {});
        }
        return Promise.all(manifest.files.map(function(fname) {
          return fetchJSON(geoDir + fname).then(function(part) { return shapesFromRecords(part.records); });
        }));
      })
      .then(function(parts) {
        shapesIndex = {};
        for (var i = 0; i < parts.length; i++) {
          var list = parts[i];
          for (var j = 0; j < list.length; j++) {
            var s = list[j];
            shapes.push(s);
            shapesIndex[s._id] = s;
            (shapesByCounty[s.county] = shapesByCounty[s.county] || []).push(s);
            if (s.city) (shapesByCity[s.city] = shapesByCity[s.city] || []).push(s);
          }
          parts[i] = null;
        }
        mapTotalsCache = null;
        if (demoYear === '2020') shapes.forEach(swapDemoValues);
        markAllBordersDirty();
        if (editor) editor.initialize(shapes);
      });
    return geometryReady;
  }

  function shapesFromRecords(recs) {
    var out = [];
    for (var j = 0; j < recs.length; j++) {
      {
        {
          {
            var g = recs[j];
            var b = g.bbox;
            var s = {
              paths: [null, null, null],
              rings: parseRings(g.d),
              fill: NODATA_FILL,
              precinct: g.precinct,
              county: g.county,
              city: g.city || '',
              dem: 0, rep: 0, other: 0, third: 0, totreg: g.totreg, pop: g.pop || 0, pop20: g.pop20 || 0, pop10: g.pop10 || 0, pop00: g.pop00 || 0, eth_white: g.eth_white || 0, eth_black: g.eth_black || 0, eth_hisp: g.eth_hisp || 0, eth_asian: g.eth_asian || 0, eth_native: g.eth_native || 0, eth_pacific: g.eth_pacific || 0, edu_total: g.edu_total || 0, age_total: g.age_total || 0, lang_total: g.lang_total || 0, eng_vw: g.eng_vw || 0, eng_lvw: g.eng_lvw || 0, lang_english: g.lang_english || 0, lang_spanish: g.lang_spanish || 0, lang_indo: g.lang_indo || 0, lang_asian: g.lang_asian || 0, lang_other: g.lang_other || 0, orig_total: g.orig_total || 0, orig_instate: g.orig_instate || 0, orig_outstate: g.orig_outstate || 0, orig_foreign: g.orig_foreign || 0, cit_total: g.cit_total || 0, cit_yes: g.cit_yes || 0, age_sum: g.age_sum || 0, age_avg: g.age_total > 0 ? g.age_sum / g.age_total : 0, age_u18: g.age_u18 || 0, age_18_29: g.age_18_29 || 0, age_30_44: g.age_30_44 || 0, age_45_64: g.age_45_64 || 0, age_65: g.age_65 || 0, edu_coll: g.edu_coll || 0, edu_noncoll: g.edu_noncoll || 0, edu_lths: g.edu_lths || 0, edu_hs: g.edu_hs || 0, edu_somecol: g.edu_somecol || 0, edu_bach: g.edu_bach || 0, edu_grad: g.edu_grad || 0, inc_total: g.inc_total || 0, inc_lt50k: g.inc_lt50k || 0, inc_50_100k: g.inc_50_100k || 0, inc_gt100k: g.inc_gt100k || 0, inc_lt30k: g.inc_lt30k || 0, inc_30_50k: g.inc_30_50k || 0, inc_50_75k: g.inc_50_75k || 0, inc_75_100k: g.inc_75_100k || 0, inc_100_200k: g.inc_100_200k || 0, inc_gt200k: g.inc_gt200k || 0, inc_med: g.inc_med || 0, inc_medw: g.inc_med > 0 ? g.inc_med * (g.inc_total || 0) : 0, inc_medhh: g.inc_med > 0 ? (g.inc_total || 0) : 0, vap: g.vap || 0, vap20: g.vap20 || 0, vap22: g.vap22 || 0, vap18: g.vap18 || 0, vap16: g.vap16 || 0, cvap: g.cvap || 0,
              margin: null,
              districtId: null,
              bbox: b,
              bboxArea: (b[2] - b[0]) * (b[3] - b[1]),
            };
            for (var sk = 0; sk < SHIFT_KEYS.length; sk++) s[SHIFT_KEYS[sk]] = 0;
            for (var dk = 0; dk < DEMO_SWAP_KEYS.length; dk++) s[DEMO_SWAP_KEYS[dk] + '_20'] = g[DEMO_SWAP_KEYS[dk] + '_20'] || 0;
            s.inc_medw_20 = g.inc_med_20 > 0 ? g.inc_med_20 * (g.inc_total_20 || 0) : 0;
            s.inc_medhh_20 = g.inc_med_20 > 0 ? (g.inc_total_20 || 0) : 0;
            for (var hk = 0; hk < HOUS_BASE.length; hk++) s[HOUS_BASE[hk]] = g[HOUS_BASE[hk]] || 0;
            s.hv_medw = g.hv_med > 0 ? g.hv_med * (g.own_occ || 0) : 0;
            s.hv_medhh = g.hv_med > 0 ? (g.own_occ || 0) : 0;
            s.hv_medw_20 = g.hv_med_20 > 0 ? g.hv_med_20 * (g.own_occ_20 || 0) : 0;
            s.hv_medhh_20 = g.hv_med_20 > 0 ? (g.own_occ_20 || 0) : 0;
            s.hv_med = g.hv_med || 0;
            s.yb_avg = g.yb_total > 0 ? g.yb_sum / g.yb_total : 0;
            s._id = g.county + '|' + g.precinct;
            out.push(s);
          }
        }
      }
    }
    return out;
  }

  var raceDataCache = {};
  var raceReadyKeys = {};
  var raceRecent = [];
  var RACE_CACHE_MAX = 4;

  function fetchRaceRecords(race) {
    if (raceDataCache[race.key]) return raceDataCache[race.key];
    var raceDir = race.manifest.replace(/manifest\.json$/, '');
    var p = fetchJSON(race.manifest)
      .then(function(manifest) {
        return Promise.all(manifest.files.map(function(fname) {
          return fetchJSON(raceDir + fname);
        }));
      })
      .then(function(parts) {
        var records = [];
        for (var i = 0; i < parts.length; i++) records = records.concat(parts[i].records);
        return records;
      });
    raceDataCache[race.key] = p;
    p.then(function() {
      raceReadyKeys[race.key] = true;
      raceRecent = raceRecent.filter(function(k) { return k !== race.key; });
      raceRecent.push(race.key);
      while (raceRecent.length > RACE_CACHE_MAX) {
        var old = raceRecent.shift();
        delete raceDataCache[old];
        delete raceReadyKeys[old];
      }
    }).catch(function() {});
    return p;
  }

  var lastRaceLoad = Promise.resolve();   // the promise of the latest loadRace (the screenshot waits for it after switching layers)
  function loadRace(race) {
    activeRace = race;
    applyRaceColors(race);
    loading.hidden = !!raceReadyKeys[race.key];
    loading.textContent = 'Loading ' + geoUnit(true) + '…';
    setLegendTitle(electionView === 'turnout' ? race.legend.replace(/margin$/, 'turnout') : race.legend);
    legendDemShort.textContent = race.demShort;
    legendRepShort.textContent = race.repShort;
    elDemName.textContent = race.demName;
    elRepName.textContent = race.repName;
    elOtherRow.hidden = !race.hasOther;
    elRestRow.hidden = !race.threeWay;   // a three-way race: its third column is the main third candidate, and "Other" is everyone else
    setOtherLabel(elOtherRow, race);
    setMarginLegend(race);
    placeholder.hidden = false;
    detail.hidden = true;
    hoverDetailKey = '';   // the next hover fills the panel again

    lastRaceLoad = loadGeometry().then(function() {
      return fetchRaceRecords(race);
    })
    .then(function(records) {
      var noDataCount = 0;
      var countyCounts = {};
      if (race.sparse) {
        var unitsToClear = editor ? editor.parents : shapes;
        for (var j = 0; j < unitsToClear.length; j++) {
          unitsToClear[j].dem = 0; unitsToClear[j].rep = 0; unitsToClear[j].other = 0; unitsToClear[j].third = 0; unitsToClear[j].margin = null; unitsToClear[j].lead = null;
        }
      }
      for (var i = 0; i < records.length; i++) {
        var r = records[i];
        var s = shapesIndex[r.county + '|' + r.precinct];
        if (!s) continue;
        s.dem = r.dem;
        s.rep = r.rep;
        s.other = r.other;
        s.third = r.third !== undefined ? r.third : r.other;   // data built before the split has no third: all of "other" is the third column
        setMargin(s);
        if (s.margin === null) noDataCount++;
        countyCounts[r.county] = (countyCounts[r.county] || 0) + 1;
      }
      countyAggCache = {};
      raceCoveredCounties = countyCounts;   // the counties that have results in this race
      if (race.sparse) markEnclosedUnits();

      var isBG = currentState.geo === 'blockgroup';
      document.getElementById('panel-sources').innerHTML =
        '<h3>Data sources</h3>' +
        '<h3 class="sources-sub">Maps</h3>' +
        __SOURCES__;

      resizeCanvas();
      computeFit();
      recomputeDistricts();
      loading.hidden = true;
    })
    .catch(function(err) {
      loading.textContent = 'Could not load ' + geoUnit(false) + ' data: ' + err.message;
    });
  }

  var DISTRICTS_STORAGE_KEY = 'civitas-districts-v2';
  var districtCount = 0;
  var activeDistrictId = null;
  var districtColorMode = 'by-district';
  var districtStats = {};
  var districtNames = {};
  var districtLocked = {};
  var editingDistrictId = null;
  var activeTool = 'cursor';
  var hasUnsavedChanges = false;

  // ============================================================================
  // Active district, tools and drafts
  // Tracks the active district and tool and read-only mode, and saves the unsaved draft.
  // ============================================================================
  function districtLabel(k) {
    return districtNames[k] || ('District ' + k);
  }

  var districtCountInput = document.getElementById('district-count-input');
  var districtList = document.getElementById('district-list');
  var districtModeByDistrictBtn = document.getElementById('district-mode-by-district');
  var districtModeByLeanBtn = document.getElementById('district-mode-by-lean');
  var mapNameInput = document.getElementById('map-name-input');
  var saveMapBtn = document.getElementById('nav-save-map');

  var toolButtons = {
    cursor: document.getElementById('tool-cursor'),
    paint: document.getElementById('tool-paint'),
    eraser: document.getElementById('tool-eraser'),
  };
  var brushSizeRow = document.getElementById('brush-size-row');
  var brushSizeInput = document.getElementById('brush-size');
  var brushSizeValue = document.getElementById('brush-size-value');
  brushSizeInput.addEventListener('input', function() {
    brushRadius = parseInt(brushSizeInput.value, 10) || 0;
    brushSizeValue.textContent = brushRadius > 0 ? brushRadius : 'Single';
    if (!brushActive()) setHoverShape(null);
    drawHoverOutline();
  });
  var readonlyBanner = document.getElementById('readonly-banner');
  var readonlyText = document.getElementById('readonly-text');
  function flashReadOnly() {
    readonlyBanner.classList.add('flash');
    setTimeout(function() { readonlyBanner.classList.remove('flash'); }, 700);
  }
  function setReadOnly(flag, name) {
    mapReadOnly = !!flag;
    readonlyBanner.hidden = !mapReadOnly;
    if (mapReadOnly) readonlyText.textContent = 'You are viewing “' + (name || 'a shared map') + '”, a map owned by someone else. You can look around but not edit it.';
    mapNameInput.readOnly = mapReadOnly;
    if (mapReadOnly) {
      editingDistrictId = null;
      setActiveTool('cursor');
    }
  }
  function setActiveTool(tool) {
    if (mapReadOnly && tool !== 'cursor') { flashReadOnly(); return; }
    activeTool = tool;
    Object.keys(toolButtons).forEach(function(t) { toolButtons[t].classList.toggle('active', t === tool); });
    brushSizeRow.hidden = tool !== 'paint' && tool !== 'eraser';
    if (!brushActive()) brushCursor = null;
    if (tool === 'cursor') setHoverShape(null); else drawHoverOutline();
  }
  Object.keys(toolButtons).forEach(function(t) {
    toolButtons[t].addEventListener('click', function() { setActiveTool(t); });
  });

  var saveDraftTimer = null;
  function saveDraft() {
    if (saveDraftTimer !== null) clearTimeout(saveDraftTimer);
    saveDraftTimer = setTimeout(saveDraftNow, 400);
  }
  function flushDraft() {
    if (saveDraftTimer === null) return;
    clearTimeout(saveDraftTimer);
    saveDraftNow();
  }
  window.addEventListener('pagehide', flushDraft);
  document.addEventListener('visibilitychange', function() { if (document.hidden) flushDraft(); });
  function unitList() { return editor ? editor.parents : shapes; }
  function legacyAssignments() {
    var result = {};
    unitList().forEach(function(p) { if (p.districtId !== null) result[p.county + '|' + p.precinct] = p.districtId; });
    return result;
  }
  function applyUnitAssignments(assignments, source) {
    var list = unitList();
    for (var i = 0; i < list.length; i++) {
      var u = list[i];
      var key = u.county + '|' + u.precinct;
      u.districtId = Object.prototype.hasOwnProperty.call(assignments, key) ? assignments[key] : null;
    }
    districtExtentVersion++;
    return editor ? editor.restore(source).then(trimImportedSplits) : Promise.resolve();
  }
  function saveDraftNow() {
    saveDraftTimer = null;
    if (currentMapId === null) return;
    var assignments = legacyAssignments();
    try {
      var draft = {
        state: currentState ? currentState.key : '__STATE_KEY__',
        count: districtCount,
        mode: districtColorMode,
        popBaseline: popBaseline,
        contigOk: Object.keys(contigOk),
        assignments: assignments,
        names: districtNames,
        locked: districtLocked,
        name: mapNameInput.value,
        dirty: hasUnsavedChanges,
      };
      if (importedBorders) draft.borders = importedBorders.raw;
      if (mapViewForSave()) draft.view = mapViewForSave();
      if (editor) Object.assign(draft, editor.exportState());
      CivStore.setItem(draftKey(currentMapId), JSON.stringify(draft));
    } catch (err) {}
  }
  mapNameInput.addEventListener('input', function() {
    if (!mapReadOnly) hasUnsavedChanges = true;   // a rename is a change too: leaving without saving would silently lose it
    saveDraft();
  });

  var districtPlaceholder = document.getElementById('district-placeholder');
  var districtDetail = document.getElementById('district-detail');
  var diName = document.getElementById('di-name');
  var diNameInput = document.getElementById('di-name-input');
  var diRenameBtn = document.getElementById('di-rename-btn');
  var diDemName = document.getElementById('di-dem-name');
  var diRepName = document.getElementById('di-rep-name');
  var diDem = document.getElementById('di-dem');
  var diDemPct = document.getElementById('di-dem-pct');
  var diRep = document.getElementById('di-rep');
  var diRepPct = document.getElementById('di-rep-pct');
  var diOtherRow = document.getElementById('di-other-row');
  var diOther = document.getElementById('di-other');
  var diOtherPct = document.getElementById('di-other-pct');
  var diRestRow = document.getElementById('di-rest-row'), diRest = document.getElementById('di-rest'), diRestPct = document.getElementById('di-rest-pct');
  var diMargin = document.getElementById('di-margin');

  var diDesc = document.getElementById('di-desc');

  var DIRECTION_BANDS = __DIRECTION_BANDS_JS__;   // base -> where "Northern" / "Eastern" ... begin, as fractions of the state's extent (a state module's DIRECTION_BANDS)
  var STATE_AREAS = __STATE_AREAS_JS__;   // base -> county -> [area, kind]; each state's table is in its module

  // ============================================================================
  // District descriptions
  // Describes each district in words (its counties, cities and direction) for the district info box.
  // ============================================================================
  function joinList(items) {
    return items.length < 2 ? items.join('') : items.slice(0, -1).join(', ') + ' and ' + items[items.length - 1];
  }

  var countyStatsCache = null;
  function countyStats(county) {
    if (!countyStatsCache || countyStatsCache.src !== shapesByCounty) countyStatsCache = { src: shapesByCounty, byName: {} };
    var hit = countyStatsCache.byName[county];
    if (hit !== undefined) return hit;
    var list = shapesByCounty[county] || [], st = { n: 0, sx: 0, sy: 0, sxx: 0, syy: 0 };
    for (var i = 0; i < list.length; i++) {
      var w = list[i].pop || 0, b = list[i].bbox;
      if (!(w > 0)) continue;
      var x = (b[0] + b[2]) / 2, y = (b[1] + b[3]) / 2;
      st.n += w; st.sx += w * x; st.sy += w * y; st.sxx += w * x * x; st.syy += w * y * y;
    }
    countyStatsCache.byName[county] = st;
    return st;
  }

  var cityStatsCache = null;
  function cityStats(city) {
    if (!cityStatsCache || cityStatsCache.src !== shapesByCity) cityStatsCache = { src: shapesByCity, byName: {} };
    var hit = cityStatsCache.byName[city];
    if (hit !== undefined) return hit;
    var list = shapesByCity[city] || [], st = { n: 0, sx: 0, sy: 0, sxx: 0, syy: 0 };
    for (var i = 0; i < list.length; i++) {
      var w = list[i].pop || 0, b = list[i].bbox;
      if (!(w > 0)) continue;
      var x = (b[0] + b[2]) / 2, y = (b[1] + b[3]) / 2;
      st.n += w; st.sx += w * x; st.sy += w * y; st.sxx += w * x * x; st.syy += w * y * y;
    }
    cityStatsCache.byName[city] = st;
    return st;
  }

  function directionIn(gp, names, kind) {
    var isCity = kind === 'city';
    var pops = isCity ? gp.city : gp.county, cxs = isCity ? gp.ccx : gp.cx, cys = isCity ? gp.ccy : gp.cy;
    var n = 0, sx = 0, sy = 0, sxx = 0, syy = 0, dn = 0, dx = 0, dy = 0;
    names.forEach(function(c) {
      var st = isCity ? cityStats(c) : countyStats(c);
      if (!st.n || !(pops[c] > 0)) return;
      n += st.n; sx += st.sx; sy += st.sy; sxx += st.sxx; syy += st.syy;
      dn += pops[c]; dx += cxs[c]; dy += cys[c];
    });
    if (!(n > 0 && dn > 0)) return '';
    var share = dn / n;
    if (share >= 0.6) return '';
    var mx = sx / n, my = sy / n, vx = sxx / n - mx * mx, vy = syy / n - my * my;
    if (!(vx > 0 && vy > 0)) return '';
    var zx = (dx / dn - mx) / Math.sqrt(vx), zy = (dy / dn - my) / Math.sqrt(vy);
    var ns = zy < -0.5 ? 'north' : zy > 0.5 ? 'south' : '';
    var ew = zx < -0.5 ? 'west' : zx > 0.5 ? 'east' : '';
    if (ns || ew) return ns + ew + 'ern';
    return share < 0.3 ? 'central' : '';
  }

  var NAMED_REGIONS = {
    CA: [{ name: 'Coachella Valley', min: 0.12, cities: ['Palm Springs', 'Cathedral City', 'Desert Hot Springs', 'Rancho Mirage',
      'Palm Desert', 'Indian Wells', 'La Quinta', 'Indio', 'Coachella'] }]
  };
  function headline(gp, total) {
    var AREAS = STATE_AREAS[currentState.base] || {}, isCA = currentState.base === 'CA';
    var groups = {}, countyOf = {}, areaKind = {};
    Object.keys(gp.county).forEach(function(c) {
      var a = AREAS[c];
      if (!a) return;
      var key = a[0] ? 'M|' + a[0] : 'C|' + c;   // a county in no metro or micro area is the only one named by county
      areaKind[key] = a[1];
      groups[key] = (groups[key] || 0) + gp.county[c];
      (countyOf[key] = countyOf[key] || {})[c] = gp.county[c];
    });
    var items = [];
    Object.keys(groups).forEach(function(key) {
      var label, parts = null, fallback = null, name = key.slice(2), within = Object.keys(countyOf[key]), kind = 'county';
      if (key.charAt(0) === 'C') label = name + ' County';
      else if (isCA && name === 'Los Angeles-Long Beach-Anaheim' && (countyOf[key].Orange || 0) / groups[key] >= 0.8) { label = 'Orange County'; within = ['Orange']; }
      else {
        var principal = name.split('-'), cityPop = {};
        Object.keys(gp.city).forEach(function(city) {
          var a = AREAS[gp.cityCounty[city]];
          if (a && a[0] === name) cityPop[city] = gp.city[city];
        });
        var ranked = Object.keys(cityPop).sort(function(x, y) { return cityPop[y] - cityPop[x]; });
        var share = function(city) { return cityPop[city] / groups[key]; };
        var bestPrincipal = ranked.filter(function(city) { return principal.indexOf(city) >= 0; })[0];
        var anchor = bestPrincipal !== undefined ? bestPrincipal : principal[0];
        var downtownCity = principal.filter(function(city) {
          return cityPop[city] !== undefined && gp.downtown && gp.downtown[city] && share(city) >= 0.05;
        }).sort(function(x, y) { return cityPop[y] - cityPop[x]; })[0];
        var regionHit = (NAMED_REGIONS[currentState.base] || []).filter(function(r) {
          var inRegion = 0;
          r.cities.forEach(function(c) { inRegion += cityPop[c] || 0; });
          var topOutside = 0;
          Object.keys(cityPop).forEach(function(c) { if (r.cities.indexOf(c) < 0 && cityPop[c] > topOutside) topOutside = cityPop[c]; });
          return inRegion / groups[key] >= r.min && inRegion >= topOutside;
        })[0];
        var metroTotal = 0;
        Object.keys(AREAS).forEach(function(c) { if (AREAS[c][0] === name) metroTotal += countyStats(c).n; });
        var coversMetro = metroTotal > 0 && groups[key] / metroTotal >= 0.6;
        var anchorTotal = cityStats(anchor).n;
        var holdsAnchor = anchorTotal > 0 && (cityPop[anchor] || 0) / anchorTotal >= 0.4;
        var metroLabel, metroDir = '';
        if (regionHit) {
          metroLabel = regionHit.name;
          metroDir = directionIn(gp, regionHit.cities, 'city');
        } else if (isCA && name === 'Riverside-San Bernardino-Ontario') {
          metroLabel = 'Inland Empire';
          metroDir = directionIn(gp, within, 'county');
        } else if (areaKind[key] !== 'm') metroLabel = principal[0];
        else if (principal.some(function(city) { return gp.downtown && gp.downtown[city]; })) {
          metroLabel = (gp.downtown[anchor] ? anchor : principal.filter(function(city) { return gp.downtown[city]; })[0]) + ' metro';
          metroDir = directionIn(gp, within, 'county');
        } else if (coversMetro || holdsAnchor) {
          // the district holds most of the metro, or most of its main city, even though the densest block group is elsewhere: not "suburbs"
          metroLabel = anchor + ' metro';
          metroDir = directionIn(gp, within, 'county');
        } else {
          metroLabel = anchor + ' suburbs';
          if (anchor === principal[0] && cityStats(anchor).n > 0) metroDir = directionIn(gp, within, 'county');
        }
        fallback = [metroDir ? metroDir + ' ' + metroLabel : metroLabel];
        if (downtownCity !== undefined) { label = downtownCity; within = [downtownCity]; kind = 'city'; }
        else {
        var principalLeads = bestPrincipal !== undefined && (share(bestPrincipal) >= 0.35 ||
          (bestPrincipal === ranked[0] && share(bestPrincipal) >= 0.25 && (ranked.length < 2 || share(ranked[0]) >= 1.5 * share(ranked[1]))));
        if (principalLeads) { label = bestPrincipal; within = [bestPrincipal]; kind = 'city'; }
        else if (ranked.length && share(ranked[0]) >= 0.5) { label = ranked[0]; within = [ranked[0]]; kind = 'city'; }
        else if (ranked.length > 1 && share(ranked[0]) + share(ranked[1]) >= 0.5 && share(ranked[1]) >= 0.15) { parts = [ranked[0], ranked[1]]; within = []; }
        else parts = fallback;
        }
      }
      if (!parts) {
        var dir = within.length ? directionIn(gp, within, kind) : '';
        parts = [dir ? dir + ' ' + label : label];
      }
      items.push({ parts: parts, pop: groups[key], fallback: fallback });
    });
    var picked = items.filter(function(it) { return it.pop / total >= 0.15; })
      .sort(function(a, b) { return b.pop - a.pop; });
    function names(list) { var n = 0; list.forEach(function(it) { n += it.parts.length; }); return n; }
    if (names(picked) > 2) {
      picked.forEach(function(it) { if (it.parts.length > 1 && it.fallback) it.parts = it.fallback; });
    }
    if (!picked.length || names(picked) > 2) return '';
    var named = 0;
    picked.forEach(function(it) { named += it.pop; });
    if (named / total < 0.5) return '';
    var text = [];
    picked.forEach(function(it) { text = text.concat(it.parts); });
    text[0] = text[0].charAt(0).toUpperCase() + text[0].slice(1);
    return joinList(text);
  }

  function countyHeadline(gp, total) {
    var top = null;
    Object.keys(gp.county).forEach(function(n) {
      if (n && (!top || gp.county[n] > gp.county[top])) top = n;
    });
    if (!top || gp.county[top] / total < 0.9) return '';
    var dir = directionIn(gp, [top], 'county');
    return (dir ? dir.charAt(0).toUpperCase() + dir.slice(1) + ' ' : '') + top + ' County';
  }

  var stateExtentCache = null;
  function stateExtent() {
    if (stateExtentCache && stateExtentCache.src === shapes) return stateExtentCache.box;
    var e = null;
    for (var i = 0; i < shapes.length; i++) {
      var b = shapes[i].bbox;
      if (!e) e = [b[0], b[1], b[2], b[3]];
      else { e[0] = Math.min(e[0], b[0]); e[1] = Math.min(e[1], b[1]); e[2] = Math.max(e[2], b[2]); e[3] = Math.max(e[3], b[3]); }
    }
    stateExtentCache = { src: shapes, box: e };
    return e;
  }

  function stateDirection(gp, total) {
    var e = stateExtent(), sx = 0, sy = 0;
    if (!e || !currentState) return '';
    Object.keys(gp.county).forEach(function(c) { sx += gp.cx[c]; sy += gp.cy[c]; });
    var w = e[2] - e[0], h = e[3] - e[1];
    if (!(w > 0 && h > 0)) return '';
    var fx = (sx / total - e[0]) / w, fy = (sy / total - e[1]) / h;
    var b = DIRECTION_BANDS[currentState.base] || { north: 1 / 3, south: 2 / 3, west: 0.33, east: 0.67 };
    var word = fy < b.north ? 'Northern' : fy > b.south ? 'Southern' : fx > b.east ? 'Eastern' : fx < b.west ? 'Western' : 'Central';
    return word + ' ' + currentState.label;
  }

  function describeDistrict(d) {
    var gp = d.geoPop, total = d.pop;
    if (!gp || !(total > 0)) return [];
    if (currentState && STATE_AREAS[currentState.base]) {
      var head = headline(gp, total) || countyHeadline(gp, total) || stateDirection(gp, total);
      if (head) return [head];
    }
    var cities = Object.keys(gp.city).filter(Boolean).map(function(n) { return { name: n, share: gp.city[n] / total }; })
      .sort(function(a, b) { return b.share - a.share; });
    if (cities.length && cities[0].share >= 0.4) {
      var cd = directionIn(gp, [cities[0].name], 'city');
      return [(cd ? cd.charAt(0).toUpperCase() + cd.slice(1) + ' ' : '') + cities[0].name];
    }
    if (cities.length > 1 && cities[0].share + cities[1].share >= 0.5 && cities[1].share >= 0.15) return [cities[0].name + ' and ' + cities[1].name];
    var counties = Object.keys(gp.county).filter(Boolean).map(function(n) { return { name: n, share: gp.county[n] / total }; })
      .sort(function(a, b) { return b.share - a.share; });
    var shown = counties.filter(function(c) { return c.share >= 0.1; }).slice(0, 3);
    if (!shown.length) { var dir = stateDirection(gp, total); return dir ? [dir] : []; }
    if (shown.length === 1) return [shown[0].name + ' County'];
    return ['Parts of ' + joinList(shown.map(function(c) { return c.name; })) + ' counties'];
  }

  function renderDistrictDescription(d) {
    var lines = describeDistrict(d);
    while (diDesc.firstChild) diDesc.removeChild(diDesc.firstChild);
    lines.forEach(function(t) {
      var row = document.createElement('div');
      row.textContent = t;
      diDesc.appendChild(row);
    });
    diDesc.hidden = !lines.length;
  }

  function updateDistrictInfo() {
    var infoId = infoDistrictId();
    shownInfoDistrictId = infoId;
    updateDemoBubbles();
    diNameInput.hidden = true;
    diName.hidden = false;
    if (infoId === null || !activeRace) {
      districtPlaceholder.hidden = false;
      districtDetail.hidden = true;
      return;
    }
    var d = districtStats[infoId] || zeroStats();
    districtPlaceholder.hidden = true;
    districtDetail.hidden = false;
    diRenameBtn.hidden = infoId !== activeDistrictId;
    diName.textContent = districtLabel(infoId);
    renderDistrictDescription(d);
    diDemName.textContent = activeRace.demName;
    diRepName.textContent = activeRace.repName;
    diOtherRow.hidden = !activeRace.hasOther;
    diRestRow.hidden = !activeRace.threeWay;
    setOtherLabel(diOtherRow, activeRace);
    diDem.textContent = d.dem.toLocaleString();
    diRep.textContent = d.rep.toLocaleString();
    var third3 = activeRace.threeWay ? Math.min(d.third || 0, d.other) : d.other;   // the third column's own votes
    diOther.textContent = third3.toLocaleString();
    diRest.textContent = (d.other - third3).toLocaleString();
    var totalAll = d.dem + d.rep + d.other;
    if (totalAll > 0) {
      diDemPct.textContent = '(' + (d.dem / totalAll * 100).toFixed(1) + '%)';
      diRepPct.textContent = '(' + (d.rep / totalAll * 100).toFixed(1) + '%)';
      diOtherPct.textContent = '(' + (third3 / totalAll * 100).toFixed(1) + '%)';
      diRestPct.textContent = '(' + ((d.other - third3) / totalAll * 100).toFixed(1) + '%)';
    } else {
      diRestPct.textContent = '';
      diDemPct.textContent = '';
      diRepPct.textContent = '';
      diOtherPct.textContent = '';
    }
    if (d.margin === null) {
      diMargin.textContent = 'no data';
      diMargin.className = 'n';
    } else {
      var who = leaderName(d, activeRace);
      diMargin.textContent = who + ' +' + Math.abs(d.margin * 100).toFixed(1) + ' pts';
      diMargin.className = 'n ' + (d.lead === 'x' ? 'other-text' : d.margin > 0 ? 'dem-text' : d.margin < 0 ? 'rep-text' : '');
      diMargin.style.color = d.lead === 'x' ? (activeRace.threeWay ? (activeRace.otherColor || OTHER_HEX) : OTHER_HEX) : '';
    }
    var dtv = turnoutOf(d);
    document.getElementById('di-turnout').textContent = dtv === null ? 'no data' : (dtv * 100).toFixed(1) + '%';
    updateShiftRows('di', d);
    fillPopRow('di', d, currentState.geo === 'blockgroup');
    fitName(diDemName);
    fitName(diRepName);
  }

  var diRenameCancelled = false;

  function commitRenameActiveDistrict() {
    if (diRenameCancelled) { diRenameCancelled = false; return; }
    if (activeDistrictId === null) { diNameInput.hidden = true; diName.hidden = false; return; }
    var k = activeDistrictId;
    var v = diNameInput.value.trim();
    if (editor) editor.begin('Rename district');
    if (v && v !== 'District ' + k) districtNames[k] = v; else delete districtNames[k];
    hasUnsavedChanges = true;
    if (editor) editor.finish();
    saveDraft();
    updateDistrictInfo();
    renderDistrictList();
  }

  diRenameBtn.addEventListener('click', function() {
    if (activeDistrictId === null) return;
    if (mapReadOnly) { flashReadOnly(); return; }
    diNameInput.value = districtLabel(activeDistrictId);
    diName.hidden = true;
    diNameInput.hidden = false;
    diNameInput.focus();
    diNameInput.select();
  });
  diNameInput.addEventListener('keydown', function(e) {
    if (e.key === 'Enter') commitRenameActiveDistrict();
    else if (e.key === 'Escape') {
      diRenameCancelled = true;
      diNameInput.hidden = true;
      diName.hidden = false;
    }
  });
  diNameInput.addEventListener('blur', commitRenameActiveDistrict);

  // ============================================================================
  // District statistics
  // Recolors shapes and recomputes each district's totals, deviation and list entry.
  // ============================================================================
  function districtColor(k) {
    var hue = (k * 137.508) % 360;
    return 'hsl(' + hue.toFixed(1) + ', 68%, 55%)';
  }

  var showCountyResults = false, showCityResults = false;
  var groupPopScale = { lo: 0, hi: 0 };   // colour scale of the absolute demographic layers over counties / cities
  function groupModeOn() { return showCountyResults || showCityResults; }
  function groupKeyFor(s) { return showCityResults && cityShown(s.city) ? 'city|' + s.city : showCountyResults ? 'county|' + s.county : null; }
  function groupStatsFor(s) {
    if (showCityResults && cityShown(s.city)) return countyAggregate(s.city, 'city');
    if (showCountyResults) return countyAggregate(s.county);
    return null;
  }
  function computeGroupPopScale() {
    groupPopScale = { lo: 0, hi: 0 };
    if (!groupModeOn() || layerMode !== 'population') return;
    var L = popLayerFor(popKey);
    if (L.pct || L.cat) { groupPopScale = { lo: 0, hi: 100 }; return; }   // the same 0-100 scale as for a district
    if (L.tabula) return;
    if (L.median) { groupPopScale = { lo: 30000, mid: 100000, hi: 200000 }; return; }
    var seen = {}, lo = Infinity, hi = -Infinity, sum = 0, n = 0;
    for (var i = 0; i < shapes.length; i++) {
      var key = groupKeyFor(shapes[i]);
      if (!key || seen[key]) continue;
      seen[key] = true;
      var a = groupStatsFor(shapes[i]), v = layerValue(a, popKey) || 0;
      if (!(a.count > 0)) continue;
      if (v < lo) lo = v;
      if (v > hi) hi = v;
      sum += v;
      n++;
    }
    if (!n) return;
    groupPopScale = L.density ? { lo: lo, mid: sum / n, hi: hi } : L.chg ? { lo: Math.min(0, lo), hi: Math.max(0, hi) } : { lo: lo, hi: hi };
  }
  function groupFill(a) {
    var saved = districtPopScale;
    districtPopScale = groupPopScale;   // districtLayerFill colours a set of totals; only the scale differs
    var f = districtLayerFill(a);
    districtPopScale = saved;
    return f;
  }
  var cityFillByName = {};
  function unitInCityArea(s) {
    if (s._inCityArea !== undefined) return s._inCityArea;
    var b = s.bbox, cx = (b[0] + b[2]) / 2, cy = (b[1] + b[3]) / 2, hit = false;
    for (var cn in cityPathByName) {
      var cb = cityBoxByName[cn];
      if (!cb || cx < cb[0] || cx > cb[2] || cy < cb[1] || cy > cb[3]) continue;
      if (cityContains(cn, cx, cy)) { hit = true; break; }
    }
    s._inCityArea = hit;
    return hit;
  }
  function refreshGroupColors() {
    cityFillByName = {};
    computeGroupPopScale();
    for (var i = 0; i < shapes.length; i++) recolorShape(shapes[i]);
    draw();
  }

  function recolorShape(s) {
    if (s.districtId === null && groupModeOn()) {
      var ga = groupStatsFor(s);
      if (ga) {
        var gf = groupFill(ga);
        if (showCityResults && cityShown(s.city)) {
          cityFillByName[s.city] = gf;
          if (cityPathByName[s.city]) {
            s.fill = showCountyResults ? groupFill(countyAggregate(s.county)) : layerFill(s);
            return;
          }
        }
        s.fill = gf;
        return;
      }
    }
    if (s.districtId === null || isDimmed(s) || showsUnit(s)) {
      s.fill = layerFill(s);
      return;
    }
    var d = districtStats[s.districtId];
    if (districtColorMode === 'by-lean' && d) {
      s.fill = districtLayerFill(d);
    } else {
      s.fill = districtColor(s.districtId);
    }
  }

  var districtIdealEl = document.getElementById('district-ideal');
  var idealPopulation = 0;
  var idealPops = {};
  var popBaseline = 'pop20';
  var POP_BASELINE_LABELS = { pop: '2024 ACS', pop20: '2020 Census' };
  var popBaselineSelect = document.getElementById('pop-baseline-select');
  function setPopBaseline(v) {
    popBaseline = v === 'pop20' ? 'pop20' : 'pop';
    popBaselineSelect.value = popBaseline;
  }
  var mapTotals = { pop20: 0 };
  function formatDeviation(pop) {
    var dev = Math.round(pop - idealPopulation);
    return (dev < 0 ? '−' : '+') + Math.abs(dev).toLocaleString();
  }
  function formatDeviationPct(pop) {
    var pct = (pop - idealPopulation) / idealPopulation * 100;
    var absPct = Math.abs(pct);
    return (pct < 0 ? '−' : '+') + absPct.toFixed(absPct < 10 ? 2 : 1) + '%';
  }
  function updateIdealPopulation() {
    var totals = mapTotalsCache;
    if (!totals) {
      totals = { pop: 0, pop20: 0, pop10: 0, pop00: 0 };
      ETH_SUM_KEYS.forEach(function(k) { totals[k] = 0; });
      EDU_KEYS.forEach(function(k) { totals[k] = 0; });
      AGE_KEYS.forEach(function(k) { totals[k] = 0; });
      ORIGIN_KEYS.forEach(function(k) { totals[k] = 0; });
      LANG_KEYS.forEach(function(k) { totals[k] = 0; });
      INC_KEYS.forEach(function(k) { totals[k] = 0; });
      HOUS_KEYS.forEach(function(k) { totals[k] = 0; });
      POP_MORE_KEYS.forEach(function(k) { totals[k] = 0; });
      var totalKeys = Object.keys(totals);
      for (var i = 0; i < shapes.length; i++) {
        for (var t = 0; t < totalKeys.length; t++) totals[totalKeys[t]] += shapes[i][totalKeys[t]];
      }
      totals.km2 = 0;
      for (var ka = 0; ka < shapes.length; ka++) totals.km2 += shapeKm2(shapes[ka]);
      setIncomeMedian(totals);
      if (shapes.length) mapTotalsCache = totals;
    }
    mapTotals = totals;
    var total = totals.pop;
    Object.keys(totals).forEach(function(k) { idealPops[k] = districtCount > 0 ? totals[k] / districtCount : 0; });
    idealPopulation = idealPops[popBaseline] || 0;
    if (districtCount > 0 && total > 0) {
      districtIdealEl.textContent = Math.round(idealPopulation).toLocaleString() + ' people per district (' + POP_BASELINE_LABELS[popBaseline] + ')';
      districtIdealEl.hidden = false;
    } else {
      districtIdealEl.hidden = true;
    }
  }

  function zeroStats() {
    var z = { dem: 0, rep: 0, other: 0, third: 0, pop: 0, pop20: 0, pop10: 0, pop00: 0, inc_med: 0, km2: 0, margin: null, count: 0 };
    ETH_SUM_KEYS.forEach(function(k) { z[k] = 0; });
    EDU_KEYS.forEach(function(k) { z[k] = 0; });
    AGE_KEYS.forEach(function(k) { z[k] = 0; });
    ORIGIN_KEYS.forEach(function(k) { z[k] = 0; });
    LANG_KEYS.forEach(function(k) { z[k] = 0; });
    INC_KEYS.forEach(function(k) { z[k] = 0; });
    HOUS_KEYS.forEach(function(k) { z[k] = 0; });
    POP_MORE_KEYS.forEach(function(k) { z[k] = 0; });
    SHIFT_KEYS.forEach(function(k) { z[k] = 0; });
    return z;
  }

  var cityHomeCache = null;
  function cityHomeCounty(city) {
    if (!cityHomeCache || cityHomeCache.src !== shapesByCity) cityHomeCache = { src: shapesByCity, byName: {} };
    var hit = cityHomeCache.byName[city];
    if (hit !== undefined) return hit;
    var list = shapesByCity[city] || [], pops = {}, best = '', bestPop = -1;
    for (var i = 0; i < list.length; i++) pops[list[i].county] = (pops[list[i].county] || 0) + (list[i].pop || 0);
    Object.keys(pops).forEach(function(c) { if (pops[c] > bestPop) { bestPop = pops[c]; best = c; } });
    cityHomeCache.byName[city] = best;
    return best;
  }
  var downtownCache = null;
  function downtownOf(city) {
    if (!downtownCache || downtownCache.src !== shapesByCity) downtownCache = { src: shapesByCity, byName: {} };
    var hit = downtownCache.byName[city];
    if (hit !== undefined) return hit;
    var list = shapesByCity[city] || [], best = null, bestDens = 0;
    for (var i = 0; i < list.length; i++) {
      var p = list[i].pop || 0;
      if (p < 300) continue;
      var km2 = shapeKm2(list[i]);
      if (!(km2 > 0)) continue;
      if (p / km2 > bestDens) { bestDens = p / km2; best = list[i]; }
    }
    downtownCache.byName[city] = best;
    return best;
  }

  // fromStroke: called after a plain paint stroke. Then only the districts the stroke touched (marked dirty) are summed
  // again and only their shapes recoloured; the others keep their totals. Everything else (a race, the district count,
  // an import, the block editor...) sums every district.
  function recomputeDistricts(fromStroke) {
    districtExtentVersion++;   // assignments may have changed: the cached district boxes are worked out again on the next draw
    if (editor) editor.sync();
    updateIdealPopulation();
    var only = null;
    if (fromStroke === true && !allBordersDirty && Object.keys(districtStats).length === districtCount) {
      for (var dk in dirtyDistricts) {
        if (dk >= 1 && dk <= districtCount) (only || (only = {}))[dk] = true;
      }
    }
    if (only) {
      for (var ok in only) districtStats[ok] = zeroStats();
    } else {
      districtStats = {};
      for (var k = 1; k <= districtCount; k++) districtStats[k] = zeroStats();
    }
    for (var i = 0; i < shapes.length; i++) {
      var s = shapes[i];
      if (s.districtId === null || (only && !only[s.districtId])) continue;
      var d = districtStats[s.districtId];
      if (!d) { markDistrictDirty(s.districtId); s.districtId = null; continue; }
      d.dem += s.dem;
      d.rep += s.rep;
      d.other += s.other;
      d.third += s.third || 0;
      d.pop += s.pop;
      if (s.pop > 0) {
        var gp = d.geoPop || (d.geoPop = { county: {}, city: {}, cityCounty: {}, downtown: {}, cx: {}, cy: {}, ccx: {}, ccy: {} });
        gp.county[s.county] = (gp.county[s.county] || 0) + s.pop;
        var gb = s.bbox;
        gp.cx[s.county] = (gp.cx[s.county] || 0) + s.pop * (gb[0] + gb[2]) / 2;
        gp.cy[s.county] = (gp.cy[s.county] || 0) + s.pop * (gb[1] + gb[3]) / 2;
        if (s.city) {
          gp.city[s.city] = (gp.city[s.city] || 0) + s.pop;
          if (!gp.cityCounty[s.city]) gp.cityCounty[s.city] = cityHomeCounty(s.city) || s.county;
          if (downtownOf(s.city) === s) gp.downtown[s.city] = true;
          gp.ccx[s.city] = (gp.ccx[s.city] || 0) + s.pop * (gb[0] + gb[2]) / 2;
          gp.ccy[s.city] = (gp.ccy[s.city] || 0) + s.pop * (gb[1] + gb[3]) / 2;
        }
      }
      d.pop20 += s.pop20;
      d.pop10 += s.pop10;
      d.pop00 += s.pop00;
      d.km2 += shapeKm2(s);
      for (var q = 0; q < ETH_SUM_KEYS.length; q++) d[ETH_SUM_KEYS[q]] += s[ETH_SUM_KEYS[q]];
      for (var eq = 0; eq < EDU_KEYS.length; eq++) d[EDU_KEYS[eq]] += s[EDU_KEYS[eq]];
      for (var aq = 0; aq < AGE_KEYS.length; aq++) d[AGE_KEYS[aq]] += s[AGE_KEYS[aq]];
      for (var oq = 0; oq < ORIGIN_KEYS.length; oq++) d[ORIGIN_KEYS[oq]] += s[ORIGIN_KEYS[oq]];
      for (var lq = 0; lq < LANG_KEYS.length; lq++) d[LANG_KEYS[lq]] += s[LANG_KEYS[lq]];
      for (var iq = 0; iq < INC_KEYS.length; iq++) d[INC_KEYS[iq]] += s[INC_KEYS[iq]];
      for (var hq = 0; hq < HOUS_KEYS.length; hq++) d[HOUS_KEYS[hq]] += s[HOUS_KEYS[hq]];
      for (var vq = 0; vq < POP_MORE_KEYS.length; vq++) d[POP_MORE_KEYS[vq]] += s[POP_MORE_KEYS[vq]];
      for (var shq = 0; shq < SHIFT_KEYS.length; shq++) d[SHIFT_KEYS[shq]] += s[SHIFT_KEYS[shq]];
      d.count++;
    }
    for (var k = 1; k <= districtCount; k++) {
      if (only && !only[k]) continue;
      var d = districtStats[k];
      setMargin(d);
      setIncomeMedian(d);
    }
    var scaleBefore = JSON.stringify(districtPopScale);
    computeDistrictPopScale();
    computeGroupPopScale();
    syncLayerUI();
    if (detailShape) showDetail(detailShape);
    // A district's colour can depend on the scale over all districts: if that moved, every shape is recoloured.
    var recolorOnly = only && JSON.stringify(districtPopScale) === scaleBefore ? only : null;
    for (var i = 0; i < shapes.length; i++) {
      if (recolorOnly && !(shapes[i].districtId !== null && recolorOnly[shapes[i].districtId])) continue;
      recolorShape(shapes[i]);
    }
    computeDistrictBorders();
    draw();
    renderDistrictList();
    updateDistrictInfo();
    saveDraft();
  }

  function renderDistrictList() {
    districtList.innerHTML = '';
    var unselectedPop = 0, unselectedCount = 0;
    for (var ui = 0; ui < shapes.length; ui++) {
      if (shapes[ui].districtId === null) { unselectedPop += shapes[ui].pop || 0; unselectedCount++; }
    }
    var unselRow = document.createElement('div');
    unselRow.className = 'district-box unselected-row';
    unselRow.style.cursor = 'default';
    var unselSwatch = document.createElement('span');
    unselSwatch.className = 'district-swatch';
    unselSwatch.style.background = 'transparent';
    unselSwatch.style.border = '1px dashed rgba(255, 255, 255, 0.5)';
    var unselName = document.createElement('span');
    unselName.className = 'district-name';
    unselName.textContent = 'Unselected';
    var unselBadge = document.createElement('span');
    unselBadge.className = 'district-count-badge';
    unselBadge.textContent = unselectedPop.toLocaleString();
    unselBadge.title = 'Population not in any district (' + unselectedCount.toLocaleString() + ' unassigned)';
    unselRow.appendChild(unselSwatch);
    unselRow.appendChild(unselName);
    unselRow.appendChild(unselBadge);
    var allLocked = districtCount > 0;
    for (var lk = 1; lk <= districtCount; lk++) if (!districtLocked[lk]) { allLocked = false; break; }
    var lockAllBtn = document.createElement('button');
    lockAllBtn.type = 'button';
    lockAllBtn.className = 'district-lock-btn' + (allLocked ? ' locked' : '');
    lockAllBtn.title = allLocked ? 'Unlock every district' : 'Lock every district';
    lockAllBtn.innerHTML = '<svg viewBox="0 0 20 20" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="9" width="10" height="8" rx="1.5"></rect><path d="M7 9 V6 a3 3 0 0 1 6 0 V9"></path></svg>';
    lockAllBtn.addEventListener('click', function(e) {
      e.stopPropagation();
      if (mapReadOnly) { flashReadOnly(); return; }
      if (editor) editor.begin(allLocked ? 'Unlock every district' : 'Lock every district');
      for (var li = 1; li <= districtCount; li++) districtLocked[li] = !allLocked;
      if (editor) editor.finish();
      hasUnsavedChanges = true;
      saveDraft();
      renderDistrictList();
    });
    unselRow.appendChild(lockAllBtn);
    districtList.appendChild(unselRow);
    for (var k = 1; k <= districtCount; k++) {
      (function(k) {
        var stats = districtStats[k] || { count: 0, pop: 0, margin: null };
        var btn = document.createElement('button');
        btn.className = 'district-box' + (k === activeDistrictId ? ' active' : '');
        btn.type = 'button';
        var swatch = document.createElement('span');
        swatch.className = 'district-swatch';
        swatch.style.background = districtColorMode === 'by-lean' ? districtLayerFill(stats) : districtColor(k);
        swatch.addEventListener('click', function(e) { e.stopPropagation(); });
        swatch.addEventListener('dblclick', function(e) {
          e.stopPropagation();
          if (mapReadOnly) { flashReadOnly(); return; }
          editingDistrictId = k;
          renderDistrictList();
        });
        btn.appendChild(swatch);

        if (editingDistrictId === k) {
          var nameInput = document.createElement('input');
          nameInput.type = 'text';
          nameInput.className = 'district-name-input';
          nameInput.maxLength = 40;
          nameInput.value = districtLabel(k);
          nameInput.addEventListener('click', function(e) { e.stopPropagation(); });
          var renameCancelled = false;
          var commitRename = function() {
            if (renameCancelled) { renameCancelled = false; return; }
            var v = nameInput.value.trim();
            if (editor) editor.begin('Rename district');
            if (v && v !== 'District ' + k) districtNames[k] = v; else delete districtNames[k];
            editingDistrictId = null;
            hasUnsavedChanges = true;
            if (editor) editor.finish();
            saveDraft();
            renderDistrictList();
          };
          nameInput.addEventListener('keydown', function(e) {
            if (e.key === 'Enter') commitRename();
            else if (e.key === 'Escape') { renameCancelled = true; editingDistrictId = null; renderDistrictList(); }
          });
          nameInput.addEventListener('blur', commitRename);
          btn.appendChild(nameInput);
        } else {
          var nameEl = document.createElement('span');
          nameEl.className = 'district-name';
          nameEl.textContent = districtLabel(k);
          btn.appendChild(nameEl);
        }

        var badge = document.createElement('span');
        badge.className = 'district-count-badge';
        if (idealPopulation > 0) {
          badge.textContent = formatDeviation(stats[popBaseline] || 0);
          badge.title = 'Population deviation from the ' + Math.round(idealPopulation).toLocaleString() + ' ideal';
          var pctBadge = document.createElement('span');
          pctBadge.className = 'district-pct-badge';
          pctBadge.textContent = formatDeviationPct(stats[popBaseline] || 0);
          pctBadge.title = badge.title;
          btn.appendChild(badge);
          btn.appendChild(pctBadge);
        } else {
          badge.textContent = (stats.pop || 0).toLocaleString();
          badge.title = 'Population';
          btn.appendChild(badge);
        }

        var lockBtn = document.createElement('button');
        lockBtn.type = 'button';
        lockBtn.className = 'district-lock-btn' + (districtLocked[k] ? ' locked' : '');
        lockBtn.title = districtLocked[k] ? 'Unlock district' : 'Lock district';
        lockBtn.innerHTML = '<svg viewBox="0 0 20 20" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="9" width="10" height="8" rx="1.5"></rect><path d="M7 9 V6 a3 3 0 0 1 6 0 V9"></path></svg>';
        lockBtn.addEventListener('click', function(e) {
          e.stopPropagation();
          if (mapReadOnly) { flashReadOnly(); return; }
          if (editor) editor.begin('Change district lock');
          districtLocked[k] = !districtLocked[k];
          if (editor) editor.finish();
          hasUnsavedChanges = true;
          saveDraft();
          renderDistrictList();
        });
        btn.appendChild(lockBtn);

        btn.addEventListener('click', function() {
          if (editingDistrictId === k) return;
          activeDistrictId = (activeDistrictId === k) ? null : k;
          if (activeDistrictId !== null) setActiveTool('paint');
          if (highlightDistrict || showUnitsInDistrict) refreshHighlight();
          renderDistrictList();
          updateDistrictInfo();
        });
        districtList.appendChild(btn);
        if (editingDistrictId === k) { nameInput.focus(); nameInput.select(); }
      })(k);
    }
    fitDistrictSidebar();
  }

  function setDistrictCount(n) {
    n = Math.max(0, Math.min(1000, n | 0));
    if (mapReadOnly) { districtCountInput.value = districtCount; flashReadOnly(); return; }
    if (n === districtCount) return;
    if (editor) editor.begin('Change district count');
    if (n < districtCount) {
      var countUnits = editor ? editor.parents : shapes;
      for (var i = 0; i < countUnits.length; i++) {
        if (countUnits[i].districtId !== null && countUnits[i].districtId > n) {
          markDistrictDirty(countUnits[i].districtId);
          countUnits[i].districtId = null;
        }
      }
      if (editor) editor.reduceCount(n);
      if (activeDistrictId !== null && activeDistrictId > n) activeDistrictId = null;
    }
    districtCount = n;
    districtCountInput.value = n;
    hasUnsavedChanges = true;
    if (editor) editor.finish();
    recomputeDistricts();
  }

  function setDistrictColorMode(mode) {
    if (editor) editor.begin('Change district display');
    districtColorMode = mode;
    districtModeByDistrictBtn.classList.toggle('active', mode === 'by-district');
    districtModeByLeanBtn.classList.toggle('active', mode === 'by-lean');
    if (!mapReadOnly) hasUnsavedChanges = true;
    if (editor) editor.finish();
    recomputeDistricts();
  }

  districtCountInput.addEventListener('change', function() {
    setDistrictCount(parseInt(districtCountInput.value, 10) || 0);
  });
  document.getElementById('district-count-minus').addEventListener('click', function() {
    setDistrictCount(districtCount - 1);
  });
  document.getElementById('district-count-plus').addEventListener('click', function() {
    setDistrictCount(districtCount + 1);
  });
  districtModeByDistrictBtn.addEventListener('click', function() { setDistrictColorMode('by-district'); });
  districtModeByLeanBtn.addEventListener('click', function() { setDistrictColorMode('by-lean'); });

  // ============================================================================
  // Saving and opening maps
  // Saves, opens and shares maps and restores them from saved data.
  // ============================================================================
  function readSavedMaps() {
    try {
      var raw = CivStore.getItem(DISTRICTS_STORAGE_KEY);
      return raw ? JSON.parse(raw) : {};
    } catch (err) {
      return {};
    }
  }

  function writeSavedMaps(all) {
    CivStore.setItem(DISTRICTS_STORAGE_KEY, JSON.stringify(all));
  }

  function flashNameInputError() {
    mapNameInput.focus();
    mapNameInput.classList.add('input-error');
    setTimeout(function() { mapNameInput.classList.remove('input-error'); }, 1200);
  }

  function flashSaveButton() {
    var original = saveMapBtn.textContent;
    saveMapBtn.textContent = 'Saved';
    setTimeout(function() { saveMapBtn.textContent = original; }, 1500);
  }

  function saveCopyOfSharedMap() {
    var baseName = mapNameInput.value.trim() || 'Shared map';
    var all = readSavedMaps();
    var name = baseName + ' (copy)';
    for (var n = 2; all[name]; n++) name = baseName + ' (copy ' + n + ')';
    currentSid = null;
    currentMapId = allocateMapId();
    location.hash = 'draft=' + currentMapId;
    setReadOnly(false);
    mapNameInput.value = name;
    hasUnsavedChanges = true;
    return saveCurrentMap();
  }

  function saveCurrentMap() {
    if (mapReadOnly) return saveCopyOfSharedMap();
    var name = mapNameInput.value.trim();
    if (!name) { flashNameInputError(); return false; }
    var assignments = legacyAssignments();
    if (currentMapId === null) {
      currentMapId = allocateMapId();
      location.hash = currentSid ? 'map=' + currentSid : 'draft=' + currentMapId;
    }
    var all = readSavedMaps();
    if (currentSid) {
      Object.keys(all).forEach(function(n) { if (all[n].sid === currentSid && n !== name) delete all[n]; });
    }
    // Renaming a map must not leave the old copy behind (it would double the storage the map takes).
    Object.keys(all).forEach(function(n) { if (n !== name && all[n].id === currentMapId && currentMapId !== null) delete all[n]; });
    all[name] = {
      id: currentMapId,
      sid: currentSid || undefined,
      updated: Date.now(),
      state: currentState ? currentState.key : '__STATE_KEY__',
      count: districtCount,
      mode: districtColorMode,
      popBaseline: popBaseline,
      contigOk: Object.keys(contigOk),
      assignments: assignments,
      names: districtNames,
      locked: districtLocked,
    };
    if (importedBorders) all[name].borders = importedBorders.raw;
    if (mapViewForSave()) all[name].view = mapViewForSave(); else delete all[name].view;
    if (editor) Object.assign(all[name], editor.exportState());
    try {
      try {
        writeSavedMaps(all);
      } catch (full) {
        // The browser's storage is full (every opened or uploaded map leaves an autosaved draft of 2-3 MB behind): clear the
        // drafts nothing needs any more and try once more.
        pruneStaleDrafts(all);
        writeSavedMaps(all);
      }
      renderHomeSavedList();
      hasUnsavedChanges = false;
      saveDraft();
      flashSaveButton();
      return true;
    } catch (err) {
      alert('This map could not be saved because the app\'s storage is full. Delete saved maps you no longer need from the home list and try again.');
      return false;
    }
  }

  // Removes autosaved drafts that are not needed: those of maps that were never saved and are not open, and those of saved
  // maps with no unsaved changes (their saved copy holds the same thing).
  function pruneStaleDrafts(saved) {
    var savedIds = {};
    Object.keys(saved).forEach(function(n) { if (saved[n] && saved[n].id !== undefined) savedIds[saved[n].id] = true; });
    var keys = [];
    for (var i = 0; i < CivStore.length; i++) keys.push(CivStore.key(i));
    keys.forEach(function(k) {
      if (k.indexOf('civitas-draft-') !== 0) return;
      var id = k.slice('civitas-draft-'.length);
      if (String(currentMapId) === id) return;
      var raw = null;
      try { raw = CivStore.getItem(k); } catch (err) {}
      var dirty = raw !== null && raw.indexOf('"dirty":true') >= 0;
      if (!savedIds[id] || !dirty) { try { CivStore.removeItem(k); } catch (err) {} }
    });
  }

  saveMapBtn.addEventListener('click', saveCurrentMap);

  function partyClassFor(race) {
    return race.winner === 'dem' ? 'party-dem' : (race.winner === 'rep' ? 'party-rep' : 'party-none');
  }

  function resetGeography() {
    districtSidebarW = DISTRICT_SIDEBAR_MIN_W;
    if (editor) editor.initialize([]);
    shapes = [];
    adjCache = null;
    setHoverShape(null);
    shapesIndex = null;
    geoProj = null;
    tileCache = {};
    tileQueue = [];
    basemapDrawn = [];
    shapesByCounty = {};
    shapesByCity = {};
    mapTotalsCache = null;
    districtGeomCache = {};
    markAllBordersDirty();
    geometryReady = null;
    countyBorderPath = null;
    cityBorderPath = null;
    countyLineRings = null;
    countyLinesOpen = false;
    cityLineRuns = null;
    cityData = null;
    cdpNames = {};
    cityPathByName = {};
    cityRingsByName = {};
    cityBandsByName = {};
    cityShareCache = {};
    overlayLines = null;
    overlayPath = null;
    overlayNameEl.textContent = '';
    overlayClearBtn.style.display = 'none';
    overlayUploadBtn.textContent = 'Upload';
    countyRecordPaths = [];
    countyOutlineCache = {};
    raceDataCache = {};
    raceReadyKeys = {};
    raceRecent = [];
    raceTurnoutsPromise = null;
    countyAggCache = {};
    racesBootstrapped = false;
    loadedStateKey = null;
    activeRace = null;
    districtBorderSegments = [];
    districtFillPaths = {};
    districtFillLod = [districtFillPaths, {}, {}];
    districtBorderLod = [districtBorderSegments, [], []];
    districtLabelPoints = {};
    districtStats = {};
    layerMode = 'election';
    allRaces = [];
    selectedRaceKey = null;
    detailShape = null;
    shiftMode = false;
    shiftReady = false;
    shiftFromKey = null;
    shiftToKey = null;
    shiftToken++;
    shiftPanel.hidden = true;
    shiftBox.classList.remove('active');
    shiftFromSel.innerHTML = '';
    shiftToSel.innerHTML = '';
    syncLayerUI();
    document.getElementById('race-list').innerHTML = '';
  }

  function openMap(stateKey) {
    var nextState = STATES[stateKey] || STATES['__STATE_KEY__'];
    if (loadedStateKey !== null && loadedStateKey !== nextState.key) resetGeography();
    currentState = nextState;
    applyGeoLabels();
    document.getElementById('home-screen').hidden = true;
    document.getElementById('app-view').hidden = false;
    if (racesBootstrapped) return;
    racesBootstrapped = true;
    loadedStateKey = currentState.key;

    fetch(versioned(currentState.dataDir + 'races.json'))
      .then(function(r) { return r.json(); })
      .then(function(index) {
        var allIndexRaces = index.races;
        var races = allIndexRaces.filter(function(r) { return r.group !== 'more'; });
        var moreRaces = allIndexRaces.filter(function(r) { return r.group === 'more'; });
        allRaces = allIndexRaces;
        var raceList = document.getElementById('race-list');
        var raceButtons = {};
        raceButtonEls = raceButtons;
        var lastYear = null;
        var moreLists = {};
        function flushMore(year) {
          if (year === null || moreLists[year] || !moreRaces.some(function(r) { return r.year === year; })) return;
          var moreBtn = document.createElement('button');
          moreBtn.type = 'button';
          moreBtn.className = 'edu-more-btn';
          var list = document.createElement('div');
          list.hidden = true;
          var syncMore = function() { moreBtn.textContent = (list.hidden ? '▸ ' : '▾ ') + 'More elections'; };
          moreBtn.addEventListener('click', function() { list.hidden = !list.hidden; syncMore(); });
          syncMore();
          raceList.appendChild(moreBtn);
          raceList.appendChild(list);
          moreLists[year] = list;
        }
        var moreGrids = {};
        function moreGrid(race) {
          var statewide = race.moreGroup === 'statewide';
          var name = statewide ? 'More Statewide Races' : race.moreGroup === 'senate' ? 'State Senate' : race.moreGroup === 'assembly' ? lowerChamber() : 'U.S. House', key = race.year + '|' + name;
          if (moreGrids[key]) return moreGrids[key];
          var subBtn = document.createElement('button');
          subBtn.type = 'button';
          subBtn.className = 'race-box';
          var grid = document.createElement('div');
          if (!statewide) grid.className = 'race-grid';
          grid.hidden = true;
          var syncSub = function() { subBtn.textContent = (grid.hidden ? '▸ ' : '▾ ') + name; };
          subBtn.addEventListener('click', function() { grid.hidden = !grid.hidden; syncSub(); });
          syncSub();
          moreLists[race.year].appendChild(subBtn);
          moreLists[race.year].appendChild(grid);
          moreGrids[key] = grid;
          return grid;
        }
        moreRaces.forEach(function(r) { r.__more = true; });
        races.concat(moreRaces).forEach(function(race, idx) {
          if (idx === races.length) flushMore(lastYear);
          if (!race.__more && race.year !== lastYear) {
            flushMore(lastYear);
            var yearLabel = document.createElement('div');
            yearLabel.className = 'race-year-label';
            yearLabel.textContent = race.year;
            raceList.appendChild(yearLabel);
            lastYear = race.year;
          }
          var btn = document.createElement('button');
          btn.className = 'race-box ' + partyClassFor(race);
          var sp = boxSameParty(race);
          btn.style.setProperty('--dem', sp ? (sp === 'D' ? DEFAULT_DEM_HEX : DEFAULT_REP_HEX) : (race.demColor || DEFAULT_DEM_HEX));
          btn.style.setProperty('--rep', sp ? (sp === 'D' ? DEFAULT_DEM_HEX : DEFAULT_REP_HEX) : (race.repColor || DEFAULT_REP_HEX));
          btn.type = 'button';
          var raceLabel = document.createElement('span');
          raceLabel.className = 'race-label';
          var isChip = race.__more && race.moreGroup !== 'statewide';
          raceLabel.textContent = isChip && race.chip ? race.chip : isChip && parseInt(race.label, 10) ? parseInt(race.label, 10) : race.label;
          if (isChip) {
            btn.classList.add('race-chip');
            if (typeof ResizeObserver !== 'undefined') {   // a long chip text ("28 R1", "D R1") gets a smaller font until it fits inside its box (the grid is hidden until opened, so this runs when the box gets its size)
              new ResizeObserver(function() {
                var l = btn.querySelector('.race-label'), w = btn.clientWidth;
                if (!l || !w) return;
                l.style.fontSize = '';
                var size = parseFloat(getComputedStyle(l).fontSize);
                while (l.getBoundingClientRect().width > w - 6 && size > 7) { size -= 0.5; l.style.fontSize = size + 'px'; }
              }).observe(btn);
            }
          }
          btn.title = race.label;
          btn.appendChild(raceLabel);
          if (race.marginText) {
            var marginSpan = document.createElement('span');
            marginSpan.className = 'race-margin';
            marginSpan.textContent = race.marginText;
            btn.appendChild(marginSpan);
            raceMarginSpans[race.key] = marginSpan;
          }
          btn.addEventListener('click', function() {
            var wasShift = shiftMode;
            if (wasShift) setShiftMode(false);
            if (!wasShift && race.key === selectedRaceKey && layerMode === 'election') return;
            Object.keys(raceButtons).forEach(function(k) { raceButtons[k].classList.remove('active'); });
            btn.classList.add('active');
            updateRaceButtons();
            var changed = race.key !== selectedRaceKey;
            selectedRaceKey = race.key;
            if (layerMode !== 'election') setLayerMode('election');
            else if (changed) loadRace(race);
          });
          raceButtons[race.key] = btn;
          (race.__more ? moreGrid(race) : raceList).appendChild(btn);
        });

        if (races.length) {
          populateShiftSelects(races);
          var startRace = races.filter(function(r) { return r.key === 'president-2024'; })[0] || races[0];
          raceButtons[startRace.key].classList.add('active');
          selectedRaceKey = startRace.key;
          loadRace(startRace);
          if (electionView === 'turnout') ensureRaceTurnouts();
        }
      })
      .catch(function(err) {
        loading.textContent = 'Could not load the list of elections: ' + err.message;
      });
  }

  function applySavedPayload(name, payload, opts) {
    districtSidebarW = DISTRICT_SIDEBAR_MIN_W;
    opts = opts || {};
    var stateKey = payload.state || '__STATE_KEY__';
    currentSid = payload.sid || null;
    if (opts.readOnly) {
      currentMapId = null;   // no local draft for a map that isn't yours
    } else {
      currentMapId = (typeof payload.id === 'number') ? payload.id : allocateMapId();
    }
    location.hash = currentSid ? 'map=' + currentSid : 'draft=' + currentMapId;
    openMap(stateKey);
    setImportedBorders(payload.borders);
    setMapView(payload.view);
    var asObj = function(x) { return x && typeof x === 'object' && !Array.isArray(x) ? x : {}; };
    return loadGeometry().then(function() {
      markAllBordersDirty();
      districtCount = Math.max(0, Math.min(1000, payload.count | 0));
      districtCountInput.value = districtCount;
      return applyUnitAssignments(asObj(payload.assignments), payload);
    }).then(function() {
      activeDistrictId = null;
      editingDistrictId = null;
      districtCount = Math.max(0, Math.min(1000, payload.count | 0));
      districtCountInput.value = districtCount;
      districtColorMode = payload.mode === 'by-lean' ? 'by-lean' : 'by-district';
      districtModeByDistrictBtn.classList.toggle('active', districtColorMode === 'by-district');
      districtModeByLeanBtn.classList.toggle('active', districtColorMode === 'by-lean');
      setPopBaseline(payload.popBaseline);
      setContigOk(payload.contigOk);
      districtNames = asObj(payload.names);
      districtLocked = asObj(payload.locked);
      mapNameInput.value = name;
      hasUnsavedChanges = false;
      setReadOnly(!!opts.readOnly, name);
      recomputeDistricts();
    });
  }


  var homeStateSelect = document.getElementById('home-state-select');
  var homeGeoSelect = document.getElementById('home-geo-select');
  var seenBases = {};
  Object.keys(STATES).forEach(function(key) {
    var st = STATES[key];
    if (seenBases[st.base]) return;
    seenBases[st.base] = true;
    var opt = document.createElement('option');
    opt.value = st.base;
    opt.textContent = st.label;
    homeStateSelect.appendChild(opt);
  });

  function stateKeyFor(base, geo) {
    var keys = Object.keys(STATES);
    for (var i = 0; i < keys.length; i++) {
      if (STATES[keys[i]].base === base && STATES[keys[i]].geo === geo) return keys[i];
    }
    return null;
  }
  function refreshGeoOptions() {
    var base = homeStateSelect.value;
    var prev = homeGeoSelect.value;
    homeGeoSelect.innerHTML = '';
    Object.keys(STATES).filter(function(key) { return STATES[key].base === base; })
      .sort(function(a, b) { return (STATES[a].geo === 'blockgroup' ? 0 : 1) - (STATES[b].geo === 'blockgroup' ? 0 : 1); })
      .forEach(function(key) {
      var st = STATES[key];
      var opt = document.createElement('option');
      opt.value = st.geo;
      opt.textContent = GEO_LABELS[st.geo];
      homeGeoSelect.appendChild(opt);
    });
    if (prev && stateKeyFor(base, prev)) homeGeoSelect.value = prev;
    else if (stateKeyFor(base, 'blockgroup')) homeGeoSelect.value = 'blockgroup';
  }
  refreshGeoOptions();

  var homeCountInput = document.getElementById('home-district-count');
  var homeIdealEl = document.getElementById('home-ideal');
  // ============================================================================
  // Home screen
  // Builds the home screen: presets, tags and the list of saved maps.
  // ============================================================================
  function updateHomeIdeal() {
    var st = STATES[stateKeyFor(homeStateSelect.value, homeGeoSelect.value)];
    var n = parseInt(homeCountInput.value, 10) || 0;
    var total = st ? (document.getElementById('home-pop-baseline').value === 'pop20' ? st.population20 : st.population) : 0;
    if (total > 0 && n > 0) {
      homeIdealEl.textContent = Math.round(total / n).toLocaleString() + ' people per district';
      homeIdealEl.hidden = false;
    } else {
      homeIdealEl.hidden = true;
    }
  }
  homeStateSelect.addEventListener('change', function() {
    refreshGeoOptions();
    var st = STATES[stateKeyFor(homeStateSelect.value, homeGeoSelect.value)];
    if (st && typeof st.districts === 'number') homeCountInput.value = st.districts;
    updateHomeIdeal();
  });
  homeGeoSelect.addEventListener('change', updateHomeIdeal);
  document.getElementById('home-pop-baseline').addEventListener('change', updateHomeIdeal);
  homeCountInput.addEventListener('input', updateHomeIdeal);
  document.getElementById('home-count-minus').addEventListener('click', function() {
    homeCountInput.value = Math.max(0, (parseInt(homeCountInput.value, 10) || 0) - 1);
    updateHomeIdeal();
  });
  document.getElementById('home-count-plus').addEventListener('click', function() {
    homeCountInput.value = Math.min(1000, (parseInt(homeCountInput.value, 10) || 0) + 1);
    updateHomeIdeal();
  });
  updateHomeIdeal();

  var PRESETS = [
__PRESETS_JS__  ];
  var homePresetSelect = document.getElementById('home-preset-select');
  var homePresetRow = document.getElementById('home-preset-row');
  function chosenPreset() {
    var id = homePresetSelect.value;
    var key = stateKeyFor(homeStateSelect.value, homeGeoSelect.value);
    return PRESETS.filter(function(p) { return p.id === id && key && p.files[key]; })[0] || null;
  }
  function refreshPresetOptions() {
    var base = homeStateSelect.value;
    var avail = PRESETS.filter(function(p) { return p.districts[base]; });
    homePresetSelect.innerHTML = '';
    var blank = document.createElement('option');
    blank.value = '';
    blank.textContent = 'None';
    homePresetSelect.appendChild(blank);
    avail.forEach(function(p, i) {
      if (i > 0 && p.id.split('-')[0] !== avail[i - 1].id.split('-')[0]) {
        var sep = document.createElement('option');
        sep.disabled = true;
        sep.textContent = '──────────';
        homePresetSelect.appendChild(sep);
      }
      var opt = document.createElement('option');
      opt.value = p.id;
      opt.textContent = p.label;
      homePresetSelect.appendChild(opt);
    });
    homePresetRow.hidden = !avail.length;
    applyPresetChoice();
  }
  function applyPresetChoice() {
    var preset = chosenPreset();
    var st = STATES[stateKeyFor(homeStateSelect.value, homeGeoSelect.value)];
    if (preset) homeCountInput.value = preset.districts[homeStateSelect.value];
    else if (st && typeof st.districts === 'number') homeCountInput.value = st.districts;
    homeCountInput.disabled = !!preset;
    document.getElementById('home-create-btn').textContent = preset ? 'Load Map' : 'Create Map';
    document.getElementById('home-count-minus').disabled = !!preset;
    document.getElementById('home-count-plus').disabled = !!preset;
    updateHomeIdeal();
  }
  homePresetSelect.addEventListener('change', function() {
    if (homePresetSelect.value) document.getElementById('home-pop-baseline').value = 'pop20';
    applyPresetChoice();
  });
  homeStateSelect.addEventListener('change', refreshPresetOptions);
  homeGeoSelect.addEventListener('change', applyPresetChoice);
  refreshPresetOptions();

  function createFromPreset(preset) {
    function fetchJson(url) {
      return fetch(versioned(url)).then(function(r) {
        if (!r.ok) throw new Error('a file could not be loaded (' + r.status + ')');
        return r.json();
      });
    }
    var mapUrl = preset.files[stateKeyFor(homeStateSelect.value, homeGeoSelect.value)];
    Promise.all([fetchJson(mapUrl), preset.outlines ? fetchJson(preset.outlines).catch(function() { return null; }) : null]).then(function(docs) {
      if (docs[0] && docs[0].payload) {
        docs[0].payload.view = { borders: false, pieces: true };
        docs[0].payload.popBaseline = document.getElementById('home-pop-baseline').value === 'pop20' ? 'pop20' : 'pop';
      }
      var opened = openMapDocument(docs[0], true);
      if (opened) opened.then(function(name) {
        setDemoYear(popBaseline === 'pop20' ? '2020' : '2024');   // the demographic layers start on the year the map is balanced on
        if (name && docs[1]) storePresetBorders(docs[1], name);
      }).catch(function(err) { alert('Could not open that preset: ' + (err && err.message ? err.message : err)); });
    }).catch(function(err) { alert('Could not open that preset: ' + (err && err.message ? err.message : err)); });
  }

  document.getElementById('home-create-btn').addEventListener('click', function() {
    var preset = chosenPreset();
    if (preset) { createFromPreset(preset); return; }
    var stateKey = stateKeyFor(homeStateSelect.value, homeGeoSelect.value) || homeStateSelect.value;
    var n = Math.max(0, Math.min(1000, parseInt(homeCountInput.value, 10) || 0));
    currentMapId = allocateMapId();
    currentSid = null;
    location.hash = 'draft=' + currentMapId;
    openMap(stateKey);
    setReadOnly(false);
    activeDistrictId = null;
    editingDistrictId = null;
    setImportedBorders(null);
    setMapView(null);
    var freshUnits = editor ? editor.parents : shapes;
    for (var i = 0; i < freshUnits.length; i++) freshUnits[i].districtId = null;
    districtExtentVersion++;
    if (editor) editor.clearAssignments();
    districtNames = {};
    districtLocked = {};
    mapNameInput.value = '';
    districtColorMode = 'by-district';
    districtModeByDistrictBtn.classList.add('active');
    districtModeByLeanBtn.classList.remove('active');
    districtCount = n;
    districtCountInput.value = n;
    setPopBaseline(document.getElementById('home-pop-baseline').value);
    setDemoYear(popBaseline === 'pop20' ? '2020' : '2024');   // the demographic layers start on the year the map is balanced on
    setContigOk([]);
    hasUnsavedChanges = true;
    recomputeDistricts();
  });
  popBaselineSelect.addEventListener('change', function() {
    if (mapReadOnly) { popBaselineSelect.value = popBaseline; flashReadOnly(); return; }
    setPopBaseline(popBaselineSelect.value);
    setDemoYear(popBaseline === 'pop20' ? '2020' : '2024');   // one way only: the Demographics year never changes Population (Year)
    hasUnsavedChanges = true;
    recomputeDistricts();
    if (!statsPage.hidden) renderStatsExtras();
  });

  var homeSort = { by: 'updated', dir: 1 };
  var HOME_SORT_LABELS = { name: 'Name', state: 'State', updated: 'Last Saved' };
  var homeSearchInput = document.getElementById('home-search');
  var homeFilterState = document.getElementById('home-filter-state');
  (function() {
    var allOpt = document.createElement('option');
    allOpt.value = '';
    allOpt.textContent = 'All states';
    homeFilterState.appendChild(allOpt);
    var seen = {};
    Object.keys(STATES).forEach(function(key) {
      var st = STATES[key];
      if (seen[st.base]) return;
      seen[st.base] = true;
      var opt = document.createElement('option');
      opt.value = st.base;
      opt.textContent = st.label;
      homeFilterState.appendChild(opt);
    });
  })();
  homeSearchInput.addEventListener('input', function() { renderHomeSavedList(); });
  homeFilterState.addEventListener('change', function() { renderHomeSavedList(); });
  Array.prototype.forEach.call(document.querySelectorAll('.home-maps-table th.home-sort'), function(th) {
    th.addEventListener('click', function() {
      var by = th.getAttribute('data-sort');
      if (homeSort.by === by) homeSort.dir = -homeSort.dir;
      else homeSort = { by: by, dir: 1 };
      renderHomeSavedList();
    });
  });

  var TAGS_KEY = 'civitas_map_tags';
  function readTags() {
    var t = { list: [], byMap: {} };
    try {
      var raw = JSON.parse(CivStore.getItem(TAGS_KEY));
      if (raw && raw.byMap && typeof raw.byMap === 'object') t.byMap = raw.byMap;
    } catch (err) {}
    var seen = {};
    Object.keys(t.byMap).forEach(function(m) {
      if (!Array.isArray(t.byMap[m])) { delete t.byMap[m]; return; }
      t.byMap[m].forEach(function(tg) { if (!seen[tg]) { seen[tg] = true; t.list.push(tg); } });
    });
    t.list.sort(function(a, b) { return a.localeCompare(b); });
    return t;
  }
  function writeTags(t) { try { CivStore.setItem(TAGS_KEY, JSON.stringify(t)); } catch (err) {} }
  function cleanTagName(s) { return String(s || '').trim().replace(/\s+/g, ' ').slice(0, 24); }
  function ensureTag(t, raw) {
    var name = cleanTagName(raw);
    if (!name) return '';
    for (var i = 0; i < t.list.length; i++) if (t.list[i].toLowerCase() === name.toLowerCase()) return t.list[i];
    t.list.push(name);
    return name;
  }
  var tagDatalist = document.createElement('datalist');
  tagDatalist.id = 'home-tag-suggestions';
  document.body.appendChild(tagDatalist);

  function renderHomeSavedList() {
    var tbody = document.getElementById('home-maps-tbody');
    tbody.innerHTML = '';
    var all = readSavedMaps();
    var tagData = readTags();
    tagDatalist.innerHTML = '';
    tagData.list.forEach(function(tg) {
      var o = document.createElement('option');
      o.value = tg;
      tagDatalist.appendChild(o);
    });
    var stateLabelOf = function(name) {
      var k = all[name].state || '__STATE_KEY__';
      return (STATES[k] && STATES[k].label) || k;
    };
    var query = homeSearchInput.value.trim().toLowerCase();
    var stateFilter = homeFilterState.value;
    var names = Object.keys(all).filter(function(name) {
      var k = all[name].state || '__STATE_KEY__';
      if (stateFilter && ((STATES[k] && STATES[k].base) || k) !== stateFilter) return false;
      if (!query || name.toLowerCase().indexOf(query) !== -1) return true;
      return (tagData.byMap[name] || []).some(function(tg) { return tg.toLowerCase().indexOf(query) !== -1; });
    }).sort(function(a, b) {
      var c = homeSort.by === 'state' ? stateLabelOf(a).localeCompare(stateLabelOf(b))
            : homeSort.by === 'updated' ? (all[b].updated || 0) - (all[a].updated || 0) : 0;
      return (c || a.localeCompare(b)) * homeSort.dir;
    });
    Array.prototype.forEach.call(document.querySelectorAll('.home-maps-table th.home-sort'), function(th) {
      var on = th.getAttribute('data-sort') === homeSort.by;
      th.classList.toggle('on', on);
      th.textContent = HOME_SORT_LABELS[th.getAttribute('data-sort')];
      if (on) th.textContent += homeSort.by === 'updated' ? (homeSort.dir === 1 ? ' ▼' : ' ▲') : (homeSort.dir === 1 ? ' ▲' : ' ▼');
    });
    if (!names.length && Object.keys(all).length) {
      var emptyTr = document.createElement('tr');
      emptyTr.className = 'home-empty-row';
      var emptyTd = document.createElement('td');
      emptyTd.className = 'home-empty';
      emptyTd.colSpan = 6;
      emptyTd.textContent = 'No maps match.';
      emptyTr.appendChild(emptyTd);
      tbody.appendChild(emptyTr);
    }
    names.forEach(function(name) {
      var payload = all[name];
      var stateKey = payload.state || '__STATE_KEY__';
      var stateLabel = (STATES[stateKey] && STATES[stateKey].label) || stateKey;
      var tr = document.createElement('tr');

      var nameTd = document.createElement('td');
      nameTd.className = 'home-map-name';
      nameTd.textContent = name;
      tr.appendChild(nameTd);

      var stateTd = document.createElement('td');
      stateTd.textContent = stateLabel + (STATES[stateKey] ? ' \u00b7 ' + GEO_LABELS[STATES[stateKey].geo] : '');
      tr.appendChild(stateTd);

      var tagsTd = document.createElement('td');
      tagsTd.className = 'home-map-tags';
      tagsTd.addEventListener('click', function(e) { e.stopPropagation(); });
      var mapTags = tagData.byMap[name] || [];
      mapTags.forEach(function(tg) {
        var chip = document.createElement('span');
        chip.className = 'home-tag-chip';
        var chipName = document.createElement('span');
        chipName.className = 'home-tag-name';
        chipName.textContent = tg;
        chipName.title = 'Show every map with this tag';
        chipName.addEventListener('click', function(e) {
          e.stopPropagation();
          homeSearchInput.value = tg;
          renderHomeSavedList();
        });
        chip.appendChild(chipName);
        var x = document.createElement('button');
        x.type = 'button';
        x.textContent = '×';
        x.title = 'Remove this tag from the map';
        x.addEventListener('click', function(e) {
          e.stopPropagation();
          var t = readTags();
          t.byMap[name] = (t.byMap[name] || []).filter(function(v) { return v !== tg; });
          if (!t.byMap[name].length) delete t.byMap[name];
          writeTags(t);
          renderHomeSavedList();
        });
        chip.appendChild(x);
        tagsTd.appendChild(chip);
      });
      var addBtn = document.createElement('button');
      addBtn.type = 'button';
      addBtn.className = 'home-tag-add';
      addBtn.textContent = '+ Tag';
      addBtn.title = 'Add a tag to this map (type a new one, or pick an existing tag)';
      addBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        var input = document.createElement('input');
        input.type = 'text';
        input.className = 'home-tag-input';
        input.maxLength = 24;
        input.placeholder = 'Tag name';
        input.setAttribute('list', 'home-tag-suggestions');
        var finished = false;
        function commit() {
          if (finished) return;
          finished = true;
          var t = readTags();
          var tg = ensureTag(t, input.value);
          if (tg) {
            var cur = t.byMap[name] || (t.byMap[name] = []);
            if (cur.indexOf(tg) < 0) cur.push(tg);
            writeTags(t);
          }
          renderHomeSavedList();
        }
        input.addEventListener('keydown', function(ev) {
          if (ev.key === 'Enter') { ev.preventDefault(); commit(); }
          else if (ev.key === 'Escape') { finished = true; renderHomeSavedList(); }
        });
        input.addEventListener('blur', commit);
        addBtn.replaceWith(input);
        input.focus();
      });
      tagsTd.appendChild(addBtn);
      tr.appendChild(tagsTd);

      var countTd = document.createElement('td');
      countTd.textContent = payload.count || 0;
      tr.appendChild(countTd);

      var savedTd = document.createElement('td');
      savedTd.textContent = payload.updated ? new Date(payload.updated).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '—';
      tr.appendChild(savedTd);

      var actionTd = document.createElement('td');
      var shareBtn = document.createElement('button');
      shareBtn.className = 'home-map-share';
      shareBtn.type = 'button';
      shareBtn.textContent = 'Export';
      shareBtn.title = 'Save this map as a file you can send to someone';
      shareBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        exportMapFile(name, payload);
      });
      actionTd.appendChild(shareBtn);
      var delBtn = document.createElement('button');
      delBtn.className = 'home-map-delete';
      delBtn.type = 'button';
      delBtn.textContent = 'Delete';
      delBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        if (!confirm('Delete “' + name + '”?\n\nThis permanently removes the map' + '. This cannot be undone.')) return;
        var all2 = readSavedMaps();
        delete all2[name];
        writeSavedMaps(all2);
        var tagsAfter = readTags();
        if (tagsAfter.byMap[name]) { delete tagsAfter.byMap[name]; writeTags(tagsAfter); }
        renderHomeSavedList();
      });
      actionTd.appendChild(delBtn);
      tr.appendChild(actionTd);

      tr.addEventListener('click', function() { applySavedPayload(name, payload); });
      tbody.appendChild(tr);
    });
  }

  function goHome() {
    closePanel();
    clearCurrentDraft();
    document.getElementById('app-view').hidden = true;
    document.getElementById('home-screen').hidden = false;
    renderHomeSavedList();
  }

  var unsavedModal = document.getElementById('unsaved-modal');

  window.addEventListener('beforeunload', function(e) {
    if (hasUnsavedChanges) {
      e.preventDefault();
      e.returnValue = '';
    }
  });

  // A map just created from the home screen that has no name, no districts painted and was never saved has nothing to lose.
  function isBlankNewMap() {
    if (mapReadOnly || mapNameInput.value.trim()) return false;
    var saved = readSavedMaps();
    var isSaved = Object.keys(saved).some(function(n) { return saved[n] && saved[n].id === currentMapId; });
    if (isSaved) return false;
    var units = unitList();
    for (var i = 0; i < units.length; i++) if (units[i].districtId !== null) return false;
    return !(editor && editor.exportState().history);
  }

  document.getElementById('nav-home').addEventListener('click', function() {
    if (hasUnsavedChanges && !isBlankNewMap()) {
      unsavedModal.hidden = false;
      return;
    }
    hasUnsavedChanges = false;
    goHome();
  });

  document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape' && !unsavedModal.hidden) unsavedModal.hidden = true;   // Escape = Cancel, the safe choice
  });

  document.getElementById('unsaved-save-btn').addEventListener('click', function() {
    if (!mapNameInput.value.trim()) {
      unsavedModal.hidden = true;
      flashNameInputError();
      return;
    }
    var ok = saveCurrentMap();
    unsavedModal.hidden = true;
    if (ok) goHome();
  });
  document.getElementById('unsaved-discard-btn').addEventListener('click', function() {
    hasUnsavedChanges = false;
    unsavedModal.hidden = true;
    goHome();
  });
  document.getElementById('unsaved-cancel-btn').addEventListener('click', function() {
    unsavedModal.hidden = true;
  });

  function restoreFromHash() {
    var shared = /map=(\d+)/.exec(location.hash);
    var m = /draft=(\d+)/.exec(location.hash) || shared;
    if (!m) return;
    var id = parseInt(m[1], 10);
    var raw;
    try { raw = CivStore.getItem(draftKey(id)); } catch (err) { raw = null; }
    if (!raw) return;
    var draft;
    try { draft = JSON.parse(raw); } catch (err) { return; }
    currentMapId = id;
    var stateKey = draft.state || '__STATE_KEY__';
    openMap(stateKey);
    setImportedBorders(draft.borders);
    setMapView(draft.view);
    loadGeometry().then(function() {
      markAllBordersDirty();
      districtCount = Math.max(0, Math.min(1000, draft.count | 0));   // before the units, as in applySavedPayload
      districtCountInput.value = districtCount;
      return applyUnitAssignments(draft.assignments || {}, draft);
    }).then(function() {
      activeDistrictId = null;
      editingDistrictId = null;
      districtCount = Math.max(0, Math.min(1000, draft.count | 0));
      districtCountInput.value = districtCount;
      districtColorMode = draft.mode === 'by-lean' ? 'by-lean' : 'by-district';
      districtModeByDistrictBtn.classList.toggle('active', districtColorMode === 'by-district');
      districtModeByLeanBtn.classList.toggle('active', districtColorMode === 'by-lean');
      setPopBaseline(draft.popBaseline);
      setContigOk(draft.contigOk);
      districtNames = draft.names || {};
      districtLocked = draft.locked || {};
      mapNameInput.value = draft.name || '';
      hasUnsavedChanges = !!draft.dirty;
      recomputeDistricts();
    });
  }

  var statsPage = document.getElementById('stats-page');
  var statsRaceSelect = document.getElementById('stats-race');
  var statsRaceKey = null;
  var leanToken = 0;
  var presStatsToken = 0;
  var leanRows = null;
  var leanRowsRaceKey = null;
  var leanShown = [];
  var leanChart = document.getElementById('lean-chart');
  var leanReadoutDefault = 'Hover a sliver to see its district.';

  // ============================================================================
  // Statistics page
  // Shows the statewide, population, compactness, county-split and lean statistics of the districts.
  // ============================================================================
  function openStats() {
    closePanel();
    statsPage.hidden = false;
    statsRaceSelect.innerHTML = '';
    var leanRaces = allRaces.filter(function(r) { return r.group !== 'more'; });
    leanRaces.forEach(function(r) {
      var o = document.createElement('option');
      o.value = r.key;
      o.textContent = r.year + ' ' + r.label;
      statsRaceSelect.appendChild(o);
    });
    var keyOk = function(k) { return leanRaces.some(function(r) { return r.key === k; }); };
    if (!statsRaceKey || !keyOk(statsRaceKey)) {
      var def = cardRace();
      statsRaceKey = def && keyOk(def.key) ? def.key : (leanRaces[0] ? leanRaces[0].key : null);
    }
    if (statsRaceKey) statsRaceSelect.value = statsRaceKey;
    renderDistrictLean(true);
    renderStatsExtras();
  }
  function closeStats() { statsPage.hidden = true; }

  var statsPercent = false;
  function statsRow(label, n, color, denom) {
    var row = document.createElement('div');
    row.className = 'stats-row' + (n === 0 ? ' zero' : '');
    var l = document.createElement('span');
    if (color) {
      var dot = document.createElement('span');
      dot.className = 'stats-dot';
      dot.style.background = color;
      l.appendChild(dot);
    }
    if (Array.isArray(label)) {
      label.forEach(function(part, i) {
        if (i) l.appendChild(document.createTextNode(' → '));
        var sp = document.createElement('span');
        sp.textContent = part.t;
        sp.style.color = part.c;
        l.appendChild(sp);
      });
    } else {
      l.appendChild(document.createTextNode(label));
    }
    var c = document.createElement('span');
    c.className = 'stats-n';
    c.textContent = statsPercent && denom !== null && denom !== undefined ? (denom > 0 ? (n / denom * 100).toFixed(1) + '%' : '—') : n;
    row.appendChild(l);
    row.appendChild(c);
    return row;
  }
  function statsHeading(tag, text) {
    var h = document.createElement(tag === 'h4' ? 'h4' : 'div');
    if (tag !== 'h4') h.className = 'stats-sub';
    h.textContent = text;
    return h;
  }

  function renderMajorityStats() {
    var box = document.getElementById('stats-maj');
    box.innerHTML = '';
    box.appendChild(statsHeading('h4', 'Districts by Ethnicity (' + demoSource('eth') + ')'));
    var counts = {}, minority = 0, noMajority = 0, total = 0;
    ETH_GROUPS.forEach(function(g) { counts[g.key] = 0; });
    for (var k = 1; k <= districtCount; k++) {
      var d = districtStats[k];
      var ethTotal = d ? d[ethDen()] : 0;
      if (!d || !(ethTotal > 0)) continue;
      total++;
      var hasMajority = false;
      ETH_GROUPS.forEach(function(g) { if ((d[g.key] || 0) / ethTotal > 0.5) { counts[g.key]++; hasMajority = true; } });
      if (!hasMajority) noMajority++;
      if ((d.eth_white || 0) / ethTotal <= 0.5) minority++;
    }
    ETH_GROUPS.forEach(function(g) { box.appendChild(statsRow('Majority ' + g.label, counts[g.key], g.color, total)); });
    var divider = document.createElement('div');
    divider.className = 'stats-divider';
    box.appendChild(divider);
    box.appendChild(statsRow('No Majority', noMajority, null, total));
    box.appendChild(statsRow('Majority Minority', minority, null, total));
    var note = statsHeading('div', 'Out of ' + total + ' districts with population');
    box.appendChild(note);
  }

  function renderPresidentialStats() {
    var box = document.getElementById('stats-pres');
    box.innerHTML = '';
    var keys = ['president-2016', 'president-2020', 'president-2024'];
    var races = keys.map(raceByKey);
    if (races.some(function(r) { return !r; })) return;
    box.appendChild(statsHeading('h4', 'Districts by Presidential Vote'));
    box.appendChild(statsHeading('div', 'Loading…'));
    var token = ++presStatsToken;
    Promise.all(races.map(districtLeanFor)).then(function(all) {
      if (token !== presStatsToken) return;
      box.innerHTML = '';
      box.appendChild(statsHeading('h4', 'Districts by Presidential Vote'));
      var partyPart = function(i, side) {
        return side === 'D' ? { t: races[i].demShort, c: races[i].demColor || DEFAULT_DEM_HEX }
                            : { t: races[i].repShort, c: races[i].repColor || DEFAULT_REP_HEX };
      };
      var flips = { rd: 0, dr: 0, rr: 0, dd: 0 }, combos = {}, usable = 0;
      for (var k = 0; k < districtCount; k++) {
        var m = [all[0][k].margin, all[1][k].margin, all[2][k].margin];
        if (m.some(function(v) { return v === null || v === 0; })) continue;
        usable++;
        var pat = m.map(function(v) { return v > 0 ? 'D' : 'R'; }).join('');
        combos[pat] = (combos[pat] || 0) + 1;
        if (pat[1] === 'R' && pat[2] === 'D') flips.rd++;
        if (pat[1] === 'D' && pat[2] === 'R') flips.dr++;
        if (pat[1] === 'R' && pat[2] === 'R') flips.rr++;
        if (pat[1] === 'D' && pat[2] === 'D') flips.dd++;
      }
      box.appendChild(statsHeading('div', races[1].year + ' → ' + races[2].year));
      [['R', 'D', flips.rd], ['D', 'R', flips.dr], ['R', 'R', flips.rr], ['D', 'D', flips.dd]].forEach(function(f) {
        box.appendChild(statsRow([partyPart(1, f[0]), partyPart(2, f[1])], f[2], null, usable));
      });
      box.appendChild(statsHeading('div', races.map(function(r) { return r.year; }).join(' → ') + ' outcomes'));
      ['RRR', 'RRD', 'RDR', 'RDD', 'DRR', 'DRD', 'DDR', 'DDD'].forEach(function(pat) {
        box.appendChild(statsRow(pat.split('').map(function(c, i) { return partyPart(i, c); }), combos[pat] || 0, null, usable));
      });
      if (usable < districtCount) {
        box.appendChild(statsHeading('div', (districtCount - usable) + ' district(s) without a clear result are not counted'));
      }
    }).catch(function(err) {
      if (token !== presStatsToken) return;
      box.innerHTML = '';
      box.appendChild(statsHeading('h4', 'Districts by Presidential Vote'));
      box.appendChild(statsHeading('div', 'Could not load: ' + err.message));
    });
  }

  function renderStatsExtras() {
    var card = document.getElementById('stats-districts-card');
    var popCard = document.getElementById('stats-pop-card'), shapeCard = document.getElementById('stats-shape-card');
    if (districtCount < 1) { card.hidden = true; popCard.hidden = true; shapeCard.hidden = true; return; }
    card.hidden = false;
    popCard.hidden = false;
    shapeCard.hidden = false;
    renderMajorityStats();
    renderPresidentialStats();
    renderPopulationEquality();
    renderShapeStats();
  }

  // ============================================================================
  // Population equality
  // Compares every district's deviation from the ideal population against a tolerance.
  // ============================================================================
  var popTolInput = document.getElementById('stats-tol');
  var popRows = [];
  function popTolerance() {
    var t = parseFloat(popTolInput.value);
    return isFinite(t) && t >= 0 ? t : 0;
  }
  function signedPct(v, digits) { return (v < 0 ? '−' : '+') + Math.abs(v).toFixed(digits); }
  function renderPopulationEquality() {
    var summary = document.getElementById('pop-summary'), chart = document.getElementById('pop-chart');
    var readout = document.getElementById('pop-readout');
    summary.innerHTML = '';
    while (chart.firstChild) chart.removeChild(chart.firstChild);
    popRows = [];
    if (!(idealPopulation > 0)) { readout.textContent = 'No population data yet.'; return; }
    var tol = popTolerance(), maxRow = null, minRow = null, outside = 0;
    for (var k = 1; k <= districtCount; k++) {
      var pop = (districtStats[k] && districtStats[k][popBaseline]) || 0;
      var row = { k: k, pop: pop, dev: pop - idealPopulation, pct: (pop - idealPopulation) / idealPopulation * 100 };
      row.out = Math.abs(row.pct) > tol + 1e-9;
      if (row.out) outside++;
      if (!maxRow || row.pct > maxRow.pct) maxRow = row;
      if (!minRow || row.pct < minRow.pct) minRow = row;
      popRows.push(row);
    }
    var lines = [
      ['Ideal population', Math.round(idealPopulation).toLocaleString()],
      ['Largest district', districtLabel(maxRow.k) + ' (' + formatDeviation(maxRow.pop) + ', ' + signedPct(maxRow.pct, 2) + '%)'],
      ['Smallest district', districtLabel(minRow.k) + ' (' + formatDeviation(minRow.pop) + ', ' + signedPct(minRow.pct, 2) + '%)'],
      ['Overall range', (maxRow.pct - minRow.pct).toFixed(2) + '% (' + Math.round(maxRow.pop - minRow.pop).toLocaleString() + ' people)'],
      ['Outside ±' + tol + '%', outside + ' of ' + popRows.length + ' districts'],
    ];
    lines.forEach(function(l) {
      var r = document.createElement('div');
      r.className = 'stats-row';
      var a = document.createElement('span'), b = document.createElement('span');
      a.textContent = l[0];
      b.className = 'stats-n';
      b.textContent = l[1];
      r.appendChild(a);
      r.appendChild(b);
      summary.appendChild(r);
    });
    var NS = 'http://www.w3.org/2000/svg', n = popRows.length;
    var scale = Math.max(tol * 1.25, Math.abs(maxRow.pct), Math.abs(minRow.pct), 0.01);
    chart.setAttribute('viewBox', '0 0 ' + n + ' 100');
    var mid = 50, per = 50 / scale;
    function line(y, dash, opacity) {
      var el = document.createElementNS(NS, 'line');
      el.setAttribute('x1', 0); el.setAttribute('x2', n); el.setAttribute('y1', y); el.setAttribute('y2', y);
      el.setAttribute('stroke', '#ffffff'); el.setAttribute('stroke-opacity', opacity);
      el.setAttribute('stroke-width', 1); el.setAttribute('vector-effect', 'non-scaling-stroke');
      if (dash) el.setAttribute('stroke-dasharray', '4 3');
      return el;
    }
    popRows.forEach(function(r, i) {
      var h = Math.abs(r.pct) * per, rect = document.createElementNS(NS, 'rect');
      rect.setAttribute('x', i + 0.1); rect.setAttribute('width', 0.8);
      rect.setAttribute('y', r.pct >= 0 ? mid - h : mid);
      rect.setAttribute('height', Math.max(h, 0.4));
      rect.setAttribute('fill', r.out ? '#e5534b' : '#5b9bd5');
      rect.setAttribute('data-i', i);
      chart.appendChild(rect);
    });
    chart.appendChild(line(mid, false, 0.6));
    if (tol > 0) {
      chart.appendChild(line(mid - tol * per, true, 0.5));
      chart.appendChild(line(mid + tol * per, true, 0.5));
    }
    readout.textContent = 'Hover a bar to see its district. Red bars are outside the tolerance.';
  }
  document.getElementById('pop-chart').addEventListener('mouseover', function(e) {
    var i = e.target.getAttribute && e.target.getAttribute('data-i');
    var r = i === null || i === undefined ? null : popRows[parseInt(i, 10)];
    if (!r) return;
    document.getElementById('pop-readout').textContent = districtLabel(r.k) + ': ' + r.pop.toLocaleString() + ' people (' +
      formatDeviation(r.pop) + ', ' + signedPct(r.pct, 2) + '%)' + (r.out ? ' — outside tolerance' : '');
  });
  document.getElementById('pop-chart').addEventListener('mouseleave', function() {
    document.getElementById('pop-readout').textContent = 'Hover a bar to see its district. Red bars are outside the tolerance.';
  });
  popTolInput.addEventListener('input', renderPopulationEquality);

  // ============================================================================
  // Compactness and county splits
  // Measures how compact each district is and how many counties it splits.
  // ============================================================================
  var shapeToken = 0;
  var COMPACT_NOTE = 'The higher the number, the more compact the district is. Note that compact districts are not inherently more fair, and vice versa.';
  var compactRows = [];
  var compactSort = 'pp';

  function minEnclosingCircle(pts) {
    var p = pts.slice().sort(function(a, b) { return a[0] - b[0] || a[1] - b[1]; });
    function cross(o, a, b) { return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]); }
    var hull = p;
    if (p.length > 3) {
      var lo = [], up = [], i;
      for (i = 0; i < p.length; i++) {
        while (lo.length >= 2 && cross(lo[lo.length - 2], lo[lo.length - 1], p[i]) <= 0) lo.pop();
        lo.push(p[i]);
      }
      for (i = p.length - 1; i >= 0; i--) {
        while (up.length >= 2 && cross(up[up.length - 2], up[up.length - 1], p[i]) <= 0) up.pop();
        up.push(p[i]);
      }
      hull = lo.slice(0, -1).concat(up.slice(0, -1));
    }
    function inside(c, q) { return Math.hypot(q[0] - c.x, q[1] - c.y) <= c.r * (1 + 1e-9) + 1e-9; }
    function two(a, b) { return { x: (a[0] + b[0]) / 2, y: (a[1] + b[1]) / 2, r: Math.hypot(a[0] - b[0], a[1] - b[1]) / 2 }; }
    function three(a, b, c) {
      var d = 2 * (a[0] * (b[1] - c[1]) + b[0] * (c[1] - a[1]) + c[0] * (a[1] - b[1]));
      if (Math.abs(d) < 1e-12) {
        var best = two(a, b), t = two(a, c), u = two(b, c);
        if (t.r > best.r) best = t;
        if (u.r > best.r) best = u;
        return best;
      }
      var a2 = a[0] * a[0] + a[1] * a[1], b2 = b[0] * b[0] + b[1] * b[1], c2 = c[0] * c[0] + c[1] * c[1];
      var x = (a2 * (b[1] - c[1]) + b2 * (c[1] - a[1]) + c2 * (a[1] - b[1])) / d;
      var y = (a2 * (c[0] - b[0]) + b2 * (a[0] - c[0]) + c2 * (b[0] - a[0])) / d;
      return { x: x, y: y, r: Math.hypot(a[0] - x, a[1] - y) };
    }
    var c = null;
    for (var i2 = 0; i2 < hull.length; i2++) {
      if (c && inside(c, hull[i2])) continue;
      c = { x: hull[i2][0], y: hull[i2][1], r: 0 };
      for (var j = 0; j < i2; j++) {
        if (inside(c, hull[j])) continue;
        c = two(hull[i2], hull[j]);
        for (var m = 0; m < j; m++) if (!inside(c, hull[m])) c = three(hull[i2], hull[j], hull[m]);
      }
    }
    return c;
  }

  function compactnessGeom(k) {
    var g = districtGeomCache[k];
    if (g && g.rings && g.rings.length) return g;
    if (typeof polygonClipping === 'undefined') return null;
    var list = [];
    for (var i = 0; i < shapes.length; i++) {
      var s = shapes[i];
      if (s.districtId !== k) continue;
      list.push(s);
    }
    if (!list.length) return null;
    if (!BORDERS_BY_UNIT && pieceVertexCount(list) > CHEAP_MIN_VERTICES) return null;
    var saved = list.map(function(s) { return s.drawSelf; });
    var out = null;
    try { out = buildDistrictGeom(k, list); } catch (err) { out = null; }
    list.forEach(function(s, j) { s.drawSelf = saved[j]; });
    return out && out.rings && out.rings.length ? out : null;
  }

  function compactnessOf(k) {
    var g = compactnessGeom(k);
    if (!g) return null;
    var area = 0, perim = 0, pts = [];
    g.rings.forEach(function(r) {
      var ring = r.lods[0], a = ringArea(ring);
      area += r.outer ? a : -a;
      for (var i = 0; i + 1 < ring.length; i++) {
        perim += Math.hypot(ring[i + 1][0] - ring[i][0], ring[i + 1][1] - ring[i][1]);
        if (r.outer) pts.push(ring[i]);
      }
    });
    if (!(area > 0) || !(perim > 0) || pts.length < 3) return null;
    var c = minEnclosingCircle(pts);
    return { pp: Math.min(1, 4 * Math.PI * area / (perim * perim)), reock: c && c.r > 0 ? Math.min(1, area / (Math.PI * c.r * c.r)) : null };
  }

  function renderShapeStats() {
    var box = document.getElementById('stats-compact');
    box.innerHTML = '';
    box.appendChild(statsHeading('h4', 'Compactness'));
    box.appendChild(statsHeading('div', COMPACT_NOTE));
    box.appendChild(statsHeading('div', 'Calculating…'));
    var token = ++shapeToken, k = 1, rows = [];
    renderCountySplits();
    function step() {
      if (token !== shapeToken) return;
      var t0 = Date.now();
      while (k <= districtCount && Date.now() - t0 < 40) {
        var c = compactnessOf(k);
        rows.push({ k: k, pp: c ? c.pp : null, reock: c ? c.reock : null });
        k++;
      }
      if (k <= districtCount) { setTimeout(step, 0); return; }
      compactRows = rows;
      paintCompactness();
    }
    setTimeout(step, 0);
  }

  function paintCompactness() {
    var box = document.getElementById('stats-compact');
    box.innerHTML = '';
    box.appendChild(statsHeading('h4', 'Compactness'));
    box.appendChild(statsHeading('div', COMPACT_NOTE));
    function avg(key) {
      var v = compactRows.filter(function(r) { return r[key] !== null; });
      return v.length ? v.reduce(function(a, r) { return a + r[key]; }, 0) / v.length : null;
    }
    var fmt = function(v) { return v === null ? '—' : v.toFixed(3); };
    var ap = avg('pp'), ar = avg('reock');
    var r1 = document.createElement('div'), r2 = document.createElement('div');
    r1.className = r2.className = 'stats-row';
    r1.innerHTML = '<span>Average Polsby-Popper</span><span class="stats-n">' + fmt(ap) + '</span>';
    r2.innerHTML = '<span>Average Reock</span><span class="stats-n">' + fmt(ar) + '</span>';
    box.appendChild(r1);
    box.appendChild(r2);
    box.appendChild(statsHeading('div', 'Ranked most to least compact. Click a column to re-rank.'));
    var sorted = compactRows.slice().sort(function(a, b) {
      if (a[compactSort] === null && b[compactSort] === null) return a.k - b.k;
      if (a[compactSort] === null) return 1;
      if (b[compactSort] === null) return -1;
      return b[compactSort] - a[compactSort] || a.k - b.k;
    });
    var wrap = document.createElement('div');
    wrap.className = 'stats-scroll';
    var table = document.createElement('table');
    table.className = 'stats-table';
    var head = document.createElement('thead'), hr = document.createElement('tr');
    [['', null], ['District', null], ['Polsby-Popper', 'pp'], ['Reock', 'reock']].forEach(function(c) {
      var th = document.createElement('th');
      th.textContent = c[0];
      if (c[1]) {
        if (c[1] === compactSort) th.className = 'on';
        th.addEventListener('click', function() { compactSort = c[1]; paintCompactness(); });
      }
      hr.appendChild(th);
    });
    head.appendChild(hr);
    table.appendChild(head);
    var body = document.createElement('tbody');
    sorted.forEach(function(r, i) {
      var tr = document.createElement('tr');
      [i + 1, districtLabel(r.k), fmt(r.pp), fmt(r.reock)].forEach(function(v) {
        var td = document.createElement('td');
        td.textContent = v;
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
    table.appendChild(body);
    wrap.appendChild(table);
    box.appendChild(wrap);
  }

  function renderCountySplits() {
    var saved = statsPercent;
    statsPercent = splitsPercent;
    try { paintCountySplits(); } finally { statsPercent = saved; }
  }
  function paintCountySplits() {
    var box = document.getElementById('stats-splits');
    box.innerHTML = '';
    box.appendChild(statsHeading('h4', 'County Splits'));
    var byCounty = {};
    for (var i = 0; i < shapes.length; i++) {
      var s = shapes[i];
      if (s.districtId === null || !(s.pop > 0)) continue;
      var c = byCounty[s.county] || (byCounty[s.county] = {});
      c[s.districtId] = (c[s.districtId] || 0) + s.pop;
    }
    var names = Object.keys(byCounty), split = [], three = 0;
    names.forEach(function(name) {
      var n = Object.keys(byCounty[name]).length;
      if (n > 1) split.push({ name: name, n: n });
      if (n > 2) three++;
    });
    split.sort(function(a, b) { return b.n - a.n || (a.name < b.name ? -1 : 1); });
    var total = names.length;
    box.appendChild(statsRow('Counties Split into 2+ Districts', split.length, null, total));
    box.appendChild(statsRow('Counties Split into 3+ Districts', three, null, total));
    box.appendChild(statsRow('Counties Kept Whole', total - split.length, null, total));
    if (split.length) {
      box.appendChild(statsHeading('div', 'Counties Split the Most'));
      split.slice(0, 8).forEach(function(s) { box.appendChild(statsRow(s.name + ' County', s.n, null, null)); });
    }
    box.appendChild(statsHeading('div', 'Counted by populated units.'));
  }
  document.getElementById('stats-display').addEventListener('change', function() {
    statsPercent = this.value === 'percent';
    renderMajorityStats();
    renderPresidentialStats();
  });
  var splitsPercent = false;
  document.getElementById('stats-splits-display').addEventListener('change', function() {
    splitsPercent = this.value === 'percent';
    renderCountySplits();
  });

  function districtLeanFor(race) {
    return loadGeometry().then(function() { return fetchRaceRecords(race); }).then(function(records) {
      var acc = {};
      for (var k = 1; k <= districtCount; k++) acc[k] = { k: k, dem: 0, rep: 0, other: 0, margin: null };
      for (var i = 0; i < records.length; i++) {
        var r = records[i], s = shapesIndex[r.county + '|' + r.precinct];
        if (!s || s.districtId === null) continue;
        var a = acc[s.districtId];
        if (!a) continue;
        a.dem += r.dem;
        a.rep += r.rep;
        a.other += r.other;
      }
      var rows = [];
      for (var d = 1; d <= districtCount; d++) {
        var row = acc[d], all = row.dem + row.rep + row.other;   // the lead as a share of all the votes
        row.margin = row.dem + row.rep > 0 ? (row.dem - row.rep) / all : null;
        rows.push(row);
      }
      return rows;
    });
  }

  function renderDistrictLean(recompute) {
    var empty = document.getElementById('lean-empty'), readout = document.getElementById('lean-readout');
    var race = raceByKey(statsRaceKey);
    if (!race || districtCount < 1) {
      leanChart.innerHTML = '';
      document.getElementById('lean-flip').hidden = true;
      document.getElementById('lean-axis').hidden = true;
      document.getElementById('lean-summary').textContent = '';
      empty.hidden = false;
      empty.textContent = !race ? 'No elections are loaded yet.' : 'Create some districts first, then their lean will show here.';
      return;
    }
    empty.hidden = true;
    if (!recompute && leanRows && leanRowsRaceKey === race.key) { paintLean(race, leanRows); return; }
    var token = ++leanToken;
    leanChart.innerHTML = '';
    document.getElementById('lean-flip').hidden = true;
    readout.textContent = 'Loading…';
    districtLeanFor(race).then(function(rows) {
      if (token !== leanToken) return;
      leanRows = rows;
      leanRowsRaceKey = race.key;
      paintLean(race, rows);
    }).catch(function(err) {
      if (token === leanToken) readout.textContent = 'Could not load this election: ' + err.message;
    });
  }

  function paintLean(race, rows) {
    var sorted = rows.slice();
    sorted.sort(function(a, b) {
      if (a.margin === null && b.margin === null) return a.k - b.k;
      if (a.margin === null) return 1;
      if (b.margin === null) return -1;
      return (a.margin - b.margin) || (a.k - b.k);
    });
    leanShown = sorted;
    leanChart.innerHTML = '';
    leanChart.style.gap = sorted.length <= 100 ? '1px' : '0';
    var frag = document.createDocumentFragment(), nDem = 0, nRep = 0, nEven = 0, nNone = 0;
    var demHex = race.demColor || DEFAULT_DEM_HEX, repHex = race.repColor || DEFAULT_REP_HEX;
    var demRgb = hexToRgb(demHex), repRgb = hexToRgb(repHex);
    sorted.forEach(function(r, i) {
      var el = document.createElement('div');
      el.className = 'lean-sliver';
      el.setAttribute('data-i', i);
      el.style.background = r.margin === null ? NODATA_FILL :
        lerpColor(Math.min(Math.abs(r.margin) / DISTRICT_LEAN_SCALE, 1), r.margin > 0 ? demRgb : repRgb);
      frag.appendChild(el);
      if (r.margin === null) nNone++; else if (r.margin > 0) nDem++; else if (r.margin < 0) nRep++; else nEven++;
    });
    leanChart.appendChild(frag);
    document.getElementById('lean-axis').hidden = false;
    var flip = document.getElementById('lean-flip');
    if (nRep > 0 && nDem > 0) {
      flip.style.left = ((nRep + nEven / 2) / sorted.length * 100) + '%';
      document.getElementById('lean-flip-label').textContent = 'EVEN';
      flip.hidden = false;
    } else {
      flip.hidden = true;
    }
    var axisRep = document.getElementById('lean-axis-rep'), axisDem = document.getElementById('lean-axis-dem');
    axisRep.textContent = '← ' + race.repShort;
    axisRep.className = '';
    axisRep.style.color = repHex;
    axisRep.style.fontWeight = '600';
    axisDem.textContent = race.demShort + ' →';
    axisDem.className = '';
    axisDem.style.color = demHex;
    axisDem.style.fontWeight = '600';
    document.getElementById('lean-readout').textContent = leanReadoutDefault;
    document.getElementById('lean-summary').textContent = nDem + ' lean ' + race.demShort + ' · ' + nRep + ' lean ' +
      race.repShort + (nEven ? ' · ' + nEven + ' even' : '') + (nNone ? ' · ' + nNone + ' with no votes' : '') +
      ' · ' + sorted.length + ' districts';
  }

  leanChart.addEventListener('mouseover', function(e) {
    var el = e.target.closest ? e.target.closest('.lean-sliver') : null;
    var race = raceByKey(statsRaceKey);
    if (!el || !race) return;
    var r = leanShown[parseInt(el.getAttribute('data-i'), 10)];
    if (!r) return;
    var lean = r.margin === null ? 'no votes' : (race.threeWay ? leaderName(r, race) : (r.margin >= 0 ? race.demShort : race.repShort)) + ' +' + Math.abs(r.margin * 100).toFixed(1) + ' pts';
    document.getElementById('lean-readout').textContent = districtLabel(r.k) + ': ' + lean + '  (' +
      race.demShort + ' ' + r.dem.toLocaleString() + ' · ' + race.repShort + ' ' + r.rep.toLocaleString() + ')';
  });
  leanChart.addEventListener('mouseleave', function() {
    document.getElementById('lean-readout').textContent = leanReadoutDefault;
  });

  document.getElementById('nav-stats').addEventListener('click', openStats);
  document.getElementById('stats-back').addEventListener('click', closeStats);
  statsRaceSelect.addEventListener('change', function() {
    statsRaceKey = statsRaceSelect.value;
    renderDistrictLean(true);
  });
  document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape' && !statsPage.hidden) closeStats();
    if (e.key === 'Escape' && !pstatsPage.hidden) closePrecinctStats();
  });

  // ============================================================================
  // Precinct statistics
  // Shows how each type of precinct voted in a chosen election, as a table and charts.
  // ============================================================================
  var pstatsPage = document.getElementById('pstats-page');
  var pstatsRaceSelect = document.getElementById('pstats-race');
  var pstatsRaceKey = null;
  var pstatsToken = 0;
  var PSTATS_TYPES = ['eth_white', 'eth_black', 'eth_hisp', 'eth_asian', 'eth_native', 'eth_pacific'];

  function openPrecinctStats() {
    closePanel();
    closeStats();
    pstatsPage.hidden = false;
    pstatsUpdateTitle();
    pstatsDemoYear = demoYear;
    pstatsDemoSelect.value = pstatsDemoYear;
    if (!pstatsRaceKey || !raceByKey(pstatsRaceKey)) {
      var def = cardRace();
      pstatsRaceKey = def ? def.key : (allRaces[0] ? allRaces[0].key : null);
    }
    syncPstatsPickers();
    pstatsSyncFilter();   // the map's districts may have changed since the page was last open
    renderPrecinctStats();
  }

  var pstatsYearSelect = document.getElementById('pstats-year');
  var pstatsTypeSelect = document.getElementById('pstats-type');
  var PSTATS_TYPE_ORDER = ['President', 'Senate', 'Governor', 'U.S. House (Combined)', 'More Statewide Races', 'U.S. House (Separate)', 'State Senate', __LOWER_CHAMBER_LIST__];
  function pstatsDistrictRace(r) { return r.group === 'more' && r.moreGroup !== 'statewide'; }
  function pstatsType(r) {
    if (r.group === 'more') {
      return r.moreGroup === 'statewide' ? 'More Statewide Races' : r.moreGroup === 'senate' ? 'State Senate' :
        r.moreGroup === 'assembly' ? lowerChamber() : 'U.S. House (Separate)';
    }
    var k = r.key.split('-')[0];
    return k === 'president' ? 'President' : (k === 'senate' || r.key.indexOf('us-senate') === 0) ? 'Senate' : k === 'governor' ? 'Governor' :
      k === 'house' ? 'U.S. House (Combined)' : r.label;
  }
  function pstatsTypeRank(t) {
    var i = PSTATS_TYPE_ORDER.indexOf(t);
    return i === -1 ? PSTATS_TYPE_ORDER.length : i;
  }
  function pstatsOptionLabel(r) {
    if (pstatsDistrictRace(r)) {
      if (r.chip) return 'District ' + r.chip;
      var n = parseInt(r.label, 10);
      return n ? 'District ' + n : r.label;
    }
    return r.label;
  }
  function pstatsFill(sel, items, value) {
    sel.innerHTML = '';
    items.forEach(function(it) {
      var o = document.createElement('option');
      o.value = it.v;
      o.textContent = it.t;
      sel.appendChild(o);
    });
    sel.value = value;
  }
  function pstatsRacesIn(year, type) {
    return allRaces.filter(function(r) { return r.year === year && (type === undefined || pstatsType(r) === type); });
  }
  function syncPstatsPickers() {
    var race = raceByKey(pstatsRaceKey);
    if (!race) {
      pstatsYearSelect.innerHTML = '';
      pstatsTypeSelect.innerHTML = '';
      pstatsRaceSelect.innerHTML = '';
      pstatsRaceSelect.hidden = true;
      return;
    }
    var years = [];
    allRaces.forEach(function(r) { if (years.indexOf(r.year) === -1) years.push(r.year); });
    years.sort().reverse();
    pstatsFill(pstatsYearSelect, years.map(function(y) { return { v: y, t: y }; }), race.year);
    var types = [];
    pstatsRacesIn(race.year).forEach(function(r) { var t = pstatsType(r); if (types.indexOf(t) === -1) types.push(t); });
    types.sort(function(a, b) { return pstatsTypeRank(a) - pstatsTypeRank(b); });
    var type = pstatsType(race);
    pstatsFill(pstatsTypeSelect, types.map(function(t) { return { v: t, t: t }; }), type);
    var same = pstatsRacesIn(race.year, type);
    pstatsRaceSelect.hidden = same.length < 2;
    pstatsRaceSelect.setAttribute('aria-label', pstatsDistrictRace(race) ? 'District' : race.group === 'more' ? 'Office' : 'Race');
    pstatsFill(pstatsRaceSelect, same.map(function(r) { return { v: r.key, t: pstatsOptionLabel(r) }; }), race.key);
  }
  function pstatsChoose(year, type) {
    var cur = raceByKey(pstatsRaceKey), curLabel = cur ? cur.label : null;
    var pool = pstatsRacesIn(year, type);
    if (!pool.length) {
      pool = pstatsRacesIn(year).sort(function(a, b) { return pstatsTypeRank(pstatsType(a)) - pstatsTypeRank(pstatsType(b)); }).slice(0, 1);
    }
    var pick = pool.filter(function(r) { return r.label === curLabel; })[0] || pool[0];
    if (!pick) return;
    pstatsRaceKey = pick.key;
    syncPstatsPickers();
    renderPrecinctStats();
  }
  pstatsYearSelect.addEventListener('change', function() { pstatsChoose(pstatsYearSelect.value, pstatsTypeSelect.value); });
  pstatsTypeSelect.addEventListener('change', function() { pstatsChoose(pstatsYearSelect.value, pstatsTypeSelect.value); });
  function closePrecinctStats() { pstatsPage.hidden = true; }

  var pstatsDemoKind = 'eth';
  var PSTATS_EDU_GROUPS = [
    { key: 'edu_noncoll', label: 'Non-College' },
    { key: 'edu_coll', label: 'College+' },
  ];
  function pstatsUpdateTitle() {
    document.getElementById('pstats-title').textContent = capFirst(geoUnit(true)) + ' by ' + (pstatsDemoKind === 'edu' ? 'Education' : pstatsDemoKind === 'inc' ? 'Median Household Income' : pstatsDemoKind === 'dens' ? 'Population Density' : pstatsDemoKind === 'age' ? 'Age' : pstatsDemoKind === 'orig' ? 'Place of Origin' : pstatsDemoKind === 'lang' ? 'Language' : pstatsDemoKind === 'hous' ? 'Housing' : 'Ethnicity');
  }
  var PSTATS_EDU_LEVELS = [
    { key: 'edu_lths', label: 'Less Than High School' },
    { key: 'edu_hs', label: 'High School Graduate' },
    { key: 'edu_somecol', label: 'Some College' },
    { key: 'edu_bach', label: 'Bachelor’s Degree' },
    { key: 'edu_grad', label: 'Graduate Degree' },
  ];
  var PSTATS_ORIG_GROUPS = [
    { key: 'orig_instate', label: 'Born In-State' },
    { key: 'orig_outstate', label: 'Born Out-of-State' },
    { key: 'orig_foreign', label: 'Foreign Born' },
  ];
  var PSTATS_CITIZEN = { key: 'cit_yes', label: 'Citizen', share: 'cit_total' };
  var PSTATS_ENG_GROUPS = [
    { key: 'eng_vw', label: 'English Very Well' },
    { key: 'eng_lvw', label: 'English Less Than Very Well' },
  ];
  var PSTATS_LANG_GROUPS = [
    { key: 'lang_english', label: 'English at Home' },
    { key: 'lang_spanish', label: 'Spanish at Home' },
    { key: 'lang_indo', label: 'Other Indo-European at Home' },
    { key: 'lang_asian', label: 'Asian / Pacific Island at Home' },
    { key: 'lang_other', label: 'Other Language at Home' },
  ];
  var PSTATS_HV_GROUPS = [
    { key: 'hv_u250', label: 'Median Home Value Under $250K', band: [0, 250000], hv: true },
    { key: 'hv_250_500', label: 'Median Home Value $250K-$500K', band: [250000, 500000], hv: true },
    { key: 'hv_500_750', label: 'Median Home Value $500K-$750K', band: [500000, 750000], hv: true },
    { key: 'hv_750_1m', label: 'Median Home Value $750K-$1M', band: [750000, 1000000], hv: true },
    { key: 'hv_1m_2m', label: 'Median Home Value $1M-$2M', band: [1000000, 2000000], hv: true },
    { key: 'hv_2m', label: 'Median Home Value $2M+', band: [2000000, Infinity], hv: true },
  ];
  var PSTATS_TENURE_GROUPS = [
    { key: 'own_occ', label: 'Owner-Occupied' },
    { key: 'rent_occ', label: 'Renter-Occupied' },
  ];
  var PSTATS_AGE_GROUPS = [
    { key: 'age_u18', label: 'Under 18' },
    { key: 'age_18_29', label: '18–29' },
    { key: 'age_30_44', label: '30–44' },
    { key: 'age_45_64', label: '45–64' },
    { key: 'age_65', label: '65+' },
  ];
  var PSTATS_AGE_AVG = [
    { key: 'agavg_u18', label: 'Average Age Under 18', band: [0, 18], age: true },
    { key: 'agavg_18_29', label: 'Average Age 18–29', band: [18, 30], age: true },
    { key: 'agavg_30_44', label: 'Average Age 30–44', band: [30, 45], age: true },
    { key: 'agavg_45_64', label: 'Average Age 45–64', band: [45, 65], age: true },
    { key: 'agavg_65', label: 'Average Age 65+', band: [65, Infinity], age: true },
  ];
  var PSTATS_DENS_GROUPS = [
    { key: 'dens_low', label: 'Under 200 per km²', band: [0, 200], dens: true },
    { key: 'dens_mid', label: '200-1,000 per km²', band: [200, 1000.0000001], dens: true },
    { key: 'dens_high', label: 'Over 1,000 per km²', band: [1000.0000001, Infinity], dens: true },
  ];
  var PSTATS_DENS_DETAIL = [
    { key: 'dens_d1', label: 'Under 50 per km²', band: [0, 50], dens: true },
    { key: 'dens_d2', label: '50-200 per km²', band: [50, 200], dens: true },
    { key: 'dens_d3', label: '200-500 per km²', band: [200, 500], dens: true },
    { key: 'dens_d4', label: '500-1,000 per km²', band: [500, 1000.0000001], dens: true },
    { key: 'dens_d5', label: '1,000-2,000 per km²', band: [1000.0000001, 2000.0000001], dens: true },
    { key: 'dens_d6', label: 'Over 2,000 per km²', band: [2000.0000001, Infinity], dens: true },
  ];
  var PSTATS_INC_GROUPS = [
    { key: 'inc_lt50k', label: 'Under $50K', band: [0, 50000] },
    { key: 'inc_50_100k', label: 'Between $50K-$100K', band: [50000, 100000] },
    { key: 'inc_gt100k', label: 'Over $100K', band: [100000, Infinity] },
  ];
  var PSTATS_INC_DETAIL = [
    { key: 'inc_lt30k', label: 'Under $30K', band: [0, 30000] },
    { key: 'inc_30_50k', label: 'Between $30K-$50K', band: [30000, 50000] },
    { key: 'inc_50_75k', label: 'Between $50K-$75K', band: [50000, 75000] },
    { key: 'inc_75_100k', label: 'Between $75K-$100K', band: [75000, 100000] },
    { key: 'inc_100_200k', label: 'Between $100K-$200K', band: [100000, 200000] },
    { key: 'inc_gt200k', label: 'Over $200K', band: [200000, Infinity] },
  ];
  function pstatsGroupSets() {
    if (pstatsDemoKind === 'edu') return [PSTATS_EDU_GROUPS, PSTATS_EDU_LEVELS];
    if (pstatsDemoKind === 'inc') return [PSTATS_INC_GROUPS, PSTATS_INC_DETAIL];
    if (pstatsDemoKind === 'dens') return [PSTATS_DENS_GROUPS, PSTATS_DENS_DETAIL];
    if (pstatsDemoKind === 'age') return [PSTATS_AGE_GROUPS, PSTATS_AGE_AVG];
    if (pstatsDemoKind === 'orig') return [PSTATS_ORIG_GROUPS, [PSTATS_CITIZEN]];
    if (pstatsDemoKind === 'lang') return [PSTATS_ENG_GROUPS, PSTATS_LANG_GROUPS];
    if (pstatsDemoKind === 'hous') return [PSTATS_HV_GROUPS, PSTATS_TENURE_GROUPS];
    return [ETH_GROUPS.filter(function(g) { return PSTATS_TYPES.indexOf(g.key) !== -1; }), [PSTATS_NONWHITE]];
  }
  var PSTATS_NONWHITE = { key: 'eth_nonwhite', label: 'Non-White', color: '#8a8f98', derived: true };
  function pstatsGroups() {
    return pstatsGroupSets().reduce(function(a, set) { return a.concat(set); }, []);
  }
  var pstatsMapStamp = 0, pstatsAggCache = {}, pstatsAggCacheStamp = -1, pstatsAggOrder = [], pstatsPiecesCache = null;
  function pstatsAggregate(records, race, collect) {
    var stamp = pstatsMapStamp + ':' + shapes.length;
    if (stamp !== pstatsAggCacheStamp) { pstatsAggCache = {}; pstatsAggOrder = []; pstatsAggCacheStamp = stamp; }
    var base = [race.key, vapKeyFor(race), pstatsDemoYear, demoYear, pstatsDemoKind, pstatsFilterKind, pstatsFilterValue].join('|');
    var hit = pstatsAggCache[base + '|1'] || (!collect && pstatsAggCache[base + '|0']);
    if (hit) return hit;
    var res = pstatsAggregateRaw(records, race, collect);
    pstatsAggCache[base + (collect ? '|1' : '|0')] = res;
    pstatsAggOrder.push(base + (collect ? '|1' : '|0'));
    while (pstatsAggOrder.length > 48) delete pstatsAggCache[pstatsAggOrder.shift()];
    return res;
  }
  function pstatsPieceUid(id, piece, j) {
    if (piece._puid === undefined) {
      var sig = piece._signature, h = 2166136261;
      if (sig) { for (var c = 0; c < sig.length; c++) { h ^= sig.charCodeAt(c); h = Math.imul(h, 16777619); } }
      piece._puid = sig ? (h >>> 0).toString(36) + '.' + sig.length : String(j);
    }
    return id + '|' + piece._puid;
  }
  // the names of the two sides in the block group stats: a race that has several candidates of a party (Alaska) is counted by party there
  function pstatsThree(r) { return !!r.threeWay && !r.partyLabels; }   // (counted by party, the third candidate is just part of "Other")
  function pstatsDem(r) { return r.partyLabels ? 'Democrats' : r.demShort; }
  function pstatsRep(r) { return r.partyLabels ? 'Republicans' : r.repShort; }
  function pstatsParty(r) {
    // a record with party totals (Alaska, where a race's sides are its top candidates): Democratic, Republican and everyone else, by party
    if (r.pd === undefined) return r;
    var total = r.dem + r.rep + r.other, pr = r.pr || 0, rest = Math.max(total - r.pd - pr, 0);
    return { county: r.county, precinct: r.precinct, dem: r.pd, rep: pr, other: rest, third: rest };
  }
  function pstatsAggregateRaw(records, race, collect) {
    var vapKey = vapKeyFor(race);
    var den = pstatsDemoYear === '2020' ? 'pop20' : 'pop', suffix = pstatsDemoYear === demoYear ? '' : '_20';
    if (pstatsDemoKind === 'edu') den = 'edu_total' + suffix;   // education is counted among people 25 and over
    if (pstatsDemoKind === 'inc') den = 'inc_total' + suffix;   // income is counted among households
    if (pstatsDemoKind === 'age') den = 'age_total' + suffix;
    if (pstatsDemoKind === 'orig') den = 'orig_total' + suffix;
    if (pstatsDemoKind === 'lang') den = 'lang_total' + suffix;
    if (pstatsDemoKind === 'hous') den = 'ten_total' + suffix;
    var sets = pstatsGroupSets(), groups = pstatsGroups();
    var blank = function() { return { n: 0, dem: 0, rep: 0, other: 0, third: 0, vap: 0 }; };
    var acc = {}, all = blank(), seen = {};
    groups.forEach(function(g) {
      acc['maj:' + g.key] = blank(); acc['maj:' + g.key]._key = 'maj:' + g.key;
      acc['plu:' + g.key] = blank(); acc['plu:' + g.key]._key = 'plu:' + g.key;
    });
    all._key = 'all'; acc['all'] = all;   // the whole state (or the filter) is a row too: the baseline row of the table can be charted
    var points = [], curPt = null;
    var add = function(a, r, isNew, s) {
      if (curPt && a._key) curPt.keys.push(a._key);
      a.dem += r.dem;
      a.rep += r.rep;
      a.other += r.other;
      a.third += r.third !== undefined ? r.third : r.other;
      if (isNew) { a.n++; a.vap += s[vapKey] || 0; }
    };
    var piecesOf;
    if (pstatsPiecesCache && pstatsPiecesCache.stamp === pstatsMapStamp + ':' + shapes.length) piecesOf = pstatsPiecesCache.map;
    else {
      piecesOf = {};
      for (var pi = 0; pi < shapes.length; pi++) {
        var ps = shapes[pi];
        if (ps._parent && ps._parent._id !== undefined) (piecesOf[ps._parent._id] = piecesOf[ps._parent._id] || []).push(ps);
      }
      pstatsPiecesCache = { stamp: pstatsMapStamp + ':' + shapes.length, map: piecesOf };
    }
    var pieceShares = function(list) {
      var w = list.map(function(p) { return (p.dem || 0) + (p.rep || 0) + (p.other || 0); });
      var sum = w.reduce(function(a, b) { return a + b; }, 0);
      if (!(sum > 0)) { w = list.map(function(p) { return p.pop || 0; }); sum = w.reduce(function(a, b) { return a + b; }, 0); }
      if (!(sum > 0)) { w = list.map(function() { return 1; }); sum = list.length; }
      return w.map(function(x) { return x / sum; });
    };
    var countUnit = function(s, r, uid) {
      if (!pstatsFilterPass(s)) return;
      var isNew = !seen[uid];
      seen[uid] = true;
      curPt = null;
      if (collect && isNew) { curPt = { uid: uid, dem: r.dem, rep: r.rep, other: r.other, vap: s[vapKey] || 0, keys: [] }; points.push(curPt); }
      add(all, r, isNew, s);
      var total = s[den];
      if (!(total > 0)) return;
      for (var si = 0; si < sets.length; si++) {
        if (sets[si][0].share) {
          var ct = s[sets[si][0].share + suffix] || 0;
          if (ct > 0 && (s[sets[si][0].key + suffix] || 0) / ct > 0.5) add(acc['maj:' + sets[si][0].key], r, isNew, s);
          continue;
        }
        if (sets[si][0].band) {
          var hh = s['inc_medhh' + suffix] || 0, med = hh > 0 ? (s['inc_medw' + suffix] || 0) / hh : 0;
          if (sets[si][0].hv) { var hvh = s['hv_medhh' + suffix] || 0; med = hvh > 0 ? (s['hv_medw' + suffix] || 0) / hvh : 0; }   // the unit's median home value
          if (sets[si][0].age) med = total > 0 ? (s['age_sum' + suffix] || 0) / total : 0;   // the unit's average age
          if (sets[si][0].dens) { var km2 = shapeKm2(s); med = km2 > 0 ? total / km2 : 0; }   // density: people per km2 (for the page's year)
          if (med >= 0 && (med > 0 || sets[si][0].dens)) {
            for (var bi = 0; bi < sets[si].length; bi++) {
              var bd = sets[si][bi].band;
              if (med >= bd[0] && med < bd[1]) { add(acc['maj:' + sets[si][bi].key], r, isNew, s); break; }
            }
          }
          continue;
        }
        if (sets[si][0].derived) {
          if (1 - (s['eth_white' + suffix] || 0) / total > 0.5) add(acc['maj:' + sets[si][0].key], r, isNew, s);
          continue;
        }
        var top = null, topV = 0;
        for (var gi = 0; gi < sets[si].length; gi++) {
          var v = s[sets[si][gi].key + suffix] || 0;
          if (v > topV) { topV = v; top = sets[si][gi]; }
        }
        if (top) add(acc[(topV / total > 0.5 ? 'maj:' : 'plu:') + top.key], r, isNew, s);
      }
    };
    for (var i = 0; i < records.length; i++) {
      var r = pstatsParty(records[i]), id = r.county + '|' + r.precinct, s = shapesIndex[id];
      if (!s || !((r.dem + r.rep + r.other) > 0)) continue;
      var pieces = piecesOf[id];
      if (pieces && pieces.length > 1) {
        var fr = pieceShares(pieces);
        for (var pj = 0; pj < pieces.length; pj++) {
          countUnit(pieces[pj], { dem: r.dem * fr[pj], rep: r.rep * fr[pj], other: r.other * fr[pj], third: (r.third !== undefined ? r.third : r.other) * fr[pj] }, pstatsPieceUid(id, pieces[pj], pj));
        }
      } else {
        countUnit(s, r, id);
      }
    }
    return { acc: acc, all: all, points: points };
  }
  function pstatsLighter(hex) {
    return 'rgb(' + hexToRgb(hex).map(function(v) { return Math.round(v + (255 - v) * 0.5); }).join(', ') + ')';
  }

  var pstatsTypeId = null, pstatsTypeLabel = '', pstatsChartToken = 0;
  var PSTATS_OTHER_HEX = '#8a8f98';
  function pstatsSvg(name, attrs, text) {
    var e = document.createElementNS('http://www.w3.org/2000/svg', name);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function pstatsMatchup(r) {
    if (pstatsThree(r)) return 'D vs R vs I';   // three candidates can't be compared on the charts or against other elections
    var dn = r.demName || '', rn = r.repName || '';
    var noD = /^No /.test(dn), noR = /^No /.test(rn);
    if (noD || noR) return noD && noR ? 'No candidates' : noD ? 'No Dem' : 'No Rep';
    var a = /\((\w+)\)$/.exec(dn), b = /\((\w+)\)$/.exec(rn);
    if (!a || !b || (a[1] === 'D' && b[1] === 'R')) return null;
    return a[1] + ' vs ' + b[1];
  }
  function pstatsPartyColor(tag) { return tag === 'D' ? DEFAULT_DEM_HEX : tag === 'R' ? DEFAULT_REP_HEX : PSTATS_OTHER_HEX; }
  function pstatsMarginSides(r, a) {
    var dn = r.demName || '', rn = r.repName || '';
    var noD = /^No /.test(dn), noR = /^No /.test(rn);
    var la = /\((\w+)\)$/.exec(dn), lb = /\((\w+)\)$/.exec(rn);
    var A = { v: a.dem, tag: la ? la[1] : 'D', name: pstatsDem(r), slot: 'dem' }, B = { v: a.rep, tag: lb ? lb[1] : 'R', name: pstatsRep(r), slot: 'rep' };
    if ((noD && noR) || ((noD || noR) && !(a.other > 0))) return null;
    if (noD) A = { v: a.other, tag: 'I', name: 'Other', slot: 'other' };
    if (noR) B = { v: a.other, tag: 'I', name: 'Other', slot: 'other' };
    return A.tag === B.tag ? null : [A, B];
  }
  function pstatsSameParty(r) {
    var dn = r.demName || '', rn = r.repName || '';
    if (/^No /.test(dn) || /^No /.test(rn)) return false;
    var a = /\((\w+)\)$/.exec(dn), b = /\((\w+)\)$/.exec(rn);
    return !!a && !!b && a[1] === b[1];
  }
  function pstatsSlotColor(r, slot) {
    return slot === 'dem' ? ((!r.partyLabels && r.demColor) || DEFAULT_DEM_HEX) : slot === 'rep' ? ((!r.partyLabels && r.repColor) || DEFAULT_REP_HEX) : PSTATS_OTHER_HEX;
  }
  function pstatsMarginSidesAny(r, a) {
    var s = pstatsMarginSides(r, a);
    if (s || !pstatsSameParty(r)) return s;
    var A = { v: a.dem, tag: 'D', name: pstatsDem(r), slot: 'dem', color: pstatsSlotColor(r, 'dem') };
    var B = { v: a.rep, tag: 'R', name: pstatsRep(r), slot: 'rep', color: pstatsSlotColor(r, 'rep') };
    return String(A.name).localeCompare(String(B.name), undefined, { sensitivity: 'base' }) < 0 ? [B, A] : [A, B];
  }
  var pstatsDemoYear = '2024';
  var pstatsDemoSelect = document.getElementById('pstats-demo-year');
  pstatsDemoSelect.addEventListener('change', function() {
    pstatsDemoYear = pstatsDemoSelect.value === '2020' ? '2020' : '2024';
    renderPrecinctStats();
  });
  document.getElementById('pstats-demo-kind').addEventListener('change', function() {
    pstatsDemoKind = this.value === 'edu' || this.value === 'inc' || this.value === 'dens' || this.value === 'age' || this.value === 'orig' || this.value === 'lang' || this.value === 'hous' ? this.value : 'eth';
    pstatsTypeId = null;   // the rows (and so their ids) change with the demographic
    pstatsTypeLabel = '';
    pstatsUpdateTitle();
    renderPrecinctStats();
  });
  // ============================================================================
  // Location filter
  // Counts only the units in one county, city or district.
  // ============================================================================
  var pstatsFilterKindSelect = document.getElementById('pstats-filter-kind');
  var pstatsFilterValueSelect = document.getElementById('pstats-filter-value');
  var pstatsFilterKind = 'none', pstatsFilterValue = '';   // value '' = every county / city / district
  function pstatsFilterPass(s) {
    if (pstatsFilterKind === 'none' || pstatsFilterValue === '') return true;
    if (pstatsFilterKind === 'county') return s.county === pstatsFilterValue;
    if (pstatsFilterKind === 'city') return s.city === pstatsFilterValue;
    return s.districtId !== null && s.districtId !== undefined && String(s.districtId) === pstatsFilterValue;
  }
  function pstatsSyncFilter() {
    var noDistricts = !(districtCount >= 1);
    pstatsFilterKindSelect.querySelector('option[value="district"]').disabled = noDistricts;
    if (noDistricts && pstatsFilterKind === 'district') { pstatsFilterKind = 'none'; pstatsFilterValue = ''; }
    pstatsFilterKindSelect.value = pstatsFilterKind;
    pstatsFilterValueSelect.hidden = pstatsFilterKind === 'none';
    if (pstatsFilterKind === 'none') return;
    var kind = pstatsFilterKind, raceNow = raceByKey(pstatsRaceKey);
    var limit = raceNow && pstatsDistrictRace(raceNow) ? raceNow : null;
    var fill = function(allowed) {
      if (kind !== pstatsFilterKind || (limit && raceNow !== raceByKey(pstatsRaceKey))) return false;
      var items = [];
      if (kind === 'district') {
        for (var k = 1; k <= districtCount; k++) {
          if (allowed && !allowed.district[k]) continue;
          items.push({ v: String(k), t: districtNames[k] || ((currentState ? currentState.base : '__STATE_BASE__') + '-' + k) });   // custom name, else the ID used in exports (CA-12)
        }
      } else {
        var names = Object.keys(kind === 'county' ? shapesByCounty : shapesByCity).filter(Boolean).filter(function(n) {
          return !allowed || allowed[kind][n];
        }).sort();
        items = names.map(function(n) { return { v: n, t: kind === 'county' ? n + ' County' : n }; });
      }
      var reset = pstatsFilterValue !== '' && !items.some(function(it) { return it.v === pstatsFilterValue; });
      if (reset) pstatsFilterValue = '';
      pstatsFill(pstatsFilterValueSelect, [{ v: '', t: 'All ' + (kind === 'county' ? 'counties' : kind === 'city' ? 'cities' : 'districts') }].concat(items), pstatsFilterValue);
      return reset;
    };
    if (limit) {
      pstatsFill(pstatsFilterValueSelect, [{ v: '', t: 'Loading…' }], '');
      loadGeometry().then(function() { return fetchRaceRecords(limit); }).then(function(records) {
        var allowed = { county: {}, city: {}, district: {} }, piecesOf = {};
        for (var pi = 0; pi < shapes.length; pi++) {
          var ps = shapes[pi];
          if (ps._parent && ps._parent._id !== undefined) (piecesOf[ps._parent._id] = piecesOf[ps._parent._id] || []).push(ps);
        }
        records.forEach(function(r) {
          var id = r.county + '|' + r.precinct, s = shapesIndex[id];
          if (!s || !((r.dem + r.rep + r.other) > 0)) return;
          (piecesOf[id] && piecesOf[id].length > 1 ? piecesOf[id] : [s]).forEach(function(u) {
            if (u.county) allowed.county[u.county] = true;
            if (u.city) allowed.city[u.city] = true;
            if (u.districtId !== null && u.districtId !== undefined) allowed.district[u.districtId] = true;
          });
        });
        if (fill(allowed)) renderPrecinctStats();
      });
    } else {
      fill(null);
      loadGeometry().then(function() { fill(null); });
    }
  }
  pstatsFilterKindSelect.addEventListener('change', function() {
    pstatsFilterKind = this.value;
    pstatsFilterValue = '';
    pstatsSyncFilter();
    renderPrecinctStats();
  });
  pstatsFilterValueSelect.addEventListener('change', function() {
    pstatsFilterValue = this.value;
    renderPrecinctStats();
  });
  var pstatsChartMode = 'party';
  document.getElementById('pstats-chart-mode').addEventListener('change', function() {
    pstatsChartMode = this.value === 'margin' || this.value === 'turnout' || this.value === 'raw' ? this.value : 'party';
    renderPstatsChart();
  });
  function pstatsTurnoutColor(v) {
    var stops = POP_SCHEMES.pg.stops, t = Math.min(1, Math.max(0, v / 100)) * (stops.length - 1);
    var i = Math.min(stops.length - 2, Math.floor(t)), f = t - i, a = hexToRgb(stops[i]), b = hexToRgb(stops[i + 1]);
    return '#' + [0, 1, 2].map(function(c) { return Math.round(a[c] + (b[c] - a[c]) * f).toString(16).padStart(2, '0'); }).join('');
  }
  function pstatsSeries(race) {
    var type = pstatsType(race);
    var list = allRaces.filter(function(r) { return pstatsType(r) === type && (race.group !== 'more' || r.label === race.label); })
      .sort(function(a, b) { return parseInt(a.year, 10) - parseInt(b.year, 10); });
    var isSpecial = function(r) { return /special/i.test(r.label); };
    var byYear = {};
    list.forEach(function(r) {
      var cur = byYear[r.year];
      if (!cur || r.key === race.key || (cur.key !== race.key && isSpecial(cur) && !isSpecial(r))) byYear[r.year] = r;
    });
    return list.filter(function(r) { return byYear[r.year] === r; });
  }
  function renderPstatsChart() {
    var svg = document.getElementById('pstats-chart'), title = document.getElementById('pstats-chart-title');
    var legend = document.getElementById('pstats-chart-legend'), readout = document.getElementById('pstats-chart-readout');
    var race = raceByKey(pstatsRaceKey);
    var token = ++pstatsChartToken;
    svg.innerHTML = '';
    svg.setAttribute('hidden', '');   // an <svg> has no .hidden property, so the attribute is set directly
    legend.innerHTML = '';
    if (!race || !pstatsTypeId) {
      title.textContent = 'Results Over Time';
      readout.textContent = race ? 'Click a row in the table to chart how those ' + geoUnit(true) + ' voted over time.' : '';
      return;
    }
    var series = pstatsSeries(race);
    title.textContent = pstatsTypeLabel + ' ' + capFirst(geoUnit(true)) + ' · ' + pstatsType(race) +
      (race.group === 'more' ? ' · ' + pstatsOptionLabel(race) : '');
    readout.textContent = 'Loading…';
    loadGeometry().then(function() {
      return Promise.all(series.map(function(r) {
        return fetchRaceRecords(r).then(function(records) { return pstatsAggregate(records, r).acc[pstatsTypeId]; });
      }));
    }).then(function(rows) {
      if (token !== pstatsChartToken) return;
      var defaultReadout = '';
      readout.textContent = defaultReadout;
      var margin = pstatsChartMode === 'margin', turnout = pstatsChartMode === 'turnout', single = margin || turnout;
      var raw = pstatsChartMode === 'raw';
      var hasOther = !single && rows.some(function(a) { return a.other > 0; });
      (margin ? [['Democratic Lead', DEFAULT_DEM_HEX], ['Republican Lead', DEFAULT_REP_HEX]]
        : turnout ? []
        : [['Democratic', DEFAULT_DEM_HEX], ['Republican', DEFAULT_REP_HEX], ['Other', PSTATS_OTHER_HEX]]).forEach(function(it, li) {
        if (li === 2 && !hasOther) return;
        var item = document.createElement('span'), dot = document.createElement('span');
        dot.className = 'stats-dot';
        dot.style.background = it[1];
        item.appendChild(dot);
        item.appendChild(document.createTextNode(it[0]));
        legend.appendChild(item);
      });
      var W = 600, H = 316, L = 40, R = 8, T = 20, B = 62, plotW = W - L - R, plotH = H - T - B;
      svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
      var pts = rows.map(function(a, i) {
        var total = a.dem + a.rep + a.other;
        var sides = margin ? pstatsMarginSides(series[i], a) : null;
        var matchup = pstatsMatchup(series[i]);
        var threeWayShown = !!pstatsThree(series[i]) && !single;   // a D vs R vs I year still charts in the party and raw views: the third candidate is in "Other"
        var skip = turnout ? null : margin ? (sides ? null : matchup || 'Not charted') : threeWayShown ? null : matchup;
        return { race: series[i], a: a, total: total, skip: skip, sides: sides, note: skip || (turnout || threeWayShown ? matchup : null),
          bare: pstatsType(series[i]) === 'U.S. House (Combined)' && !single && !skip,
          vals: !(total > 0) || skip || (turnout && !(a.vap > 0)) ? null : turnout ? [total / a.vap * 100]
            : margin ? [(sides[0].v - sides[1].v) / total * 100]
            : raw ? [a.dem, a.rep, a.other]
            : [a.dem / total * 100, a.rep / total * 100, a.other / total * 100] };
      });
      var lo = 100, hi = margin ? -100 : 0;
      pts.forEach(function(p) {
        if (!p.vals) return;
        (hasOther || single ? p.vals : p.vals.slice(0, 2)).forEach(function(v) { lo = Math.min(lo, v); hi = Math.max(hi, v); });
      });
      var yMin = margin ? -100 : 0, yMax = 100, yStep = margin ? 50 : 20;
      (raw ? [] : margin ? [[-20, 20, 10], [-40, 40, 20], [-60, 60, 20]] : [[40, 60, 5], [30, 70, 10], [20, 80, 20]]).some(function(band) {
        if (lo < band[0] || hi > band[1]) return false;
        yMin = band[0]; yMax = band[1]; yStep = band[2];
        return true;
      });
      if (raw) {
        var rough = Math.max(hi, 1) / 5, pow10 = Math.pow(10, Math.floor(Math.log(rough) / Math.LN10));
        yStep = [1, 2, 5, 10].map(function(m) { return m * pow10; }).filter(function(s) { return s >= rough; })[0];
        yMin = 0;
        yMax = Math.max(1, Math.ceil(hi / yStep)) * yStep;
      }
      if (turnout) yStep = 10;
      var strongAt = margin ? 0 : turnout ? 50 : yMin;
      var y = function(v) { return T + plotH - (Math.min(yMax, Math.max(yMin, v)) - yMin) / (yMax - yMin) * plotH; };
      for (var g = yMin; g <= yMax; g += yStep) {
        svg.appendChild(pstatsSvg('line', { x1: L, x2: W - R, y1: y(g), y2: y(g), stroke: 'rgba(255,255,255,' + (g === strongAt ? 0.3 : 0.1) + ')', 'stroke-width': 1 }));
        svg.appendChild(pstatsSvg('text', { x: L - 6, y: y(g) + 3.5, 'text-anchor': 'end', 'font-size': 10, fill: 'rgba(255,255,255,0.5)' },
          raw ? (g >= 1e6 ? +(g / 1e6).toFixed(2) + 'M' : g >= 1e3 ? +(g / 1e3).toFixed(2) + 'K' : String(g)) : !margin ? g + '%' : g === 0 ? 'Even' : (g > 0 ? 'D+' : 'R+') + Math.abs(g)));
      }
      var years = pts.map(function(p) { return parseInt(p.race.year, 10); });
      var yr0 = years[0], yr1 = years[years.length - 1], padX = 36;
      var xAt = function(i) { return yr1 > yr0 ? L + padX + (years[i] - yr0) / (yr1 - yr0) * (plotW - 2 * padX) : L + plotW / 2; };
      var live = [];
      pts.forEach(function(p, i) { if (p.vals) live.push(i); });
      var lineColors = [DEFAULT_DEM_HEX, DEFAULT_REP_HEX, PSTATS_OTHER_HEX], SURFACE = '#27282d';
      var cross = pstatsSvg('line', { y1: T, y2: T + plotH, stroke: 'rgba(255,255,255,0.35)', 'stroke-width': 1, visibility: 'hidden' });
      svg.appendChild(cross);
      var labelAbove = {};
      live.forEach(function(i) {
        var v = pts[i].vals, order = (hasOther ? [0, 1, 2] : [0, 1]).sort(function(a, b) { return v[b] - v[a]; }), m = {};
        if (single) { labelAbove[i] = { 0: turnout || v[0] >= 0 }; return; }   // a lead is written on its own side of the Even line
        m[order[0]] = true;
        m[order[order.length - 1]] = false;
        if (order.length === 3) m[order[1]] = (y(v[order[1]]) - y(v[order[0]])) >= (y(v[order[2]]) - y(v[order[1]]));
        labelAbove[i] = m;
      });
      var marginColor = function(i) {
        if (turnout) return pstatsTurnoutColor(pts[i].vals[0]);
        var mv = pts[i].vals[0], side = pts[i].sides[mv >= 0 ? 0 : 1];
        return lerpColor(Math.min(Math.abs(mv) / (DISTRICT_LEAN_SCALE * 100), 1), hexToRgb(pstatsPartyColor(side.tag)));
      };
      (single ? [0] : [2, 1, 0]).forEach(function(j) {   // Other first, so the two party lines are drawn over it
        if (j === 2 && !hasOther) return;
        if (single) {
          var mid = turnout ? 50 : 0;   // the value drawn white: Even, or a 50% turnout
          var defs = pstatsSvg('defs', {});
          svg.appendChild(defs);
          for (var si = 0; si + 1 < live.length; si++) {
            var ia = live[si], ib = live[si + 1], va = pts[ia].vals[0], vb = pts[ib].vals[0];
            var gx1 = xAt(ia), gy1 = y(va), gx2 = xAt(ib), gy2 = y(vb), gid = 'pstats-grad-' + si;
            var grad = pstatsSvg('linearGradient', { id: gid, gradientUnits: 'userSpaceOnUse', x1: gx1, y1: gy1, x2: gx2, y2: gy2 });
            grad.appendChild(pstatsSvg('stop', { offset: 0, 'stop-color': marginColor(ia) }));
            if ((va > mid && vb < mid) || (va < mid && vb > mid)) {
              grad.appendChild(pstatsSvg('stop', { offset: Math.abs(va - mid) / (Math.abs(va - mid) + Math.abs(vb - mid)), 'stop-color': turnout ? pstatsTurnoutColor(50) : '#ffffff' }));
            }
            grad.appendChild(pstatsSvg('stop', { offset: 1, 'stop-color': marginColor(ib) }));
            defs.appendChild(grad);
            svg.appendChild(pstatsSvg('line', { x1: gx1, y1: gy1, x2: gx2, y2: gy2, stroke: 'url(#' + gid + ')', 'stroke-width': 2.5, 'stroke-linecap': 'round' }));
          }
        } else if (live.length > 1) {
          svg.appendChild(pstatsSvg('polyline', { fill: 'none', stroke: lineColors[j], 'stroke-width': 2,
            'stroke-linejoin': 'round', 'stroke-linecap': 'round',
            points: live.map(function(i) { return xAt(i).toFixed(1) + ',' + y(pts[i].vals[j]).toFixed(1); }).join(' ') }));
        }
        live.forEach(function(i) {
          var v = pts[i].vals, px = xAt(i), py = y(v[j]);
          var lead = margin ? pts[i].sides[v[0] >= 0 ? 0 : 1] : null;
          svg.appendChild(pstatsSvg('circle', { cx: px, cy: py, r: 4.5, fill: single ? marginColor(i) : lineColors[j], stroke: SURFACE, 'stroke-width': 2 }));
          var above = labelAbove[i][j];
          svg.appendChild(pstatsSvg('text', { x: px, y: above ? py - 9 : py + 17, 'text-anchor': 'middle', 'font-size': 10.5,
            fill: 'rgba(255,255,255,0.85)' }, turnout ? v[0].toFixed(1) + '%' : raw ? Math.round(v[j]).toLocaleString() : !margin ? v[j].toFixed(1) : v[0] === 0 ? 'Even' : lead.tag + '+' + Math.abs(v[0]).toFixed(1)));
        });
      });
      pts.forEach(function(p, i) {
        var r = p.race, cx = xAt(i);
        if (!p.vals && !p.skip) {
          svg.appendChild(pstatsSvg('text', { x: cx, y: T + plotH - 8, 'text-anchor': 'middle', 'font-size': 10, fill: 'rgba(255,255,255,0.4)' }, 'no votes'));
        }
        svg.appendChild(pstatsSvg('text', { x: cx, y: H - B + 34, 'text-anchor': 'middle', 'font-size': 11.5, 'font-weight': 600,
          fill: p.skip ? 'rgba(255,255,255,0.55)' : '#ffffff' }, r.year));
        var names = pstatsSvg('text', { x: cx, y: H - B + 49, 'text-anchor': 'middle', 'font-size': 9.5, fill: 'rgba(255,255,255,0.5)' },
          p.bare ? 'D vs R' : p.note ? p.note : undefined);   // the combined House: every year is D vs R (vs other), so it just says so
        if (!p.note && !p.bare) {
          var sideA = p.sides ? p.sides[0] : { tag: 'D', name: pstatsDem(r) }, sideB = p.sides ? p.sides[1] : { tag: 'R', name: pstatsRep(r) };
          names.appendChild(pstatsSvg('tspan', { fill: pstatsPartyColor(sideA.tag), 'font-weight': 600 }, sideA.name));
          names.appendChild(pstatsSvg('tspan', {}, ' / '));
          names.appendChild(pstatsSvg('tspan', { fill: pstatsPartyColor(sideB.tag), 'font-weight': 600 }, sideB.name));
        }
        svg.appendChild(names);
        var left = i > 0 ? (xAt(i - 1) + cx) / 2 : L, right = i < pts.length - 1 ? (cx + xAt(i + 1)) / 2 : W - R;
        var hit = pstatsSvg('rect', { x: left, y: T, width: right - left, height: plotH + B, fill: 'transparent' });
        hit.addEventListener('mouseenter', function() {
          cross.setAttribute('x1', cx);
          cross.setAttribute('x2', cx);
          cross.setAttribute('visibility', 'visible');
          if (p.skip) { readout.textContent = r.year + ' ' + r.label + ': ' + p.skip + ' (' + r.demName + ' and ' + r.repName + '), so it is not charted.'; return; }
          if (!p.vals) { readout.textContent = r.year + ' ' + r.label + ': no votes in these ' + geoUnit(true) + '.'; return; }
          if (turnout) {
            readout.textContent = r.year + ' ' + r.label + ': ' + p.vals[0].toFixed(1) + '% turnout  (' + Math.round(p.total).toLocaleString() + ' votes from ' +
              Math.round(p.a.vap).toLocaleString() + ' voting-age residents in ' + p.a.n.toLocaleString() + ' ' + geoUnit(true) + ')';
            return;
          }
          if (margin) {
            var mv = p.vals[0], sA = p.sides[0], sB = p.sides[1];
            readout.textContent = r.year + ' ' + r.label + ': ' + (mv === 0 ? 'Even' : (mv > 0 ? sA : sB).name + ' +' + Math.abs(mv).toFixed(1) + ' pts') +
              '  (' + sA.name + ' ' + (sA.v / p.total * 100).toFixed(1) + '% · ' + sB.name + ' ' + (sB.v / p.total * 100).toFixed(1) + '%, ' +
              Math.round(p.total).toLocaleString() + ' votes in ' + p.a.n.toLocaleString() + ' ' + geoUnit(true) + ')';
            return;
          }
          if (raw) {
            readout.textContent = r.year + ' ' + r.label + ': ' + pstatsDem(r) + ' ' + Math.round(p.vals[0]).toLocaleString() + ' · ' + pstatsRep(r) + ' ' +
              Math.round(p.vals[1]).toLocaleString() + (p.a.other > 0 ? ' · Other ' + Math.round(p.vals[2]).toLocaleString() : '') + '  (' +
              Math.round(p.total).toLocaleString() + ' votes in ' + p.a.n.toLocaleString() + ' ' + geoUnit(true) + ')';
            return;
          }
          readout.textContent = r.year + ' ' + r.label + ': ' + pstatsDem(r) + ' ' + p.vals[0].toFixed(1) + '% · ' + pstatsRep(r) + ' ' + p.vals[1].toFixed(1) + '%' +
            (p.a.other > 0 ? ' · Other ' + p.vals[2].toFixed(1) + '%' : '') + '  (' + Math.round(p.total).toLocaleString() + ' votes in ' +
            p.a.n.toLocaleString() + ' ' + geoUnit(true) + ')';
        });
        hit.addEventListener('mouseleave', function() { cross.setAttribute('visibility', 'hidden'); readout.textContent = defaultReadout; });
        svg.appendChild(hit);
      });
      svg.removeAttribute('hidden');
    }).catch(function(err) {
      if (token !== pstatsChartToken) return;
      readout.textContent = 'Could not load: ' + err.message;
    });
  }

  // ============================================================================
  // Scatter chart
  // Plots every counted unit as a dot, colored by who won it.
  // ============================================================================
  var pstatsPoints = [], pstatsPointsRace = null;
  var pstatsXMode = 'margin', pstatsYMode = 'turnout', pstatsXRace = '', pstatsYRace = '';
  var pstatsOtherCache = {}, pstatsOtherLoading = {};   // other election key -> its units' results, by unit
  function pstatsIsStatewide(r) { return r.group !== 'more' || r.moreGroup === 'statewide'; }
  function pstatsShiftChoices(race) {
    if (!race || pstatsMatchup(race)) return [];
    return allRaces.filter(function(r) {
      if (r.key === race.key || pstatsMatchup(r)) return false;
      if (pstatsIsStatewide(race)) return pstatsIsStatewide(r);
      return !pstatsIsStatewide(r) && pstatsType(r) === pstatsType(race) && r.label === race.label;   // the same district
    }).sort(function(a, b) { return parseInt(b.year, 10) - parseInt(a.year, 10); });
  }
  function pstatsChoiceLabel(r) {
    return r.year + ' ' + (pstatsDistrictRace(r) ? pstatsType(r) + ' ' + pstatsOptionLabel(r) : r.label);
  }
  function pstatsDefaultShiftKey(race, choices) {
    var want = race.year === '2020' && pstatsType(race) === 'President' ? '2016' : '2020';
    var pres = choices.filter(function(r) { return r.year === want && pstatsType(r) === 'President'; })[0];
    if (pres) return pres.key;
    var earlier = choices.filter(function(r) { return parseInt(r.year, 10) < parseInt(race.year, 10); })[0];
    return earlier ? earlier.key : (choices[0] ? choices[0].key : '');
  }
  function pstatsSyncScatterControls(race) {
    var choices = pstatsShiftChoices(race);
    var xm = document.getElementById('pstats-x-mode'), ym = document.getElementById('pstats-y-mode');
    var xr = document.getElementById('pstats-x-race'), yr = document.getElementById('pstats-y-race');
    var items = choices.map(function(r) { return { v: r.key, t: pstatsChoiceLabel(r) }; });
    var fallback = function(cur) {
      if (choices.some(function(r) { return r.key === cur; })) return cur;
      return pstatsDefaultShiftKey(race, choices);
    };
    if (!choices.length) { pstatsXMode = 'margin'; pstatsYMode = 'turnout'; }
    pstatsXRace = fallback(pstatsXRace);
    pstatsYRace = fallback(pstatsYRace);
    xm.options[1].disabled = ym.options[1].disabled = !choices.length;
    xm.value = pstatsXMode;
    ym.value = pstatsYMode;
    pstatsFill(xr, items, pstatsXRace);
    pstatsFill(yr, items, pstatsYRace);
    xr.hidden = pstatsXMode !== 'shift';
    yr.hidden = pstatsYMode !== 'shift';
  }
  document.getElementById('pstats-x-mode').addEventListener('change', function() {
    pstatsXMode = this.value === 'shift' ? 'shift' : 'margin';
    if (pstatsXMode === 'shift') { pstatsXRace = ''; pstatsSyncScatterControls(raceByKey(pstatsRaceKey)); }   // starts on the default election
    document.getElementById('pstats-x-race').hidden = pstatsXMode !== 'shift';
    drawPstatsScatter();
  });
  document.getElementById('pstats-y-mode').addEventListener('change', function() {
    pstatsYMode = this.value === 'shift' ? 'shift' : 'turnout';
    if (pstatsYMode === 'shift') { pstatsYRace = ''; pstatsSyncScatterControls(raceByKey(pstatsRaceKey)); }
    document.getElementById('pstats-y-race').hidden = pstatsYMode !== 'shift';
    drawPstatsScatter();
  });
  document.getElementById('pstats-x-race').addEventListener('change', function() { pstatsXRace = this.value; drawPstatsScatter(); });
  document.getElementById('pstats-y-race').addEventListener('change', function() { pstatsYRace = this.value; drawPstatsScatter(); });
  function pstatsLoadOther(key) {
    if (pstatsOtherCache[key] || pstatsOtherLoading[key]) return;
    var r2 = raceByKey(key);
    if (!r2) { pstatsOtherCache[key] = {}; return; }
    pstatsOtherLoading[key] = true;
    var stamp = pstatsOtherStamp;
    loadGeometry().then(function() { return fetchRaceRecords(r2); }).then(function(records) {
      var byUid = {};
      pstatsAggregate(records, r2, true).points.forEach(function(p) { byUid[p.uid] = p; });
      return byUid;
    }).catch(function() { return {}; }).then(function(byUid) {
      delete pstatsOtherLoading[key];
      if (stamp !== pstatsOtherStamp) return;   // the page's data changed meanwhile
      pstatsOtherCache[key] = byUid;
      drawPstatsScatter();
    });
  }
  var pstatsOtherStamp = 0;
  function drawPstatsScatter() {
    var cv = document.getElementById('pstats-scatter'), note = document.getElementById('pstats-scatter-note');
    var ctx = cv.getContext('2d'), CW = cv.width, CH = cv.height, S = CW / 600;   // drawn in a 600 x 360 space
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, CW, CH);
    document.getElementById('pstats-scatter-title').textContent = 'Plot of ' + capFirst(geoUnit(true));
    cv.style.display = pstatsPointsRace && pstatsTypeId ? 'block' : 'none';
    if (!pstatsPointsRace || !pstatsTypeId) {
      note.textContent = pstatsPointsRace ? 'Click a row in the table to plot those ' + geoUnit(true) + '.' : '';
      return;
    }
    var xShift = pstatsXMode === 'shift' && pstatsXRace, yShift = pstatsYMode === 'shift' && pstatsYRace;
    var waiting = false;
    [xShift ? pstatsXRace : '', yShift ? pstatsYRace : ''].forEach(function(k) {
      if (k && !pstatsOtherCache[k]) { waiting = true; pstatsLoadOther(k); }
    });
    if (waiting) { cv.style.display = 'none'; note.textContent = 'Loading…'; return; }
    ctx.scale(S, S);
    var L = 58, R = 24, T = 14, B = 42, W = 600, H = 360, pw = W - L - R, ph = H - T - B;
    var race = pstatsPointsRace;
    var sides = pstatsMarginSidesAny(race, { dem: 1, rep: 1, other: 1 });   // [right side, left side]; two of one party go alphabetically
    if (!sides && !xShift) {
      cv.style.display = 'none';
      note.textContent = 'This race has no two candidates to compare, so it cannot be plotted by margin.';
      return;
    }
    var otherLabel = function(k) { var r2 = raceByKey(k); return r2 ? pstatsChoiceLabel(r2) : ''; };
    var xName = xShift ? 'Margin Shift (' + pstatsChoiceLabel(race) + ' - ' + otherLabel(pstatsXRace) + ')' : pstatsChoiceLabel(race) + ' Margin';
    var yName = yShift ? 'Turnout Shift (' + pstatsChoiceLabel(race) + ' - ' + otherLabel(pstatsYRace) + ')' : pstatsChoiceLabel(race) + ' Turnout';
    var xHalf = xShift ? 50 : 100, xStep = xShift ? 10 : 25;
    var yMin = yShift ? -50 : 0, yMax = yShift ? 50 : 100, yStep = yShift ? 10 : 20;
    var xAt = function(m) { return L + (Math.min(xHalf, Math.max(-xHalf, m)) + xHalf) / (2 * xHalf) * pw; };
    var yAt = function(t) { return T + ph - (Math.min(yMax, Math.max(yMin, t)) - yMin) / (yMax - yMin) * ph; };
    ctx.font = '10px "IBM Plex Sans", sans-serif';
    ctx.textAlign = 'center';
    for (var gx = -xHalf; gx <= xHalf; gx += xStep) {
      if (gx !== 0) {   // the Even line is drawn last, over the dots
        ctx.strokeStyle = 'rgba(255,255,255,0.1)';
        ctx.beginPath(); ctx.moveTo(xAt(gx), T); ctx.lineTo(xAt(gx), T + ph); ctx.stroke();
      }
      ctx.fillStyle = 'rgba(255,255,255,0.5)';
      ctx.fillText(gx === 0 ? 'Even' : xShift ? (gx > 0 ? 'D+' : 'R+') + Math.abs(gx) : '+' + Math.abs(gx), xAt(gx), T + ph + 14);
    }
    ctx.textAlign = 'right';
    for (var gy = yMin; gy <= yMax; gy += yStep) {
      ctx.strokeStyle = gy === yMin ? 'rgba(255,255,255,0.3)' : 'rgba(255,255,255,0.1)';
      ctx.beginPath(); ctx.moveTo(L, yAt(gy)); ctx.lineTo(L + pw, yAt(gy)); ctx.stroke();
      ctx.fillStyle = 'rgba(255,255,255,0.5)';
      ctx.fillText(yShift ? (gy > 0 ? '+' : '') + gy + '%' : gy + '%', L - 6, yAt(gy) + 3.5);
    }
    var fitFont = function(text, maxW) {
      var size = 11;
      ctx.font = '600 ' + size + 'px "IBM Plex Sans", sans-serif';
      while (size > 7 && ctx.measureText(text).width > maxW) { size -= 0.5; ctx.font = '600 ' + size + 'px "IBM Plex Sans", sans-serif'; }
    };
    ctx.fillStyle = 'rgba(255,255,255,0.75)';
    ctx.textAlign = 'center';
    if (!xShift && sides) {
      var leftTxt = '← ' + sides[1].name, rightTxt = sides[0].name + ' →', gap = 14;
      var fs = 11, rowW = function() {
        ctx.font = '600 ' + fs + 'px "IBM Plex Sans", sans-serif';
        return ctx.measureText(leftTxt).width + ctx.measureText(xName).width + ctx.measureText(rightTxt).width + 2 * gap;
      };
      while (fs > 7 && rowW() > pw) fs -= 0.5;
      var total = rowW(), x0 = L + pw / 2 - total / 2, yRow = H - 8;
      ctx.textAlign = 'left';
      ctx.fillStyle = pstatsSlotColor(race, sides[1].slot);
      ctx.fillText(leftTxt, x0, yRow);
      ctx.fillStyle = 'rgba(255,255,255,0.75)';
      ctx.fillText(xName, x0 + ctx.measureText(leftTxt).width + gap, yRow);
      ctx.fillStyle = pstatsSlotColor(race, sides[0].slot);
      ctx.fillText(rightTxt, x0 + total - ctx.measureText(rightTxt).width, yRow);
      ctx.textAlign = 'center';
    } else {
      fitFont(xName, pw);
      ctx.fillText(xName, L + pw / 2, H - 8);
    }
    ctx.fillStyle = 'rgba(255,255,255,0.75)';   // (the candidate name on the right of the X label left its colour behind)
    ctx.save();
    ctx.translate(13, T + ph / 2);
    ctx.rotate(-Math.PI / 2);
    fitFont(yName, ph);
    ctx.fillText(yName, 0, 0);
    ctx.restore();
    ctx.font = '10px "IBM Plex Sans", sans-serif';
    var marginOf = function(p, plain) {
      var t = p.dem + p.rep + p.other;
      if (!(t > 0)) return null;
      var a = plain || !sides ? p.dem : p[sides[0].slot], b = plain || !sides ? p.rep : p[sides[1].slot];
      return (a - b) / t * 100;
    };
    var turnoutOf = function(p) { var t = p.dem + p.rep + p.other; return t > 0 && p.vap > 0 ? t / p.vap * 100 : null; };
    var xOther = xShift ? pstatsOtherCache[pstatsXRace] : null, yOther = yShift ? pstatsOtherCache[pstatsYRace] : null;
    var dots = [];
    pstatsPoints.forEach(function(p) {
      var m = marginOf(p), x = m, y;
      if (m === null) return;
      if (xShift) { var q = xOther[p.uid], m2 = q ? marginOf(q, true) : null; if (m2 === null) return; x = m - m2; }
      var t = turnoutOf(p);
      if (t === null) return;
      y = t;
      if (yShift) { var q2 = yOther[p.uid], t2 = q2 ? turnoutOf(q2) : null; if (t2 === null) return; y = t - t2; }
      dots.push({ x: x, y: y, m: m, on: !!pstatsTypeId && p.keys.indexOf(pstatsTypeId) !== -1 });
    });
    var demRgb = hexToRgb(pstatsSlotColor(race, sides ? sides[0].slot : 'dem')), repRgb = hexToRgb(pstatsSlotColor(race, sides ? sides[1].slot : 'rep'));
    var shown = 0, R_DOT = 1;
    [false, true].forEach(function(pass) {
      dots.forEach(function(d) {
        if (d.on !== pass) return;
        if (pass) shown++;
        ctx.fillStyle = pass ? lerpColor(Math.min(Math.abs(d.m) / 100, 1), d.m >= 0 ? demRgb : repRgb) : 'rgba(120, 124, 132, 0.2)';
        ctx.beginPath(); ctx.arc(xAt(d.x), yAt(d.y), R_DOT, 0, 6.2832); ctx.fill();
      });
    });
    ctx.strokeStyle = '#ffffff';
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(xAt(0), T); ctx.lineTo(xAt(0), T + ph); ctx.stroke();
    if (yShift) { ctx.beginPath(); ctx.moveTo(L, yAt(0)); ctx.lineTo(L + pw, yAt(0)); ctx.stroke(); }   // no change in turnout
    note.textContent = shown.toLocaleString() + ' ' + pstatsTypeLabel + ' ' + geoUnit(true) + ' selected of ' + dots.length.toLocaleString() +
      ' plotted; the rest are grey.';
  }

  function pstatsWarm(race, token) {
    var list = pstatsSeries(race).filter(function(r) { return r.key !== race.key; }), i = 0;
    (function next() {
      if (token !== pstatsToken || pstatsPage.hidden || i >= list.length) return;
      var r = list[i++];
      fetchRaceRecords(r).then(function(recs) { if (token === pstatsToken) pstatsAggregate(recs, r, true); })
        .catch(function() {}).then(function() { setTimeout(next, 30); });
    })();
  }
  function renderPrecinctStats() {
    var table = document.getElementById('pstats-table'), note = document.getElementById('pstats-note');
    var race = raceByKey(pstatsRaceKey);
    table.innerHTML = '';
    renderPstatsChart();
    pstatsSyncFilter();   // the places offered depend on the election (a single district's election offers only its own places)
    pstatsOtherCache = {}; pstatsOtherLoading = {}; pstatsOtherStamp++;   // the other elections' units depend on the filter and the map's pieces
    if (race) pstatsSyncScatterControls(race);
    if (!race) { pstatsPoints = []; pstatsPointsRace = null; drawPstatsScatter(); }
    if (!race) { note.textContent = 'No elections are loaded yet.'; return; }
    note.textContent = 'Loading…';
    var token = ++pstatsToken;
    loadGeometry().then(function() { return fetchRaceRecords(race); }).then(function(records) {
      if (token !== pstatsToken) return;
      var groups = pstatsGroups();
      var agg = pstatsAggregate(records, race, true), acc = agg.acc, all = agg.all;
      pstatsPoints = agg.points;
      pstatsPointsRace = race;
      drawPstatsScatter();

      var demColor = (!race.partyLabels && race.demColor) || DEFAULT_DEM_HEX, repColor = (!race.partyLabels && race.repColor) || DEFAULT_REP_HEX;
      var cell = function(tr, tag, text, color) {
        var c = document.createElement(tag);
        c.textContent = text;
        if (color) c.style.color = color;
        tr.appendChild(c);
        return c;
      };
      var pct = function(v, total) { return total > 0 ? (v / total * 100).toFixed(1) + '%' : '—'; };
      var head = document.createElement('tr');
      cell(head, 'th', '');
      cell(head, 'th', capFirst(geoUnit(true)));
      cell(head, 'th', pstatsDem(race), demColor);
      cell(head, 'th', pstatsRep(race), repColor);
      var otherColor = pstatsThree(race) ? (race.otherColor || PSTATS_OTHER_HEX) : null;
      if (race.hasOther) cell(head, 'th', pstatsThree(race) ? race.otherShort : 'Other', otherColor);
      if (pstatsThree(race)) cell(head, 'th', 'Other');   // minor candidates and write-ins, apart from the third candidate
      cell(head, 'th', 'Margin');
      cell(head, 'th', 'Votes');
      var thead = document.createElement('thead');
      thead.appendChild(head);
      table.appendChild(thead);

      var tbody = document.createElement('tbody');
      var addRow = function(id, label, dotColor, a, cls) {
        var tr = document.createElement('tr');
        if (cls) tr.className = cls;
        if (id === pstatsTypeId) tr.classList.add('on');
        tr.title = 'Click to chart these ' + geoUnit(true) + ' over time';
        tr.addEventListener('click', function() {
          pstatsTypeId = id;
          pstatsTypeLabel = label;
          Array.prototype.forEach.call(tbody.children, function(row) { row.classList.toggle('on', row === tr); });
          renderPstatsChart();
          drawPstatsScatter();
        });
        var first = document.createElement('td');
        if (dotColor) {
          var dot = document.createElement('span');
          dot.className = 'stats-dot';
          dot.style.background = dotColor;
          first.appendChild(dot);
        }
        first.appendChild(document.createTextNode(label));
        tr.appendChild(first);
        var total = a.dem + a.rep + a.other;
        cell(tr, 'td', a.n.toLocaleString() + ' (' + pct(a.n, all.n) + ')');
        cell(tr, 'td', pct(a.dem, total), total > 0 ? demColor : null);
        cell(tr, 'td', pct(a.rep, total), total > 0 ? repColor : null);
        var third3 = pstatsThree(race) ? Math.min(a.third || 0, a.other) : a.other;
        if (race.hasOther) cell(tr, 'td', pct(third3, total), pstatsThree(race) && total > 0 ? otherColor : null);
        if (pstatsThree(race)) cell(tr, 'td', pct(a.other - third3, total));
        if (total > 0 && pstatsThree(race)) {
          var ord = [[pstatsDem(race), a.dem, demColor], [pstatsRep(race), a.rep, repColor], [race.otherShort, third3, otherColor]]
            .sort(function(x, y) { return y[1] - x[1]; });
          var lead = (ord[0][1] - ord[1][1]) / total * 100;
          cell(tr, 'td', lead === 0 ? 'Tied' : ord[0][0] + ' +' + lead.toFixed(1), lead === 0 ? null : ord[0][2]).style.fontWeight = '600';
        } else if (total > 0) {
          var m = (a.dem - a.rep) / total * 100;
          cell(tr, 'td', m === 0 ? 'Tied' : (m > 0 ? pstatsDem(race) : pstatsRep(race)) + ' +' + Math.abs(m).toFixed(1),
            m === 0 ? null : (m > 0 ? demColor : repColor)).style.fontWeight = '600';
        } else {
          cell(tr, 'td', '—');
        }
        cell(tr, 'td', Math.round(total).toLocaleString());
        if (divideNext) {
          Array.prototype.forEach.call(tr.children, function(c) { c.style.borderTop = '2px solid #8a8f98'; });
          divideNext = false;
        }
        tbody.appendChild(tr);
      };
      var divideNext = false;
      addRow('all', pstatsFilterKind === 'none' || pstatsFilterValue === '' ? currentState.label : 'All in selection', null, all, 'pstats-base');
      divideNext = true;
      var isEdu = pstatsDemoKind !== 'eth';   // education and income groups have no map colors, so no dot
      pstatsGroupSets().forEach(function(set, si) {
        if (si > 0 && tbody.children.length) divideNext = true;
        set.forEach(function(g) {
          var maj = acc['maj:' + g.key], plu = acc['plu:' + g.key];
          if (maj.n > 0) addRow('maj:' + g.key, (g.band ? '' : 'Majority ') + g.label, isEdu ? null : g.color, maj);
          if (plu.n > 0) addRow('plu:' + g.key, 'Plurality ' + g.label, isEdu ? null : pstatsLighter(g.color), plu, 'pstats-sub');
        });
      });
      table.appendChild(tbody);
      note.textContent = '';
      pstatsWarm(race, token);
    }).catch(function(err) {
      if (token !== pstatsToken) return;
      table.innerHTML = '';
      note.textContent = 'Could not load: ' + err.message;
    });
  }

  document.getElementById('nav-pstats').addEventListener('click', openPrecinctStats);
  document.getElementById('pstats-back').addEventListener('click', closePrecinctStats);
  pstatsRaceSelect.addEventListener('change', function() {
    pstatsRaceKey = pstatsRaceSelect.value;
    renderPrecinctStats();
  });

  function exportMapFile(name, payload, liveShapes) {
    var copy = JSON.parse(JSON.stringify(payload));
    delete copy.sid;     // ids and timestamps belong to this computer / the website, not to the file
    delete copy.id;
    delete copy.updated;
    var features = liveShapes && geoProj && shapes.length ? buildDistrictFeatures() : [];
    saveGeoJSONFile(name, {
      type: 'FeatureCollection',
      name: name,
      civitas: { map: name, state: currentState ? currentState.key : null, districts: features.length, exported: new Date().toISOString(), mapFile: { format: 'civitas-map', version: 1, name: name, payload: copy } },
      features: features
    });
  }

  // ============================================================================
  // District helpers for map files
  // Looks up a district's id, name and an interior point for the import and export code.
  // ============================================================================
  function districtIdOf(props) {
    var keys = ['district', 'DISTRICT', 'District', 'id', 'ID', 'Id'];
    for (var i = 0; i < keys.length; i++) {
      var v = props[keys[i]];
      if (v === null || v === undefined || v === '') continue;
      var n = Number(v);
      if (isFinite(n) && n >= 1 && n <= 1000 && Math.floor(n) === n) return n;
    }
    return null;
  }
  function districtNameOf(props, id) {
    var keys = ['NAME', 'name', 'Name', 'district_name', 'DistrictName', 'DISTRICT_NAME', 'label', 'Label', 'title'];
    for (var i = 0; i < keys.length; i++) {
      var v = props[keys[i]];
      if (typeof v !== 'string' && typeof v !== 'number') continue;
      v = String(v).trim();
      if (!v || Number(v) === id || v === 'District ' + id) continue;
      return v.slice(0, 60);
    }
    return null;
  }
  function interiorPointOf(shape) {
    var ring = shape.rings[0], best = -1;
    for (var r = 0; r < shape.rings.length; r++) {
      var a = ringArea(shape.rings[r]);
      if (a > best) { best = a; ring = shape.rings[r]; }
    }
    var c = ringCentroid(ring);
    if (pointInRing(c.x, c.y, ring)) return c;
    var xs = [];
    for (var i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      var yi = ring[i][1], yj = ring[j][1];
      if ((yi > c.y) !== (yj > c.y)) xs.push((ring[j][0] - ring[i][0]) * (c.y - yi) / (yj - yi) + ring[i][0]);
    }
    xs.sort(function(p, q) { return p - q; });
    var from = 0, to = 0, widest = -1;
    for (var k = 0; k + 1 < xs.length; k += 2) {
      if (xs[k + 1] - xs[k] > widest) { widest = xs[k + 1] - xs[k]; from = xs[k]; to = xs[k + 1]; }
    }
    return widest >= 0 ? { x: (from + to) / 2, y: c.y } : c;
  }
  // ============================================================================
  // Exact borders for a preset
  // Stores a preset's exact borders with the map.
  // ============================================================================
  var PRESET_MIN_RING_AREA = 1;   // map units squared (~0.6 km2)
  function projectDistrictPolygons(doc) {
    var out = {};
    (doc.features || []).forEach(function(f) {
      var g = f && f.geometry, id = districtIdOf((f && f.properties) || {});
      if (!g || id === null || (g.type !== 'Polygon' && g.type !== 'MultiPolygon')) return;
      var polys = (g.type === 'Polygon' ? [g.coordinates] : g.coordinates).filter(function(poly) {
        return poly[0] && poly[0].length > 3 && Math.abs(ringArea(poly[0])) > 1e-12;
      });
      out[id] = polys.map(function(poly) {
        return poly.filter(function(r) { return r.length > 3; }).map(function(r) { return r.map(function(pt) { return geoProj.fwd(pt[0], pt[1]); }); });
      }).filter(function(poly) { return poly.length && ringArea(poly[0]) >= PRESET_MIN_RING_AREA; }).map(function(poly) {
        return poly.filter(function(r, i) { return i === 0 || ringArea(r) >= PRESET_MIN_RING_AREA; });
      });
    });
    return out;
  }
  function storePresetBorders(outlines, name) {
    var storedPolys = projectDistrictPolygons(outlines);
    var byD = {};
    shapes.forEach(function(s) { if (s.districtId !== null) (byD[s.districtId] = byD[s.districtId] || []).push(s); });
    var raw = { v: 2, d: {} };
    var onLand = landTester(shapes);
    Object.keys(storedPolys).forEach(function(k) {
      if (!byD[k]) return;
      var bigRing = null, bigArea = -1;
      storedPolys[k].forEach(function(poly) { var a = ringArea(poly[0]); if (a > bigArea) { bigArea = a; bigRing = poly[0]; } });
      var mid = bigRing ? ringCentroid(bigRing) : null;
      raw.d[k] = { s: districtSignature(byD[k]), l: encodeBorderLines(borderLinesOnLand(storedPolys[k], onLand)),
                   c: mid ? [Math.round(mid.x * 1000), Math.round(mid.y * 1000)] : null };
    });
    setImportedBorders(raw);
    setMapView(null);   // the borders are ready: show them
    var saved = readSavedMaps();
    if (saved[name]) {
      saved[name].borders = raw;
      delete saved[name].view;
      try { writeSavedMaps(saved); } catch (err) {}
    }
    saveDraft();
    recomputeDistricts();
  }

  // ============================================================================
  // Cutting split units along imported borders
  // Cuts the pieces of split units along an imported map's borders.
  // ============================================================================
  var TRIM_MIN_AREA = 25;   // map units squared (a unit's bounding box); smaller units are too small to show a gap
  function boxOfRings(rings) {
    var b = [Infinity, Infinity, -Infinity, -Infinity];
    rings.forEach(function(r) { r.forEach(function(pt) {
      if (pt[0] < b[0]) b[0] = pt[0]; if (pt[0] > b[2]) b[2] = pt[0];
      if (pt[1] < b[1]) b[1] = pt[1]; if (pt[1] > b[3]) b[3] = pt[1];
    }); });
    return b;
  }
  function clipRingToBox(ring, b) {
    var out = ring.length > 1 && ring[0][0] === ring[ring.length - 1][0] && ring[0][1] === ring[ring.length - 1][1] ? ring.slice(0, -1) : ring.slice();
    var sides = [[0, b[0], 1], [0, b[2], -1], [1, b[1], 1], [1, b[3], -1]];
    for (var s = 0; s < 4 && out.length; s++) {
      var ax = sides[s][0], lim = sides[s][1], sign = sides[s][2], next = [];
      for (var i = 0; i < out.length; i++) {
        var cur = out[i], prev = out[(i + out.length - 1) % out.length];
        var curIn = sign * (cur[ax] - lim) >= 0, prevIn = sign * (prev[ax] - lim) >= 0;
        if (curIn !== prevIn) {
          var t = (lim - prev[ax]) / (cur[ax] - prev[ax]);
          next.push(ax === 0 ? [lim, prev[1] + t * (cur[1] - prev[1])] : [prev[0] + t * (cur[0] - prev[0]), lim]);
        }
        if (curIn) next.push(cur);
      }
      out = next;
    }
    if (out.length < 3) return null;
    out.push(out[0]);
    return out;
  }
  function clipPolygonToBox(poly, b) {
    var outer = clipRingToBox(poly[0], b);
    if (!outer) return null;
    var rings = [outer];
    for (var h = 1; h < poly.length; h++) { var hole = clipRingToBox(poly[h], b); if (hole) rings.push(hole); }
    return rings;
  }
  function trimSignature(dist) {
    return fnv32(dist.join(',')).toString(36);
  }
  var ringBoxes = new WeakMap();
  function inMultiPolygon(x, y, mp) {
    for (var i = 0; i < mp.length; i++) {
      var rb = ringBoxes.get(mp[i][0]);
      if (!rb) { rb = boxOfRings([mp[i][0]]); ringBoxes.set(mp[i][0], rb); }
      if (x < rb[0] || x > rb[2] || y < rb[1] || y > rb[3]) continue;
      var ins = false;
      mp[i].forEach(function(r) { if (pointInRing(x, y, r)) ins = !ins; });
      if (ins) return true;
    }
    return false;
  }
  function trimSplitUnits(cutPolys, only, record) {
    return editor.trimPieces(function(groups, id, dist) {
      var keys = Array.from(groups.keys());
      if (keys.length < 2 || keys.indexOf('null') >= 0) return undefined;
      var rings = [];
      keys.forEach(function(k) { groups.get(k).forEach(function(poly) { rings.push(poly[0]); }); });
      var box = boxOfRings(rings);
      var signature = trimSignature(dist);
      try {
        var nearBy = {};
        if (only) {
          var entry = only[id];
          if (!entry || entry.s !== signature || !entry.c) return undefined;
          for (var kr = 0; kr < keys.length; kr++) {
            nearBy[keys[kr]] = (entry.c[keys[kr]] || []).map(function(packed) { return decodeBorderLines(packed); });
            if (!nearBy[keys[kr]].length) return undefined;
          }
        } else {
          if ((box[2] - box[0]) * (box[3] - box[1]) < TRIM_MIN_AREA) return undefined;
          var clipBox = [box[0] - 1, box[1] - 1, box[2] + 1, box[3] + 1];
          for (var ki = 0; ki < keys.length; ki++) {
            nearBy[keys[ki]] = (cutPolys[keys[ki]] || []).filter(function(c) {
              return c.box[0] <= box[2] && c.box[2] >= box[0] && c.box[1] <= box[3] && c.box[3] >= box[1];
            }).map(function(c) { return clipPolygonToBox(c.poly, clipBox); }).filter(function(poly) { return poly; });
            if (!nearBy[keys[ki]].length) return undefined;
          }
          var bad = 0, area = (box[2] - box[0]) * (box[3] - box[1]), N = Math.min(48, Math.max(24, Math.ceil(Math.sqrt(area) / 1)));
          for (var gx = 0; gx < N; gx++) for (var gy = 0; gy < N; gy++) {
            var sx = box[0] + (gx + 0.5) / N * (box[2] - box[0]), sy = box[1] + (gy + 0.5) / N * (box[3] - box[1]);
            for (var kj = 0; kj < keys.length; kj++) {
              if (!inMultiPolygon(sx, sy, groups.get(keys[kj]))) continue;
              if (!inMultiPolygon(sx, sy, nearBy[keys[kj]])) bad++;
              break;
            }
          }
          if (!bad || bad * area / (N * N) < 0.5) return undefined;   // under half a map unit squared out of place: not visible
        }
        var whole = polygonClipping.union.apply(null, keys.map(function(k) { return groups.get(k); }));
        var cut = new Map(), cutAll = [];
        for (var kc = 0; kc < keys.length; kc++) {
          var part = polygonClipping.intersection(whole, nearBy[keys[kc]]);
          if (!part.length) return undefined;
          cut.set(keys[kc], part);
          cutAll.push(part);
        }
        var left = polygonClipping.difference(whole, polygonClipping.union.apply(null, cutAll));
        var extra = {};
        left.forEach(function(poly) {
          var c = ringCentroid(poly[0]), home = null;
          if (!isFinite(c.x) || !isFinite(c.y)) c = { x: poly[0][0][0], y: poly[0][0][1] };
          keys.forEach(function(k) { if (home === null && inMultiPolygon(c.x, c.y, groups.get(k))) home = k; });
          if (home === null) {
            var most = -1;
            keys.forEach(function(k) {
              var a = 0; groups.get(k).forEach(function(pl) { a += ringArea(pl[0]); });
              if (a > most) { most = a; home = k; }
            });
          }
          (extra[home] = extra[home] || []).push([poly]);
        });
        keys.forEach(function(k) {
          if (extra[k]) cut.set(k, polygonClipping.union.apply(null, [cut.get(k)].concat(extra[k])));
        });
        if (record) {
          var packed = {};
          keys.forEach(function(k) { packed[k] = nearBy[k].map(function(poly) { return encodeBorderLines(poly); }); });
          record[id] = { s: signature, c: packed };
        }
        return cut;
      } catch (err) { return undefined; }
    });
  }
  async function trimImportedSplits() {
    var raw = importedBorders && importedBorders.raw;
    if (!editor || !raw || !raw.t || typeof polygonClipping === 'undefined') return;
    editor.notice('Trimming pieces to the district borders...', false, true);
    await new Promise(function(r) { setTimeout(r, 0); });
    if (trimSplitUnits(null, raw.t, null)) editor.sync();
    editor.notice('');
  }

  function importDistrictGeoJSON(doc, fileName) {
    var stateKey = stateKeyFor(homeStateSelect.value, homeGeoSelect.value);
    if (!stateKey) { alert('Pick a state and geography on the main menu first, then open the file.'); return; }
    var convert = overlayConverterFor(doc);
    var feats = [];
    (doc.features || []).forEach(function(f) {
      var g = f && f.geometry;
      if (!g || (g.type !== 'Polygon' && g.type !== 'MultiPolygon')) return;   // e.g. label points
      var validRing = function(r) { return Array.isArray(r) && r.length > 3 && r.every(function(pt) { return Array.isArray(pt) && isFinite(pt[0]) && isFinite(pt[1]) && Math.abs(pt[0]) <= 180 && Math.abs(pt[1]) <= 90; }) && Math.abs(ringArea(r)) > 1e-12; };
      var polys = (g.type === 'Polygon' ? [g.coordinates] : g.coordinates).map(function(poly) {
        return poly.map(function(r) { return convert ? r.map(function(pt) { return convert(pt[0], pt[1]); }) : r; });
      }).map(function(poly) {
        return validRing(poly[0]) ? poly.filter(validRing) : [];
      }).filter(function(poly) { return poly.length; });
      var rings = [];
      polys.forEach(function(poly) { poly.forEach(function(r) { rings.push(r); }); });
      if (rings.length) feats.push({ props: f.properties || {}, rings: rings, polys: polys });
    });
    if (!feats.length) { alert('That file has no district shapes in longitude/latitude (or a coordinate system Civitas can convert), so it cannot be placed on the map.'); return; }
    var ids = feats.map(function(f) { return districtIdOf(f.props); });
    var seen = {};
    var usable = ids.every(function(id) { if (id === null || seen[id]) return false; seen[id] = true; return true; });
    feats.forEach(function(f, i) { f.id = usable ? ids[i] : i + 1; });
    var names = {}, count = 0;
    feats.forEach(function(f) {
      count = Math.max(count, f.id);
      var nm = districtNameOf(f.props, f.id);
      if (nm) names[f.id] = nm;
    });
    if (count > 1000) { alert('That file has more than 1,000 districts, which is more than Civitas can open.'); return; }

    openMap(stateKey);
    loadGeometry().then(function() {
      var storedPolys = {};   // district -> its polygons in map coordinates, for the border stored with the map
      var districts = feats.map(function(f) {
        var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        var projected = f.polys.map(function(poly) {
          return poly.map(function(r) {
            return r.map(function(pt) {
              var p = geoProj.fwd(pt[0], pt[1]);
              if (p[0] < minX) minX = p[0];
              if (p[0] > maxX) maxX = p[0];
              if (p[1] < minY) minY = p[1];
              if (p[1] > maxY) maxY = p[1];
              return p;
            });
          });
        });
        storedPolys[f.id] = projected;
        var rings = [];
        projected.forEach(function(poly) { poly.forEach(function(r) { rings.push(r); }); });
        // each ring's own box: a district has many small island rings, which a point is almost never inside
        var rbb = rings.map(function(r) {
          var a = Infinity, b = Infinity, c = -Infinity, e = -Infinity;
          for (var i = 0; i < r.length; i++) {
            var q = r[i];
            if (q[0] < a) a = q[0];
            if (q[0] > c) c = q[0];
            if (q[1] < b) b = q[1];
            if (q[1] > e) e = q[1];
          }
          return [a, b, c, e];
        });
        return { id: f.id, rings: rings, rbb: rbb, bbox: [minX, minY, maxX, maxY] };
      });
      var CELL = 0.5;   // map units
      var gx0 = Infinity, gy0 = Infinity;
      districts.forEach(function(d) { gx0 = Math.min(gx0, d.bbox[0]); gy0 = Math.min(gy0, d.bbox[1]); });
      function cellKey(x, y) { return Math.floor((x - gx0) / CELL) * 100000 + Math.floor((y - gy0) / CELL); }
      var edgeCells = new Map();
      function markCell(ix, iy, di) {
        var key = ix * 100000 + iy, got = edgeCells.get(key);
        if (!got) edgeCells.set(key, [di]);
        else if (got.indexOf(di) < 0) got.push(di);
      }
      districts.forEach(function(dist, di) {
        dist.rings.forEach(function(ring) {
          for (var i = 0; i + 1 < ring.length; i++) {
            var x0 = ring[i][0], y0 = ring[i][1], x1 = ring[i + 1][0], y1 = ring[i + 1][1];
            var ix = Math.floor((x0 - gx0) / CELL), iy = Math.floor((y0 - gy0) / CELL);
            var ex = Math.floor((x1 - gx0) / CELL), ey = Math.floor((y1 - gy0) / CELL);
            markCell(ix, iy, di);
            var dx = x1 - x0, dy = y1 - y0, sx = dx > 0 ? 1 : -1, sy = dy > 0 ? 1 : -1;
            var tx = dx !== 0 ? (gx0 + (dx > 0 ? ix + 1 : ix) * CELL - x0) / dx : Infinity;
            var ty = dy !== 0 ? (gy0 + (dy > 0 ? iy + 1 : iy) * CELL - y0) / dy : Infinity;
            var tdx = dx !== 0 ? CELL / Math.abs(dx) : Infinity, tdy = dy !== 0 ? CELL / Math.abs(dy) : Infinity;
            for (var guard = Math.abs(ex - ix) + Math.abs(ey - iy) + 2; (ix !== ex || iy !== ey) && guard > 0; guard--) {
              if (tx < ty) { ix += sx; tx += tdx; } else { iy += sy; ty += tdy; }
              markCell(ix, iy, di);
            }
          }
        });
      });
      function inDistrict(dist, x, y) {
        var b = dist.bbox;
        if (x < b[0] || x > b[2] || y < b[1] || y > b[3]) return false;
        var inside = false;
        for (var r = 0; r < dist.rings.length; r++) {
          var rb = dist.rbb[r];
          if (x < rb[0] || x > rb[2] || y < rb[1] || y > rb[3]) continue;
          if (pointInRing(x, y, dist.rings[r])) inside = !inside;
        }
        return inside;
      }
      var lastHit = 0;
      function locateSlow(x, y) {
        for (var k = 0; k < districts.length; k++) {
          var d = (lastHit + k) % districts.length;
          if (inDistrict(districts[d], x, y)) { lastHit = d; return districts[d].id; }
        }
        return null;
      }
      var cellDistrict = new Map();
      function locate(x, y) {
        var key = cellKey(x, y), near = edgeCells.get(key);
        if (!near) {
          var hit = cellDistrict.get(key);
          if (hit === undefined) { hit = locateSlow(x, y); cellDistrict.set(key, hit); }
          return hit;
        }
        for (var k = 0; k < near.length; k++) if (inDistrict(districts[near[k]], x, y)) return districts[near[k]].id;
        return locateSlow(x, y);
      }
      var softCount = 0;
      function locateSoft(x, y) {
        var hit = locate(x, y);
        if (hit !== null) return hit;
        var radii = [0.01, 0.03];
        for (var ri = 0; ri < radii.length; ri++) {
          var votes = {}, best = null, most = 0;
          for (var a = 0; a < 8; a++) {
            var d = locate(x + radii[ri] * Math.cos(a * Math.PI / 4), y + radii[ri] * Math.sin(a * Math.PI / 4));
            if (d === null) continue;
            votes[d] = (votes[d] || 0) + 1;
            if (votes[d] > most) { most = votes[d]; best = d; }
          }
          if (best !== null) { softCount++; return best; }
        }
        return null;
      }
      var unitWord = currentState.geo === 'blockgroup' ? 'block groups' : 'precincts';
      var assignments = {}, blockOverrides = {}, list = unitList();
      var pointFiles = Promise.resolve(null);
      if (editor) {
        editor.notice('Placing every census block in its district...', false, true);
        pointFiles = editor.probe().then(function(ok) { return ok ? editor.blockPoints() : null; }).catch(function() { return null; });
      }
      var tick = function() { return new Promise(function(r) { setTimeout(r, 0); }); };
      var stage = function(text) { if (editor) editor.notice(text, false, true); console.log('[import] ' + text); };
      pointFiles.then(async function(files) {
        var seen = {}, t0 = Date.now();
        stage('Placing blocks in districts: 0 of ' + (files ? files.length : 0) + ' counties...');
        await tick();
        var done = 0;
        for (var fi = 0; fi < (files || []).length; fi++) {
          var f = files[fi];
          var at = 0;
          for (var u = 0; u < f.p.length; u++) {
            var n = f.n[u], ds = new Array(n), tally = {}, home = null, most = -1;
            for (var k = 0; k < n; k++) {
              var d = locateSoft(f.x[at + k], f.y[at + k]);
              ds[k] = d;
              if (d !== null) tally[d] = (tally[d] || 0) + f.s[at + k] + 1e-12;
            }
            Object.keys(tally).forEach(function(d) { if (tally[d] > most) { most = tally[d]; home = Number(d); } });
            if (n) seen[f.p[u]] = true;
            if (home !== null) assignments[f.p[u]] = home;
            var ov = {}, any = false;
            for (var j = 0; j < n; j++) {
              if (ds[j] !== null && ds[j] !== home) { ov[f.i[at + j] === 0 ? 'rem' : String(f.i[at + j]).padStart(15, '0')] = ds[j]; any = true; }
            }
            if (any) blockOverrides[f.p[u]] = ov;
            at += n;
          }
          done++;
          stage('Placing blocks in districts: ' + done + ' of ' + files.length + ' counties...');
          await tick();
        }
        console.log('[import] blocks placed in ' + ((Date.now() - t0) / 1000).toFixed(1) + 's; ' + Object.keys(blockOverrides).length + ' split units');
        list.forEach(function(u) {
          var key = u.county + '|' + u.precinct;
          if (seen[key] || !u.rings || !u.rings.length) return;
          var c = interiorPointOf(u), d = locateSoft(c.x, c.y);
          if (d !== null) assignments[key] = d;
        });
        console.log('[import] ' + softCount + ' blocks on a district line were placed with their neighbours');
        var placed = Object.keys(assignments).length;
        if (!placed) { alert('None of the ' + unitWord + ' of ' + currentState.label + ' fall inside the districts in that file. The file has to be for the state selected on the main menu.'); return; }
        var all = readSavedMaps();
        var base = String(doc.name || fileName.replace(/\.[^.]*$/, '') || 'Imported map').slice(0, 40);
        var name = base;
        for (var n = 2; all[name]; n++) name = base + ' (' + n + ')';
        var p = { id: allocateMapId(), updated: Date.now(), state: stateKey, count: count, mode: 'by-district', assignments: assignments, names: names, locked: {} };
        var splitIds = Object.keys(blockOverrides);
        if (splitIds.length) p.blockOverrides = blockOverrides;
        all[name] = p;
        try { writeSavedMaps(all); } catch (err) { alert('Could not save the imported map: ' + err.message); return; }
        renderHomeSavedList();
        var quick = Object.assign({}, p);
        delete quick.blockOverrides;
        stage('Opening the map...');
        await tick();
        await applySavedPayload(name, quick);
        if (splitIds.length && editor) {
          stage('Splitting ' + splitIds.length.toLocaleString() + ' ' + unitWord + ' along district lines: 0%');
          var t1 = Date.now();
          await editor.restore(p, function(doneCount, total) {
            stage('Splitting ' + total.toLocaleString() + ' ' + unitWord + ' along district lines: ' + Math.round(doneCount / total * 100) + '%');
          });
          console.log('[import] split units built in ' + ((Date.now() - t1) / 1000).toFixed(1) + 's');
        }
        if (editor && splitIds.length) {
          stage('Checking the pieces along district lines...');
          await tick();
          var movedPieces = editor.reviewPieces(function(d, polys) {
            var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
            polys.forEach(function(poly) { poly[0].forEach(function(pt) {
              if (pt[0] < minX) minX = pt[0]; if (pt[0] > maxX) maxX = pt[0];
              if (pt[1] < minY) minY = pt[1]; if (pt[1] > maxY) maxY = pt[1];
            }); });
            var pieceArea = 0;
            polys.forEach(function(poly) { pieceArea += ringArea(poly[0]); });
            var boxArea = (maxX - minX) * (maxY - minY);
            if (!(pieceArea > 0) || !(boxArea > 0)) return undefined;
            var gn = Math.max(5, Math.min(80, Math.ceil(Math.sqrt(40 * boxArea / pieceArea)))), votes = {}, valid = 0;
            {
              for (var gx = 0; gx < gn; gx++) for (var gy = 0; gy < gn; gy++) {
                var x = minX + (gx + 0.5) / gn * (maxX - minX), y = minY + (gy + 0.5) / gn * (maxY - minY), inside = false;
                for (var pi = 0; pi < polys.length && !inside; pi++) {
                  var ins = false;
                  polys[pi].forEach(function(r) { if (pointInRing(x, y, r)) ins = !ins; });
                  inside = ins;
                }
                if (!inside) continue;
                var at = locate(x, y);
                if (at === null) continue;
                valid++;
                votes[at] = (votes[at] || 0) + 1;
              }
            }
            if (valid < 3) return undefined;
            var best = null, most = 0;
            Object.keys(votes).forEach(function(k) { if (votes[k] > most) { most = votes[k]; best = Number(k); } });
            return best !== d && most / valid >= 0.6 ? best : undefined;
          });
          console.log('[import] ' + movedPieces + ' pieces moved to the district they mostly lie in');
          if (movedPieces) editor.sync();
        }
        var trimmedIds = {};
        if (editor && splitIds.length && typeof polygonClipping !== 'undefined') {
          stage('Trimming pieces to the district borders...');
          await tick();
          var tTrim = Date.now();
          var cutPolys = {};
          Object.keys(storedPolys).forEach(function(k) { cutPolys[k] = storedPolys[k].map(function(poly) { return { poly: poly, box: boxOfRings([poly[0]]) }; }); });
          var trimmedUnits = trimSplitUnits(cutPolys, null, trimmedIds);
          console.log('[import] ' + trimmedUnits + ' split units trimmed to the borders in ' + ((Date.now() - tTrim) / 1000).toFixed(1) + 's');
          if (trimmedUnits) editor.sync();
        }
        stage('Storing the district borders...');
        await tick();
        var tBorders = Date.now();
        var byD = {};
        shapes.forEach(function(s) { if (s.districtId !== null) (byD[s.districtId] = byD[s.districtId] || []).push(s); });
        var rawBorders = { v: 2, d: {} };
        var onLand = landTester(shapes);
        Object.keys(storedPolys).forEach(function(k) {
          if (!byD[k]) return;
          var bigRing = null, bigArea = -1;
          storedPolys[k].forEach(function(poly) { var a = ringArea(poly[0]); if (a > bigArea) { bigArea = a; bigRing = poly[0]; } });
          var mid = bigRing ? ringCentroid(bigRing) : null;
          rawBorders.d[k] = { s: districtSignature(byD[k]), l: encodeBorderLines(borderLinesOnLand(storedPolys[k], onLand)),
                              c: mid ? [Math.round(mid.x * 1000), Math.round(mid.y * 1000)] : null };
        });
        if (Object.keys(trimmedIds).length) rawBorders.t = trimmedIds;
        console.log('[import] borders worked out in ' + ((Date.now() - tBorders) / 1000).toFixed(1) + 's');
        setImportedBorders(rawBorders);
        var saved = readSavedMaps();
        if (saved[name]) {
          saved[name].assignments = legacyAssignments();
          var exported = editor ? editor.exportState() : {};
          if (exported.blockOverrides) saved[name].blockOverrides = exported.blockOverrides; else delete saved[name].blockOverrides;
          saved[name].borders = rawBorders;
          try { writeSavedMaps(saved); } catch (err) { editor && editor.notice('The map was saved, but its stored borders did not fit in browser storage.', true); }
        }
        saveDraft();
        recomputeDistricts();
        editor && editor.notice('Imported ' + name + '.');
        if (placed < list.length) setTimeout(function() { alert((list.length - placed).toLocaleString() + ' of ' + list.length.toLocaleString() + ' ' + unitWord + ' fall outside every district in that file and were left unassigned.'); }, 300);
        if (!files) setTimeout(function() { alert('Block data is not built for this map, so every ' + unitWord.replace(/s$/, '') + ' that a district line cuts through was given whole to one district. Run build_all.py to build the block layer, then open the file again.'); }, 600);
      }).catch(function(err) {
        console.error(err);
        if (editor) editor.notice('Import failed: ' + (err && err.message ? err.message : err), true);
        alert('The district file could not be imported: ' + (err && err.message ? err.message : err));
      });
    });
  }

  function importMapFile(file) {
    var reader = new FileReader();
    reader.onload = function() {
      var doc;
      try { doc = JSON.parse(reader.result); } catch (err) { doc = null; }
      if (doc && doc.type === 'FeatureCollection' && !(doc.civitas && doc.civitas.mapFile) && Array.isArray(doc.features)) { importDistrictGeoJSON(doc, file.name); return; }
      if (doc && doc.type === 'FeatureCollection' && doc.civitas && doc.civitas.mapFile) doc = doc.civitas.mapFile;   // new GeoJSON export
      openMapDocument(doc);
    };
    reader.readAsText(file);
  }

  function openMapDocument(doc, deferSave) {
    {
      if (!doc || doc.format !== 'civitas-map' || !doc.payload || typeof doc.payload !== 'object') {
        alert('That file is not a Civitas map file.');
        return;
      }
      var p = doc.payload;
      var asObj = function(x) { return x && typeof x === 'object' && !Array.isArray(x) ? x : {}; };
      p.assignments = asObj(p.assignments);
      p.names = asObj(p.names);
      p.locked = asObj(p.locked);
      var all = readSavedMaps();
      var base = String(doc.name || 'Imported map').slice(0, 40);
      var name = base;
      for (var n = 2; all[name]; n++) name = base + ' (' + n + ')';
      p.id = allocateMapId();
      p.updated = Date.now();
      if (deferSave) {
        // A preset opens as an unsaved draft: it only joins the created-maps list when the user saves it.
        return applySavedPayload(name, p).then(function() {
          hasUnsavedChanges = true;
          saveDraft();
          return name;
        });
      }
      all[name] = p;
      try { writeSavedMaps(all); } catch (err) { alert('Could not save the imported map: ' + err.message); return; }
      renderHomeSavedList();
      return applySavedPayload(name, p).then(function() { return name; });
    }
  }

  if (FILE_SHARING) {
    var navShareBtn = document.getElementById('nav-share-map');
    navShareBtn.textContent = 'Export';
    navShareBtn.title = '';
    var importBtn = document.getElementById('home-import-btn');
    var importFile = document.getElementById('home-import-file');
    importBtn.hidden = false;
    document.getElementById('home-import-note').hidden = false;
    importBtn.addEventListener('click', function() { importFile.click(); });
    importFile.addEventListener('change', function() {
      if (importFile.files && importFile.files[0]) importMapFile(importFile.files[0]);
      importFile.value = '';
    });
  }

  document.getElementById('nav-share-map').addEventListener('click', function() {
    if (FILE_SHARING) {
      var menu = document.getElementById('export-menu');
      menu.hidden = !menu.hidden;
      return;
    }
  });
  (function() {
    var menu = document.getElementById('export-menu');
    menu.addEventListener('click', function() { menu.hidden = true; });
    document.addEventListener('click', function(e) { if (!menu.hidden && !e.target.closest('.export-wrap')) menu.hidden = true; });
    document.addEventListener('keydown', function(e) { if (e.key === 'Escape') menu.hidden = true; });
  })();

  // ============================================================================
  // Exporting
  // Writes the districts out as GeoJSON features and as CSV.
  // ============================================================================
  function buildDistrictFeatures() {
    computeDistrictBorders();
    var derived = {}, byDist = {};
    shapes.forEach(function(s) { if (s.districtId !== null) (byDist[s.districtId] = byDist[s.districtId] || []).push(s); });
    Object.keys(districtGeomCache).forEach(function(k) {
      var g0 = districtGeomCache[k];
      if (g0 && (g0.exact || g0.cheap)) derived[k] = buildDistrictGeom(k, byDist[k] || []);
    });
    var extras = {};
    for (var i = 0; i < shapes.length; i++) {
      var sh = shapes[i];
      if (sh.districtId !== null && sh.drawSelf) (extras[sh.districtId] = extras[sh.districtId] || []).push(sh);
    }
    function toLonLat(ring) {
      var out = [];
      for (var p = 0; p < ring.length; p++) {
        var ll = geoProj.inv(ring[p][0], ring[p][1]);
        out.push([Math.round(ll[0] * 1e5) / 1e5, Math.round(ll[1] * 1e5) / 1e5]);
      }
      var a = out[0], b = out[out.length - 1];
      if (a[0] !== b[0] || a[1] !== b[1]) out.push([a[0], a[1]]);
      return out;
    }
    function orient(ring, ccw) {
      var area = 0;
      for (var q = 0; q < ring.length - 1; q++) area += ring[q][0] * ring[q + 1][1] - ring[q + 1][0] * ring[q][1];
      return (area > 0) === ccw ? ring : ring.slice().reverse();
    }
    var ids = {};
    Object.keys(districtGeomCache).forEach(function(k) { ids[k] = true; });
    Object.keys(extras).forEach(function(k) { ids[k] = true; });
    var features = [];
    Object.keys(ids).map(Number).sort(function(a, b) { return a - b; }).forEach(function(k) {
      var polys = [];
      var g = derived[k] || districtGeomCache[k];
      if (g) {
        g.rings.forEach(function(r) {
          var ring = toLonLat(r.lods[0]);
          if (r.outer) polys.push([orient(ring, true)]);
          else if (polys.length) polys[polys.length - 1].push(orient(ring, false));
        });
      }
      (extras[k] || []).forEach(function(shape) {
        shape.rings.forEach(function(r) { polys.push([orient(toLonLat(r), true)]); });
      });
      if (!polys.length) return;
      var st = districtStats[k] || zeroStats();
      var props = { district: k, name: districtLabel(k), units: st.count || 0, population: Math.round(st.pop || 0) };
      if (activeRace) {
        props.election = activeRace.year + ' ' + activeRace.label;
        props.dem_votes = Math.round(st.dem || 0);
        props.rep_votes = Math.round(st.rep || 0);
        props.other_votes = Math.round(st.other || 0);
        props.margin = st.margin === null || st.margin === undefined ? null : Math.round(st.margin * 10000) / 10000;
      }
      features.push({ type: 'Feature', properties: props, geometry: { type: 'MultiPolygon', coordinates: polys } });
    });
    return features;
  }
  var CSV_RACES = [
    { tag: 'Pres24', race: 'president-2024' },
    { tag: 'Pres20', race: 'president-2020' },
    { tag: 'Pres16', race: 'president-2016' },
    { tag: 'Sen24', race: 'senate-2024-full' },
    { tag: 'Sen22', race: 'senate-2022' },
    { tag: 'Sen20', race: 'senate-2020' },
    { tag: 'Sen18', race: 'senate-2018', names: true },
    { tag: 'Sen16', race: 'senate-2016', names: true },
    { tag: 'Gov24', race: 'governor-2024' },
    { tag: 'Gov22', race: 'governor-2022' },
    { tag: 'Gov20', race: 'governor-2020' },
    { tag: 'Gov18', race: 'governor-2018' },
    { tag: 'Gov16', race: 'governor-2016' },
    { tag: 'House24', race: 'house-2024' },
    { tag: 'House22', race: 'house-2022' },
    { tag: 'House20', race: 'house-2020' },
    { tag: 'House18', race: 'house-2018' },
    { tag: 'House16', race: 'house-2016' }
  ];
  var CSV_PARTS = [['D', 'csvD'], ['R', 'csvR'], ['O', 'csvO']];
  function csvPartNames(cr) {
    var race = raceByKey(cr.race), three = function(n) { var t = String(n || '').replace(/[^A-Za-z]/g, ''); return t.charAt(0).toUpperCase() + t.slice(1, 3).toLowerCase(); };
    var d = 'D', r = 'R';
    if (cr.names && race && !(/\(D\)\s*$/.test(race.demName || '') && /\(R\)\s*$/.test(race.repName || ''))) { d = three(race.demShort); r = three(race.repShort); }
    else if (cr.di) r = 'I';
    return [cr.tag + d, cr.tag + r, cr.tag + 'O'];
  }
  var CSV_MORE_RACES = [
    { tag: 'LtGov22', race: 'lieutenant-governor-2022' }, { tag: 'LtGov18', race: 'lieutenant-governor-2018', names: true },
    { tag: 'AG24', race: 'attorney-general-2024' }, { tag: 'AG22', race: 'attorney-general-2022' }, { tag: 'AG20', race: 'attorney-general-2020' },
    { tag: 'AG18', race: 'attorney-general-2018' }, { tag: 'AG16', race: 'attorney-general-2016' },
    { tag: 'SoS24', race: 'secretary-of-state-2024' }, { tag: 'SoS22', race: 'secretary-of-state-2022' }, { tag: 'SoS20', race: 'secretary-of-state-2020' },
    { tag: 'SoS18', race: 'secretary-of-state-2018' }, { tag: 'SoS16', race: 'secretary-of-state-2016' },
    { tag: 'Treas24', race: 'treasurer-2024' }, { tag: 'Treas22', race: 'treasurer-2022' }, { tag: 'Treas20', race: 'treasurer-2020' },
    { tag: 'Treas18', race: 'treasurer-2018' }, { tag: 'Treas16', race: 'treasurer-2016' },
    { tag: 'Cont22', race: 'controller-2022' }, { tag: 'Cont18', race: 'controller-2018' },
    { tag: 'InsCom22', race: 'insurance-commissioner-2022' }, { tag: 'InsCom18', race: 'insurance-commissioner-2018', di: true }
  ];
  function csvCell(v) {
    var t = String(v);
    return /[",\r\n]/.test(t) ? '"' + t.replace(/"/g, '""') + '"' : t;
  }
  function showExportLoading(text) {
    var el = document.getElementById('export-loading');
    if (!el) {
      el = document.createElement('div');
      el.id = 'export-loading';
      el.innerHTML = '<div class="box"><span class="spin"></span><span class="txt"></span></div>';
      document.body.appendChild(el);
    }
    el.querySelector('.txt').textContent = text;
    el.hidden = false;
  }
  function hideExportLoading() {
    var el = document.getElementById('export-loading');
    if (el) el.hidden = true;
  }
  function exportDistrictCsv(btn) {
    if (!shapes.length || !districtCount) { alert('Open a map with districts first.'); return; }
    var wanted = CSV_RACES.concat(CSV_MORE_RACES).filter(function(r) { return raceByKey(r.race); });
    var mainRaces = wanted.filter(function(r) { return CSV_RACES.indexOf(r) >= 0; }), moreRaces = wanted.filter(function(r) { return CSV_RACES.indexOf(r) < 0; });
    if (!wanted.length) { alert('No presidential results are available for this map.'); return; }
    var label = btn.textContent;
    btn.disabled = true; btn.textContent = 'Exporting…';
    showExportLoading('Exporting CSV…');
    var totals = {};   // tag -> district -> [D, R, O]
    var chain = loadGeometry();
    wanted.forEach(function(cr) {
      chain = chain.then(function() { return fetchRaceRecords(raceByKey(cr.race)); }).then(function(recs) {
        var units = editor ? editor.parents : shapes, i;
        for (i = 0; i < units.length; i++) { units[i].csvD = 0; units[i].csvR = 0; units[i].csvO = 0; }
        for (i = 0; i < recs.length; i++) {
          var s = shapesIndex[recs[i].county + '|' + recs[i].precinct];
          if (!s) continue;
          s.csvD = recs[i].dem; s.csvR = recs[i].rep; s.csvO = recs[i].other;
        }
        recomputeDistricts();   // sums the votes up to the districts (splitting them between blocks where units are opened)
        totals[cr.tag] = {};
        for (var k = 1; k <= districtCount; k++) {
          var st = districtStats[k] || zeroStats();
          totals[cr.tag][k] = CSV_PARTS.map(function(p) { return Math.round(st[p[1]] || 0); });
        }
      });
    });
    chain.then(function() {
      var head = ['District', 'Name', 'Description'];
      mainRaces.forEach(function(cr) { csvPartNames(cr).forEach(function(n) { head.push(n); }); });
      var POP_COLS = [['Pop24', 'pop'], ['Pop20', 'pop20'], ['Pop10', 'pop10'], ['Pop00', 'pop00']];
      POP_COLS.forEach(function(c) { head.push(c[0]); });
      var cnt = function(key) { return function(st, sfx) { return Math.round(st[key + sfx] || 0); }; };
      var ratio = function(num, den) { return function(st, sfx) { var d = st[den + sfx] || 0; return d > 0 ? Math.round((st[num + sfx] || 0) / d) : ''; }; };
      var STAT_COLS = [
        ['CVAP', cnt('cvap'), 'a'],   // citizens of voting age
        ['Households', cnt('ten_total'), 'a'],
        ['White', cnt('eth_white'), 'c'], ['Black', cnt('eth_black'), 'c'], ['Hispanic', cnt('eth_hisp'), 'c'],
        ['Asian', cnt('eth_asian'), 'c'], ['Native', cnt('eth_native'), 'c'], ['Pacific', cnt('eth_pacific'), 'c'],
        ['Over25', cnt('edu_total'), 'a'],   // people 25 and over: the education count's own total
        ['LessThanHighSchool', cnt('edu_lths'), 'a'], ['HighSchool', cnt('edu_hs'), 'a'], ['SomeCollege', cnt('edu_somecol'), 'a'],
        ['BachelorsDegree', cnt('edu_bach'), 'a'], ['GraduateDegree+', cnt('edu_grad'), 'a'],
        ['MedianHouseholdIncome', ratio('inc_medw', 'inc_medhh'), 'a'],
        ['Under$30K', cnt('inc_lt30k'), 'a'], ['$30K-$50K', cnt('inc_30_50k'), 'a'], ['$50K-$75K', cnt('inc_50_75k'), 'a'],
        ['$75K-$100K', cnt('inc_75_100k'), 'a'], ['$100K-$200K', cnt('inc_100_200k'), 'a'], ['$200K+', cnt('inc_gt200k'), 'a'],
        ['AreaKm2', function(st) { return Math.round((st.km2 || 0) * 100) / 100; }, 'x'],   // total area of the district's shapes, so density = population / area
        ['Under18', cnt('age_u18'), 'c'], ['18-29', cnt('age_18_29'), 'c'], ['30-44', cnt('age_30_44'), 'c'],
        ['45-64', cnt('age_45_64'), 'c'], ['65+', cnt('age_65'), 'c'],
        ['BornInState', cnt('orig_instate'), 'a'], ['BornOutOfState', cnt('orig_outstate'), 'a'], ['ForeignBorn', cnt('orig_foreign'), 'a'], ['Citizens', cnt('cit_yes'), 'a'],
        ['Over5', cnt('lang_total'), 'a'],   // people 5 and over: what the English figures are measured for
        ['EnglishVeryWell+', cnt('eng_vw'), 'a'], ['EnglishLessThanVeryWell', cnt('eng_lvw'), 'a'],
        ['EnglishAtHome', cnt('lang_english'), 'a'], ['SpanishAtHome', cnt('lang_spanish'), 'a'], ['OtherIndoEuropeanAtHome', cnt('lang_indo'), 'a'],
        ['AAPIAtHome', cnt('lang_asian'), 'a'], ['OtherAtHome', cnt('lang_other'), 'a'],
        ['MedianHomeValue', ratio('hv_medw', 'hv_medhh'), 'a'], ['AverageYearBuilt', ratio('yb_sum', 'yb_total'), 'a'],
        ['OwnerOccupied', cnt('own_occ'), 'a'], ['RenterOccupied', cnt('rent_occ'), 'a'],
        ['VacantProperties', cnt('vac'), 'a'],   // out of Properties, all the housing units
        ['Properties', cnt('hu_total'), 'a']
      ];
      var ethSuffix = demoYear === '2024' ? '' : '_20', otherSuffix = ethSuffix === '' ? '_20' : '';
      var yearName = function(base, yy) { return base + (/\d$/.test(base) ? '_' : '') + yy; };
      var sets = [{ sfx: ethSuffix, tag: function() { return '24'; }, all: true },
                  { sfx: otherSuffix, tag: function(kind) { return kind === 'c' ? '20' : '21'; }, all: false }];
      sets.forEach(function(set) {
        STAT_COLS.forEach(function(c) {
          if (c[2] === 'x') { if (set.all) head.push(c[0]); }
          else head.push(yearName(c[0], set.tag(c[2])));
        });
      });
      moreRaces.forEach(function(cr) { csvPartNames(cr).forEach(function(n) { head.push(n); }); });
      var table = [head];
      for (var k = 1; k <= districtCount; k++) {
        var row = [currentState.base + '-' + k, districtNames[k] || '', describeDistrict(districtStats[k] || zeroStats()).join('; ')];
        mainRaces.forEach(function(cr) { row = row.concat(totals[cr.tag][k]); });
        var pst = districtStats[k] || zeroStats();
        POP_COLS.forEach(function(c) { row.push(Math.round(pst[c[1]] || 0)); });
        sets.forEach(function(set) {
          STAT_COLS.forEach(function(c) {
            if (c[2] === 'x' && !set.all) return;
            row.push(c[1](pst, set.sfx));
          });
        });
        moreRaces.forEach(function(cr) { row = row.concat(totals[cr.tag][k]); });
        table.push(row);
      }
      var name = (mapNameInput.value.trim() || 'civitas-map').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'civitas-map';
      var blob = new Blob(['﻿' + table.map(function(r) { return r.map(csvCell).join(','); }).join('\r\n') + '\r\n'], { type: 'text/csv;charset=utf-8' });
      var url = URL.createObjectURL(blob), a = document.createElement('a');
      a.href = url; a.download = name + '.csv';
      document.body.appendChild(a); a.click(); document.body.removeChild(a);
      setTimeout(function() { URL.revokeObjectURL(url); }, 2000);
    }).catch(function(err) {
      alert('Could not export the CSV: ' + err.message);
    }).then(function() { btn.disabled = false; btn.textContent = label; hideExportLoading(); });
  }
  document.getElementById('export-csv-btn').addEventListener('click', function() { exportDistrictCsv(this); });
  document.getElementById('export-geojson-btn').addEventListener('click', function() {
    if (!mapNameInput.value.trim()) { flashNameInputError(); return; }
    showExportLoading('Exporting GeoJSON…');
    setTimeout(function() {
      try {
        if (!saveCurrentMap()) return;
        exportMapFile(mapNameInput.value.trim(), readSavedMaps()[mapNameInput.value.trim()], true);
      } finally { hideExportLoading(); }
    }, 50);
  });
  // ============================================================================
  // Screenshot
  // Draws the whole map, watermark and legend into a high-resolution picture.
  // ============================================================================
  var SHOT_WIDTH_PX = 3600, SHOT_VIEW_W = 1200, SHOT_PAD = 36, SHOT_LEGEND_SCALE = 1.2, SHOT_LEGEND_W = 210, SHOT_INSET_MAX_W = 280, SHOT_INSET_MAX_H = 240;
  var SHOT_ASPECTS = { '16x9': 9 / 16, '4x3': 3 / 4, '1x1': 1 };   // height / width of each shape of picture
  var SHOT_MIN_BORDER = 3.5;
  var SHOT_BORDER_SCALE = 0.5;
  var SHOT_BORDER_BUDGET = 20e6;
  var SHOT_LABEL_SCALE = 0.6, SHOT_MAX_LABELS = 60;
  var SHOT_INSETS = __SHOT_INSETS_JS__;
  // Metro insets (statewide pictures only): a column of zoomed-in boxes down the left side, filling the picture's full height. Each state lists
  // {name, box: [west, south, east, north] in lon/lat, weight (optional share of the column's height; the box's own shape by default)}.
  var SHOT_METROS = __SHOT_METROS_JS__;
  var SHOT_METRO_COL_W = 200, SHOT_METRO_GAP = 10, SHOT_METRO_STACK_GAP = 0, SHOT_METRO_TITLE_H = 28;   // the gap is the space before the map; the stack gap is between the boxes   // the column's width and the space between its boxes / before the map, in view pixels
  function shotMetroView(cfg) {   // the lon/lat box as a box in map units
    var b = cfg.box, x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    [[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]]].forEach(function(ll) {
      var p = geoProj.fwd(ll[0], ll[1]);
      if (p[0] < x0) x0 = p[0];
      if (p[0] > x1) x1 = p[0];
      if (p[1] < y0) y0 = p[1];
      if (p[1] > y1) y1 = p[1];
    });
    return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
  }
  function shotIsIsland(s, cfg) {
    s._shotIsl = s._shotIsl || {};
    if (s._shotIsl[cfg.name] !== undefined) return s._shotIsl[cfg.name];
    var ll = geoProj.inv((s.bbox[0] + s.bbox[2]) / 2, (s.bbox[1] + s.bbox[3]) / 2), hit = false;
    cfg.boxes.forEach(function(b) { if (ll[0] >= b[0] && ll[0] <= b[2] && ll[1] >= b[1] && ll[1] <= b[3]) hit = true; });
    s._shotIsl[cfg.name] = hit;
    return hit;
  }
  function shotSleep(ms) { return new Promise(function(res) { setTimeout(res, ms); }); }
  function shotRoundPath(c, x, y, w, h, r) {
    r = Math.max(0, Math.min(r, w / 2, h / 2));
    c.beginPath();
    c.moveTo(x + r, y);
    c.arcTo(x + w, y, x + w, y + h, r);
    c.arcTo(x + w, y + h, x, y + h, r);
    c.arcTo(x, y + h, x, y, r);
    c.arcTo(x, y, x + w, y, r);
    c.closePath();
  }
  function shotWrap(c, text, maxW) {
    var words = text.split(' '), lines = [], cur = '';
    for (var i = 0; i < words.length; i++) {
      var tryLine = cur ? cur + ' ' + words[i] : words[i];
      if (cur && c.measureText(tryLine).width > maxW) { lines.push(cur); cur = words[i]; } else cur = tryLine;
    }
    if (cur) lines.push(cur);
    return lines;
  }
  function shotGradient(c, css, x0, x1) {
    var m = css.match(/^linear-gradient\((.*)\)$/);
    if (!m) return null;
    var parts = [], depth = 0, cur = '';
    for (var i = 0; i < m[1].length; i++) {
      var ch = m[1].charAt(i);
      if (ch === '(') depth++;
      if (ch === ')') depth--;
      if (ch === ',' && depth === 0) { parts.push(cur.trim()); cur = ''; } else cur += ch;
    }
    parts.push(cur.trim());
    if (/^to |deg$/.test(parts[0])) parts.shift();
    var g = c.createLinearGradient(x0, 0, x1, 0), n = parts.length;
    parts.forEach(function(p, i) {
      var mm = p.match(/^(.*?)\s+(-?[\d.]+)%$/);
      var pos = mm ? parseFloat(mm[2]) / 100 : (n > 1 ? i / (n - 1) : 0);
      g.addColorStop(Math.min(1, Math.max(0, pos)), mm ? mm[1] : p);
    });
    return g;
  }
  function buildShotLegend(want, binned) {
    var src = document.getElementById('legend-box');
    if (!src) return null;
    var clone = src.cloneNode(true);
    if (binned) {   // stepped bars and bin labels in place of the smooth gradients
      var tickHtml = function(labels) { return labels.map(function(l) { return '<span style="width:20%;text-align:center">' + l + '</span>'; }).join(''); };
      var steps = function(colors) {
        var parts = [], n = colors.length;
        colors.forEach(function(c, i) { parts.push(c + ' ' + (i * 100 / n) + '%', c + ' ' + ((i + 1) * 100 / n) + '%'); });
        return 'linear-gradient(to right, ' + parts.join(', ') + ')';
      };
      var demSteps = SHOT_BIN_T.map(function(t) { return lerpColor(t, DEM); }), repSteps = SHOT_BIN_T.map(function(t) { return lerpColor(t, REP); });
      Array.prototype.forEach.call(clone.querySelectorAll('#legend-margin-two .legend-bar'), function(bar) {
        bar.style.background = steps(repSteps.slice().reverse().concat(demSteps));
        if (bar.nextElementSibling) { bar.nextElementSibling.style.display = 'flex'; bar.nextElementSibling.innerHTML = tickHtml(['-20', '-10', 'Even', '+10', '+20']); }
      });
      Array.prototype.forEach.call(clone.querySelectorAll('#legend-margin-three .legend-bar'), function(bar) {
        var hex = (bar.getAttribute('style') || '').match(/#[0-9a-fA-F]{6}(?=\)?\s*\)?\s*;?\s*$)/);
        var cols = hex ? hex[0] : null;
        if (!cols) return;
        var rgb = hexToRgb(cols);
        bar.style.background = steps(SHOT_BIN_T.map(function(t) { return lerpColor(t, rgb); }));
        if (bar.nextElementSibling) { bar.nextElementSibling.style.display = 'flex'; bar.nextElementSibling.innerHTML = tickHtml(['0', '5', '10', '15', '20+']); }
      });
    }
    if (binned) {   // the shift legend: the same five steps, each half as wide (2.5 points)
      var tr = electionView === 'turnout', neg = tr ? TSHIFT_NEG : REP, pos = tr ? TSHIFT_POS : DEM;
      var sp = [], cols5 = SHOT_BIN_T.map(function(t) { return lerpColor(t, neg); }).reverse().concat(SHOT_BIN_T.map(function(t) { return lerpColor(t, pos); }));
      cols5.forEach(function(c, i) { sp.push(c + ' ' + (i * 10) + '%', c + ' ' + ((i + 1) * 10) + '%'); });
      Array.prototype.forEach.call(clone.querySelectorAll('#legend-shift .legend-bar'), function(bar) {
        bar.style.background = 'linear-gradient(to right, ' + sp.join(', ') + ')';
        if (bar.nextElementSibling) {
          bar.nextElementSibling.style.display = 'flex';
          bar.nextElementSibling.innerHTML = ['-10', '-5', tr ? '0' : 'Even', '+5', '+10'].map(function(l) { return '<span style="width:20%;text-align:center">' + l + '</span>'; }).join('');
        }
      });
    }
    Array.prototype.forEach.call(clone.querySelectorAll('[id]'), function(e) { e.removeAttribute('id'); });
    clone.removeAttribute('id');
    var kind = null;
    (function prune(node) {
      Array.prototype.slice.call(node.children).forEach(function(el) {
        if (el.hidden) { el.remove(); return; }
        var c = el.classList;
        if (c.contains('eyebrow') || c.contains('legend-names') || c.contains('legend-cat-row')) kind = null;
        else if (c.contains('legend-scale-label')) {
          var t = el.textContent.trim().toLowerCase();
          if (/^district/.test(t)) kind = 'districts';
          else if (/^(precinct|block group)/.test(t)) kind = 'units';
        }
        if (kind && kind !== want && (c.contains('legend-scale-label') || c.contains('legend-bar') || c.contains('legend-bar-pop') || c.contains('legend-ticks'))) { el.remove(); return; }
        prune(el);
      });
    })(clone);
    var holder = document.createElement('div');
    holder.style.cssText = 'position:fixed;left:-10000px;top:0;width:' + SHOT_LEGEND_W + 'px;visibility:hidden;pointer-events:none;font-family:"IBM Plex Sans",sans-serif;';
    clone.style.marginTop = '0';
    Array.prototype.forEach.call(clone.querySelectorAll('.eyebrow'), function(e) {
      e.style.cssText += ';font-size:0.74rem;font-weight:600;text-transform:uppercase;letter-spacing:0.07em;color:rgba(255,255,255,0.78);margin-bottom:10px;';
    });
    holder.appendChild(clone);
    document.body.appendChild(holder);
    Array.prototype.forEach.call(clone.querySelectorAll('.eyebrow'), function(e) { e.style.whiteSpace = 'nowrap'; fitOneLine(e, false); });   // a title stays on one line, as in the menu
    var items = [], origin = clone.getBoundingClientRect(), out = null;
    try {
      (function collect(el) {
        var cs = getComputedStyle(el), r = el.getBoundingClientRect();
        var rect = { x: r.left - origin.left, y: r.top - origin.top, w: r.width, h: r.height };
        if (el !== clone && rect.w > 0 && rect.h > 0) {
          var bgi = cs.backgroundImage, bgc = cs.backgroundColor;
          if ((bgi && bgi !== 'none') || !/^rgba\(\s*0,\s*0,\s*0,\s*0\s*\)$|^transparent$/.test(bgc)) {
            items.push({ k: 'box', rect: rect, bgi: bgi, bgc: bgc, radius: parseFloat(cs.borderTopLeftRadius) || 0,
                         bw: parseFloat(cs.borderTopWidth) || 0, bc: cs.borderTopColor });
          }
        }
        if (el.children.length === 0 && el.textContent.trim() !== '') {
          var fs = parseFloat(cs.fontSize) || 12;
          items.push({ k: 'text', rect: rect, text: el.textContent.trim().replace(/\s+/g, ' '), font: cs.font, color: cs.color,
                       upper: cs.textTransform === 'uppercase', ls: cs.letterSpacing, align: cs.textAlign, lh: parseFloat(cs.lineHeight) || fs * 1.3 });
        }
        Array.prototype.forEach.call(el.children, collect);
      })(clone);
      out = { w: origin.width, h: origin.height, items: items };
    } finally {
      document.body.removeChild(holder);
    }
    return out && out.items.length ? out : null;
  }
  function shotDrawLegend(c, layout) {
    layout.items.forEach(function(it) {
      var r = it.rect;
      if (it.k === 'box') {
        shotRoundPath(c, r.x, r.y, r.w, r.h, it.radius);
        var g = it.bgi && it.bgi !== 'none' ? shotGradient(c, it.bgi, r.x, r.x + r.w) : null;
        c.fillStyle = g || (it.bgi && it.bgi !== 'none' ? '#888888' : it.bgc);
        c.fill();
        if (it.bw > 0) { c.lineWidth = it.bw; c.strokeStyle = it.bc; c.stroke(); }
        return;
      }
      c.font = it.font;
      c.fillStyle = it.color;
      c.textBaseline = 'middle';
      try { c.letterSpacing = it.ls === 'normal' ? '0px' : it.ls; } catch (err) {}
      var txt = it.upper ? it.text.toUpperCase() : it.text;
      var lines = r.h > it.lh * 1.5 ? shotWrap(c, txt, r.w + 4) : [txt];
      var centered = it.align === 'center';
      c.textAlign = centered ? 'center' : 'left';
      var x = centered ? r.x + r.w / 2 : r.x, top = r.y + (r.h - lines.length * it.lh) / 2;
      lines.forEach(function(line, i) { c.fillText(line, x, top + (i + 0.5) * it.lh); });
      try { c.letterSpacing = '0px'; } catch (err) {}
    });
  }
  function shotAggregate(list) {
    var a = { dem: 0, rep: 0, other: 0, third: 0, pop: 0, pop20: 0, pop10: 0, pop00: 0, totreg: 0, km2: 0, margin: null, count: 0 };
    [ETH_SUM_KEYS, EDU_KEYS, AGE_KEYS, ORIGIN_KEYS, LANG_KEYS, INC_KEYS, HOUS_KEYS, POP_MORE_KEYS, SHIFT_KEYS].forEach(function(keys) {
      keys.forEach(function(k) { a[k] = 0; });
    });
    for (var i = 0; i < list.length; i++) {
      var x = list[i];
      a.dem += x.dem; a.rep += x.rep; a.other += x.other; a.third += x.third || 0;
      a.pop += x.pop; a.pop20 += x.pop20; a.pop10 += x.pop10; a.pop00 += x.pop00;
      a.totreg += x.totreg || 0;
      a.km2 += shapeKm2(x);
      [ETH_SUM_KEYS, EDU_KEYS, AGE_KEYS, ORIGIN_KEYS, LANG_KEYS, INC_KEYS, HOUS_KEYS, POP_MORE_KEYS, SHIFT_KEYS].forEach(function(keys) {
        for (var j = 0; j < keys.length; j++) a[keys[j]] += x[keys[j]];
      });
      a.count++;
    }
    setMargin(a);
    setIncomeMedian(a);
    return a;
  }
  function shotStatText(src) {
    function margin2(m, race) { return m === null ? 'n/a' : (m >= 0 ? slotTag(race, 'dem') : slotTag(race, 'rep')) + '+' + Math.abs(m * 100).toFixed(2); }
    function pct2(t) { return t === null ? 'n/a' : (t * 100).toFixed(2) + '%'; }
    if (layerMode === 'population') return layerText(src, popLayerFor(popKey));
    if (!activeRace) return '';
    if (shiftActive()) {
      var p = shiftParts(src);
      return electionView === 'turnout' ? pct2(p.tA) + ' \u2192 ' + pct2(p.tB) : margin2(p.mA, raceByKey(shiftFromKey)) + ' \u2192 ' + margin2(p.mB, raceByKey(shiftToKey));
    }
    if (electionView === 'turnout') return pct2(turnoutOf(src));
    if (src.margin === null) return 'n/a';
    return leaderName(src, activeRace) + ' +' + Math.abs(src.margin * 100).toFixed(2);
  }
  function shotBlob(cv, type, quality) { return new Promise(function(res) { cv.toBlob(res, type, quality); }); }

  async function renderShot(opts) {
    await loadGeometry();
    var individual = opts.scope === 'individual' && opts.by !== 'units';
    var solid = opts.by !== 'units' && !(individual && opts.showUnits);   // each city / county / district is one colour
    var holePath = null, box = { x: base.x, y: base.y, w: base.w, h: base.h }, areaTitle = '', subjectShapes = [];
    var insetCfgs = currentState && geoProj ? (SHOT_INSETS[currentState.base] || []) : [], islandGroups = [], islandSet = [];
    var metroCfgs = !individual && opts.metros && currentState && geoProj ? (SHOT_METROS[currentState.base] || []) : [];
    var metroLeft = metroCfgs.length && !metroCfgs.every(function(c) { return c.square || c.height; }) ? SHOT_METRO_COL_W + SHOT_METRO_GAP : 0;   // room taken on the left by the metro column (none when every box is a "square" that sits in the corner)
    if (individual) {
      var bx0 = Infinity, by0 = Infinity, bx1 = -Infinity, by1 = -Infinity;
      if (opts.by === 'city') {
        var cb = cityBoxByName[opts.key];
        if (!cb || !cityPathByName[opts.key]) throw new Error('that city has no outline');
        bx0 = cb[0]; by0 = cb[1]; bx1 = cb[2]; by1 = cb[3];
        holePath = cityPathByName[opts.key];
        areaTitle = opts.key;
      } else {
        var subject = shapes.filter(function(s) { return opts.by === 'district' ? s.districtId === Number(opts.key) : s.county === opts.key; });
        if (!subject.length) throw new Error('there is nothing to show for that ' + opts.by);
        subjectShapes = subject;
        holePath = new Path2D();
        insetCfgs.forEach(function(cfg) {
          var found = subject.filter(function(s) { return shotIsIsland(s, cfg); });
          if (found.length) islandGroups.push({ cfg: cfg, shapes: found });
        });
        islandGroups.forEach(function(g) { islandSet = islandSet.concat(g.shapes); });
        if (islandSet.length >= subject.length) { islandGroups = []; islandSet = []; }   // nothing but islands: just frame them
        subject.forEach(function(s) {
          if (islandSet.indexOf(s) < 0) {
            if (s.bbox[0] < bx0) bx0 = s.bbox[0];
            if (s.bbox[1] < by0) by0 = s.bbox[1];
            if (s.bbox[2] > bx1) bx1 = s.bbox[2];
            if (s.bbox[3] > by1) by1 = s.bbox[3];
          }
          holePath.addPath(orientedShapePath(s, 0));
        });
        areaTitle = opts.by === 'district' ? districtLabel(Number(opts.key)) : opts.key + ' County';
      }
      var mx = (bx1 - bx0) * 0.03 + 1e-6, my = (by1 - by0) * 0.03 + 1e-6;
      box = { x: bx0 - mx, y: by0 - my, w: bx1 - bx0 + 2 * mx, h: by1 - by0 + 2 * my };
    }
    // A statewide picture of one district's race (a State Senate, State House or congressional district: a "sparse" race, with votes only
    // in that district) frames just the district, not the whole state; the state-wide metro boxes would be outside the picture, so they go.
    var framedShapes = [];
    if (!individual && layerMode === 'election' && !shiftActive() && activeRace && activeRace.sparse) {
      framedShapes = shapes.filter(function(s) { return s.dem + s.rep + s.other > 0; });
      if (framedShapes.length && framedShapes.length < shapes.length) {
        var fx0 = Infinity, fy0 = Infinity, fx1 = -Infinity, fy1 = -Infinity;
        framedShapes.forEach(function(s) {
          if (s.bbox[0] < fx0) fx0 = s.bbox[0];
          if (s.bbox[1] < fy0) fy0 = s.bbox[1];
          if (s.bbox[2] > fx1) fx1 = s.bbox[2];
          if (s.bbox[3] > fy1) fy1 = s.bbox[3];
        });
        var fmx = (fx1 - fx0) * 0.03 + 1e-6, fmy = (fy1 - fy0) * 0.03 + 1e-6;
        box = { x: fx0 - fmx, y: fy0 - fmy, w: fx1 - fx0 + 2 * fmx, h: fy1 - fy0 + 2 * fmy };
        metroCfgs = [];
        metroLeft = 0;
      } else framedShapes = [];
    }
    var mode = opts.by === 'district' && solid ? 'districts' : 'units';
    var groupCounty = opts.by === 'county' && solid, groupCity = opts.by === 'city' && solid;
    var legendKind = solid ? 'districts' : 'units';   // a solid colour is a total, so the district scale applies
    if (document.fonts && document.fonts.load) {
      try {
        await Promise.all([document.fonts.load('700 26px "IBM Plex Sans"'), document.fonts.load('400 12px "IBM Plex Sans"'), document.fonts.load('400 12px "IBM Plex Mono"')]);
      } catch (err) {}
    }
    // --- the layout, in "view pixels" (the picture is SHOT_VIEW_W of them wide; each is SHOT_WIDTH_PX / SHOT_VIEW_W real pixels) ---
    var W = SHOT_VIEW_W, PAD = SHOT_PAD, legend = buildShotLegend(legendKind, !!opts.binned);
    var measure = document.createElement('canvas').getContext('2d');
    var WM_TEXT = "ElectionCord's Civitas", WM_FONT = '700 26px "IBM Plex Sans", sans-serif', WM_H = 46, WM_PADX = 18;   // the area's name box (top left) uses these
    var PANEL_WM_FONT = '700 22px "IBM Plex Sans", sans-serif', PANEL_PADX = 18, PANEL_PADY = 16;
    var H = W * (SHOT_ASPECTS[opts.aspect] || SHOT_ASPECTS['1x1']);   // the picture's shape: square unless another was chosen
    var statSrc = !individual ? shotAggregate(shapes)
      : opts.by === 'district' ? (districtStats[Number(opts.key)] || shotAggregate(subjectShapes))
      : countyAggregate(opts.key, opts.by === 'city' ? 'city' : 'county');
    var statText = shotStatText(statSrc), statName = individual ? '' : (currentState && currentState.label) || '';
    measure.font = PANEL_WM_FONT;
    var wmTextW = measure.measureText(WM_TEXT).width;
    var headerH = PANEL_PADY + 28 + 14 + (statName ? 22 : 0) + (statText ? 44 : 0) + 8;
    var K = SHOT_LEGEND_SCALE;
    if (legend) K = Math.min(K, (H - 2 * PAD - headerH - PANEL_PADY) / legend.h);
    var innerW = Math.max(wmTextW, legend ? legend.w * K : 0, 250);
    var panelW = innerW + 2 * PANEL_PADX, panelH = headerH + (legend ? legend.h * K : 0) + PANEL_PADY;
    var col = panelW + 2 * PAD;   // the right-hand column the panel sits in
    var regionW = W - 2 * PAD - metroLeft;   // the map gets all the room right of the metro boxes (all of the width when there are none), and backs off only from the legend panel (the fit below)
    var cs = Math.min(regionW / box.w, (H - 2 * PAD) / box.h);   // CSS pixels per map unit
    // --- the metro column: boxes stacked top to bottom, sharing the picture's full height (less the padding and the gaps between them) ---
    var metDy = 0;   // how far the legend panel and the right-hand boxes are pushed down ("center_on_map" on the first box)
    var metSlots = [], metFitFrac = 0.5, metFitFracY = 0.5, metTitleH = SHOT_METRO_TITLE_H;   // metFitFrac: where in the room the map sits (0.5 = centred)   // each box's name sits in a black bar above its map
    if (metroCfgs.length) {
      var metViews = metroCfgs.map(shotMetroView), metRows = [];
      metroCfgs.forEach(function(c, i) {   // a box marked "beside" goes to the right of the one before it, in the same row (same height)
        if (c.beside && metRows.length) metRows[metRows.length - 1].push(i); else metRows.push([i]);
      });
      // a "square" box is as tall as it is wide (its map is a square) and does not stretch; the other rows share what is left of the height
      var metFixedH = metRows.map(function(row) { return metroCfgs[row[0]].square ? (metroCfgs[row[0]].width || SHOT_METRO_COL_W) : (metroCfgs[row[0]].height || 0); });   // "height": a fixed map height
      var metAvail = H - 2 * PAD - SHOT_METRO_STACK_GAP * (metRows.length - 1) - metTitleH * metRows.length - metFixedH.reduce(function(a, b) { return a + b; }, 0);   // what is left for the maps themselves
      var metWeights = metroCfgs.map(function(c, i) { return c.weight || metViews[i].h / metViews[i].w; });
      var metRowWeights = metRows.map(function(row, ri) { return metFixedH[ri] ? 0 : metWeights[row[0]]; });   // a row is as tall as its first box; the ones beside it keep their own height
      var metWeightSum = metRowWeights.reduce(function(a, b) { return a + b; }, 0) || 1, metSlotY = PAD;
      var metOwnAvail = H - 2 * PAD - SHOT_METRO_STACK_GAP * (metroCfgs.length - 1) - metTitleH * metroCfgs.length;   // the height a box would get with one row each
      var metOwnSum = metWeights.reduce(function(a, b) { return a + b; }, 0);
      var metBottomRows = [];   // rows marked "anchor": "bottom" are stacked up from the bottom edge instead of down from the top
      metRows.forEach(function(row, ri) {
        var h = metFixedH[ri] || metAvail * metRowWeights[ri] / metWeightSum, rowX = PAD;
        var metFirst = metSlots.length, metIsBottom = metroCfgs[row[0]].anchor === 'bottom';
        var metRowY = metroCfgs[row[0]].below_panel && !metIsBottom ? Math.max(metSlotY, PAD + panelH + 14) : metSlotY;   // "below_panel": true puts a row at the top right, under the legend panel
        row.forEach(function(i, k) {
          var w = metroCfgs[i].width === 'panel' ? panelW : metroCfgs[i].width || SHOT_METRO_COL_W;   // a box may be wider than the rest ("width"); "panel" makes it exactly as wide as the legend panel
          var hh = k === 0 || metroCfgs[i].same_height ? h : metroCfgs[i].height || metOwnAvail * metWeights[i] / metOwnSum;   // beside boxes: the row's height if "same_height", else the height they would have had in the column
          // a box beside another lines up with the bottom of the row
          metSlots.push({ cfg: metroCfgs[i], view: metViews[i], x: rowX, y: metRowY + (h - hh), w: w, h: hh });
          rowX += w;
        });
        if (metroCfgs[row[0]].anchor_x === 'right') {   // "anchor_x": "right" puts the row against the right edge
          for (var mrk = metFirst; mrk < metSlots.length; mrk++) { metSlots[mrk].x += W - PAD - rowX; metSlots[mrk].right = true; }
        }
        if (metroCfgs[row[0]].left_of_panel) {   // "left_of_panel": true puts the row along the top, its right end just left of the legend panel
          var metLpShift = W - PAD - panelW - 14 - rowX;
          for (var mrl = metFirst; mrl < metSlots.length; mrl++) { metSlots[mrl].x += metLpShift; metSlots[mrl].right = true; }
        }
        if (metIsBottom) metBottomRows.push({ from: metFirst, to: metSlots.length, h: h, y0: metSlotY, right: metroCfgs[row[0]].anchor_x === 'right' });
        else metSlotY = metRowY + metTitleH + h + SHOT_METRO_STACK_GAP;
      });
      // boxes stacked up the right edge must stay below the legend panel (top right): if they would not, they are all made a little shorter
      var metRightRows = metBottomRows.filter(function(r) { return r.right; });
      if (metRightRows.length) {
        var metRightH = metRightRows.reduce(function(a, r) { return a + r.h; }, 0);
        var metRightRoom = H - PAD - (PAD + panelH + 14) - metRightRows.length * metTitleH - SHOT_METRO_STACK_GAP * (metRightRows.length - 1);
        if (metRightRoom > 0 && metRightH > metRightRoom) {
          var metShrink = Math.max(0.5, metRightRoom / metRightH);
          metRightRows.forEach(function(r) {
            r.h *= metShrink;
            for (var msk = r.from; msk < r.to; msk++) metSlots[msk].h *= metShrink;
          });
        }
      }
      var metBottomYs = { left: H - PAD, right: H - PAD };   // the left and right corners each get their own stack
      for (var mbi = metBottomRows.length - 1; mbi >= 0; mbi--) {
        var mbr = metBottomRows[mbi], mbSide = mbr.right ? 'right' : 'left';
        metBottomYs[mbSide] -= metTitleH + mbr.h;
        for (var mbk = mbr.from; mbk < mbr.to; mbk++) metSlots[mbk].y = metBottomYs[mbSide] + (mbr.h - metSlots[mbk].h);   // lined up with the bottom of the row
        metBottomYs[mbSide] -= SHOT_METRO_STACK_GAP;
      }
      if (metroCfgs[0].center_on_map && metSlots.length) {   // "center_on_map": true pushes the legend panel and the boxes down until the first box is centred (vertically) on the picture, where the map is centred
        var metLast = metSlots[metSlots.length - 1];
        metDy = Math.max(0, Math.min(H / 2 - (metSlots[0].y + (metTitleH + metSlots[0].h) / 2), H - PAD - (metLast.y + metTitleH + metLast.h)));   // never past the bottom edge
        metSlots.forEach(function(sl) { sl.y += metDy; });
      }
    }
    // An isolated area (a district, county or city on its own) has the whole picture to itself, so nothing keeps its units out from under the
    // legend panel (top right) except this fit: the same one the metro layouts use, with the panel as the only obstacle when there are no boxes.
    if (true) {   // every picture: a statewide one without metro boxes (South Dakota, Wyoming) is also as big and as centred as the panel allows
      // as big as it can be, centred in the room right of the narrow boxes; shrink a little at a time until no unit touches the legend panel
      // (top right) or a wider box. A unit touches when one of its outline points (or a point along a long edge) lies inside the area.
      var metObst = [];
      // the units that must stay clear: those of the isolated area (not the islands, which have boxes of their own) or, for a city, its outline
      var fitShapes = !individual ? (framedShapes.length ? framedShapes : shapes) : opts.by === 'city' ? [] : subjectShapes.filter(function(s) { return islandSet.indexOf(s) < 0; });
      var cityBoxOf = individual && opts.by === 'city' ? cityBoxByName[opts.key] : null;
      metObst.push({ x0: W - PAD - panelW - 14, y0: -1e9, x1: 1e9, y1: PAD + metDy + panelH + 14 });
      metSlots.forEach(function(sl) {
        if (sl.right) metObst.push({ x0: sl.x - SHOT_METRO_GAP, y0: sl.y - 1, x1: 1e9, y1: sl.y + metTitleH + sl.h + 1 });
        else if (!metroLeft || sl.x + sl.w > PAD + SHOT_METRO_COL_W + 0.5) metObst.push({ x0: -1e9, y0: sl.y - 1, x1: sl.x + sl.w + SHOT_METRO_GAP, y1: sl.y + metTitleH + sl.h + 1 });
      });
      var metHits = function(s, o, fx, fy, k) {
        for (var r = 0; r < s.rings.length; r++) {
          var ring = s.rings[r], qx = 0, qy = 0;
          for (var j = 0; j < ring.length; j++) {
            var px = fx + (ring[j][0] - box.x) * k, py = fy + (ring[j][1] - box.y) * k;
            if (px > o.x0 && px < o.x1 && py > o.y0 && py < o.y1) return true;
            if (j) {
              var d = Math.max(Math.abs(px - qx), Math.abs(py - qy));
              if (d > 6) {
                for (var t = 1, nt = Math.ceil(d / 6); t < nt; t++) {
                  var ix = qx + (px - qx) * t / nt, iy = qy + (py - qy) * t / nt;
                  if (ix > o.x0 && ix < o.x1 && iy > o.y0 && iy < o.y1) return true;
                }
              }
            }
            qx = px; qy = py;
          }
        }
        return false;
      };
      // at each size it tries the middle first, then sliding the map right or left in the room, before shrinking further
      var metTryFracs = [0.5, 0.75, 1, 0.25, 0], metTryFracsY = metDy ? [0.5] : [0.5, 0.75, 1], metFound = false;   // with "center_on_map" the map stays centred vertically (level with the boxes) and shrinks instead of sliding down
        // sideways first, then down
      for (var fitTry = 0; fitTry < 80 && !metFound; fitTry++) {
        for (var tf = 0; tf < metTryFracs.length * metTryFracsY.length && !metFound; tf++) {
          var fracX = metTryFracs[tf % metTryFracs.length], fracY = metTryFracsY[Math.floor(tf / metTryFracs.length)];
          var fitX = PAD + metroLeft + (regionW - box.w * cs) * fracX, fitY = PAD + (H - 2 * PAD - box.h * cs) * fracY, clash = false;
          for (var fi = 0; fi < fitShapes.length && !clash; fi++) {
            var fs = fitShapes[fi], fb = fs.bbox;
            var fx0 = fitX + (fb[0] - box.x) * cs, fx1 = fitX + (fb[2] - box.x) * cs, fy0 = fitY + (fb[1] - box.y) * cs, fy1 = fitY + (fb[3] - box.y) * cs;
            for (var oi = 0; oi < metObst.length && !clash; oi++) {
              var ob = metObst[oi];
              if (fx1 > ob.x0 && fx0 < ob.x1 && fy1 > ob.y0 && fy0 < ob.y1 && metHits(fs, ob, fitX, fitY, cs)) clash = true;
            }
          }
          if (!clash && individual && opts.by === 'city') {   // a city is only an outline: look for points of it under each obstacle, a grid of them
            var cbx0 = fitX + (cityBoxOf[0] - box.x) * cs, cbx1 = fitX + (cityBoxOf[2] - box.x) * cs, cby0 = fitY + (cityBoxOf[1] - box.y) * cs, cby1 = fitY + (cityBoxOf[3] - box.y) * cs;
            for (var co = 0; co < metObst.length && !clash; co++) {
              var cob = metObst[co], gx0 = Math.max(cob.x0, cbx0, 0), gx1 = Math.min(cob.x1, cbx1, W), gy0 = Math.max(cob.y0, cby0, 0), gy1 = Math.min(cob.y1, cby1, H);
              for (var gx = gx0; gx < gx1 && !clash; gx += 8) {
                for (var gy = gy0; gy < gy1; gy += 8) {
                  if (measure.isPointInPath(holePath, box.x + (gx - fitX) / cs, box.y + (gy - fitY) / cs)) { clash = true; break; }
                }
              }
            }
          }
          if (!clash) { metFound = true; metFitFrac = fracX; metFitFracY = fracY; }
        }
        if (!metFound) cs *= 0.985;
      }
    }
    var bs = cs * box.w / base.w;   // the page's baseScale that gives that, with the view being `box`
    var S = SHOT_WIDTH_PX / W, outW = SHOT_WIDTH_PX, outH = Math.round(H * S);
    var shotCv = document.createElement('canvas');
    shotCv.width = outW;
    shotCv.height = outH;

    // --- swap the page's canvas for the picture's, draw, and put everything back ---
    var saved = { canvas: canvas, ctx: ctx, dpr: dpr, baseScale: baseScale, offX: offX, offY: offY, view: view, hoverShape: hoverShape,
                  brushCursor: brushCursor, lod: lodForScale, fills: districtFillLod, pieces: overlayPieces, highlight: highlightDistrict,
                  unitsIn: showUnitsInDistrict, labels: showDistrictLabels, countyRes: showCountyResults, cityRes: showCityResults,
                  countyBord: showCountyBorders, cityBord: showCityBorders,
                  ids: shapes.map(function(s) { return s.districtId; }) };
    var recolorAll = function() { for (var i = 0; i < shapes.length; i++) recolorShape(shapes[i]); };
    shotBinned = !!opts.binned;   // reset in the finally below
    var mapOffX = PAD + metroLeft + (regionW - box.w * cs) * metFitFrac, mapOffY = PAD + (H - 2 * PAD - box.h * cs) * metFitFracY;
    var subCfg = { mode: mode, county: groupCounty, city: groupCity };
    var bgCfg = opts.by === 'district' ? { mode: 'districts', county: false, city: false } : { mode: 'units', county: true, city: false };
    var needBg = !!holePath && (subCfg.mode !== bgCfg.mode || subCfg.county !== bgCfg.county || subCfg.city !== bgCfg.city);
    function applyLayer(cfg) {
      var asUnits = cfg.mode === 'units';
      for (var u = 0; u < shapes.length; u++) shapes[u].districtId = asUnits ? null : saved.ids[u];
      districtExtentVersion++;
      districtFillLod = asUnits ? [{}, {}, {}] : saved.fills;
      overlayPieces = asUnits ? [] : saved.pieces;
      showDistrictLabels = asUnits ? false : saved.labels;
      highlightDistrict = false;
      showUnitsInDistrict = false;
      showCountyResults = asUnits ? cfg.county : saved.countyRes;
      showCityResults = asUnits ? cfg.city : saved.cityRes;
      showCountyBorders = cfg.county || saved.countyBord;
      showCityBorders = cfg.city || saved.cityBord;
      cityFillByName = {};
      computeGroupPopScale();
      recolorAll();
    }
    async function renderLayer(cfg) {
      applyLayer(cfg);
      await settle();
    }
    async function settle() {
      borderCache = null; borderHoldUntil = 0; borderFineAfter = 0; motionUntil = 0; basemapBusyUntil = 0;
      draw();
      if (basemapOn && geoProj) {
        var t0 = Date.now();
        while (Date.now() - t0 < 8000) {
          await shotSleep(250);
          if (basemapMetaState !== 'idle' && !tilesInFlight && !tileQueue.length && !buildQueue.length) break;
        }
        await shotSleep(150);
        draw();
      }
    }
    shotBusy = true;
    shotMinBorderPx = SHOT_MIN_BORDER * S;
    var savedBorderBase = borderBase, savedDistrictBorder = districtBorderBase, savedCountyBorder = countyBorderBase, savedCityBorder = cityBorderBase;
    var savedSeamPlug = SEAM_PLUG_WIDTH, savedDistrictPlug = DISTRICT_PLUG_WIDTH, plugK = saved.dpr / S;
    SEAM_PLUG_WIDTH *= plugK;
    DISTRICT_PLUG_WIDTH *= plugK;
    var savedBudget = BORDER_PIXEL_BUDGET, savedSafe = borderSafeMode;
    BORDER_PIXEL_BUDGET = SHOT_BORDER_BUDGET;
    districtBorderBase *= SHOT_BORDER_SCALE;
    countyBorderBase *= SHOT_BORDER_SCALE;
    cityBorderBase *= SHOT_BORDER_SCALE;
    if (currentState && currentState.geo === 'blockgroup') borderBase = 0;   // block groups are drawn as colour only
    try {
      canvas = shotCv;
      ctx = shotCv.getContext('2d');
      dpr = S;
      baseScale = bs;
      offX = mapOffX;
      offY = mapOffY;
      view = { x: box.x, y: box.y, w: box.w, h: box.h };
      hoverShape = null;
      brushCursor = null;
      lodForScale = function() { return 0; };   // the finest outlines: the picture is far sharper than the screen

      // --- the finished picture: map, watermark, legend ---
      var out = document.createElement('canvas');
      out.width = outW;
      out.height = outH;
      var oc = out.getContext('2d');
      var pageBg = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim() || '#0e0f11';
      oc.fillStyle = basemapOn && geoProj ? BM.bg : pageBg;
      oc.fillRect(0, 0, outW, outH);
      var total = S * cs, outlineTransform = [total, 0, 0, total, S * mapOffX - box.x * total, S * mapOffY - box.y * total];
      var DIM = 'rgba(10, 11, 13, 0.74)';
      if (needBg) {
        await renderLayer(bgCfg);
        oc.drawImage(shotCv, 0, 0);
        oc.fillStyle = DIM;
        oc.fillRect(0, 0, outW, outH);
        await renderLayer(subCfg);
        var mask = document.createElement('canvas');
        mask.width = outW;
        mask.height = outH;
        var mc = mask.getContext('2d');
        mc.setTransform(outlineTransform[0], 0, 0, outlineTransform[3], outlineTransform[4], outlineTransform[5]);
        mc.fillStyle = '#000000';
        mc.strokeStyle = '#000000';
        mc.lineWidth = SEAM_PLUG_WIDTH / cs;
        mc.lineJoin = 'bevel';
        mc.fill(holePath);
        mc.stroke(holePath);
        var sc2 = shotCv.getContext('2d');
        sc2.save();
        sc2.setTransform(1, 0, 0, 1, 0, 0);
        sc2.globalCompositeOperation = 'destination-in';
        sc2.drawImage(mask, 0, 0);
        sc2.restore();
        mask.width = mask.height = 1;
        oc.drawImage(shotCv, 0, 0);
      } else {
        await renderLayer(subCfg);
        oc.drawImage(shotCv, 0, 0);
        if (holePath) {
          var ov = document.createElement('canvas');
          ov.width = outW;
          ov.height = outH;
          var o2 = ov.getContext('2d');
          o2.fillStyle = DIM;
          o2.fillRect(0, 0, outW, outH);
          o2.globalCompositeOperation = 'destination-out';
          o2.setTransform(outlineTransform[0], 0, 0, outlineTransform[3], outlineTransform[4], outlineTransform[5]);
          o2.fillStyle = '#000000';
          o2.strokeStyle = '#000000';
          o2.lineWidth = SEAM_PLUG_WIDTH / cs;
          o2.lineJoin = 'bevel';
          o2.fill(holePath);
          o2.stroke(holePath);
          oc.drawImage(ov, 0, 0);
          ov.width = ov.height = 1;
        }
      }
      var insetX = PAD;
      for (var gi = 0; gi < islandGroups.length; gi++) {
        var grp = islandGroups[gi], ix0 = Infinity, iy0 = Infinity, ix1 = -Infinity, iy1 = -Infinity;
        grp.shapes.forEach(function(s) {
          if (s.bbox[0] < ix0) ix0 = s.bbox[0];
          if (s.bbox[1] < iy0) iy0 = s.bbox[1];
          if (s.bbox[2] > ix1) ix1 = s.bbox[2];
          if (s.bbox[3] > iy1) iy1 = s.bbox[3];
        });
        var imx = (ix1 - ix0) * 0.12 + 1e-6, imy = (iy1 - iy0) * 0.12 + 1e-6;
        var ib = { x: ix0 - imx, y: iy0 - imy, w: ix1 - ix0 + 2 * imx, h: iy1 - iy0 + 2 * imy };
        var isc = Math.min(SHOT_INSET_MAX_W / ib.w, SHOT_INSET_MAX_H / ib.h), iw = ib.w * isc, ih = ib.h * isc;
        var icv = document.createElement('canvas');
        icv.width = Math.max(2, Math.round(iw * S));
        icv.height = Math.max(2, Math.round(ih * S));
        canvas = icv;
        ctx = icv.getContext('2d');
        baseScale = isc * ib.w / base.w;
        offX = 0;
        offY = 0;
        view = { x: ib.x, y: ib.y, w: ib.w, h: ib.h };
        await settle();
        var ipx = insetX * S, ipy = (H - PAD - ih) * S;
        oc.save();
        shotRoundPath(oc, ipx, ipy, icv.width, icv.height, 12 * S);
        oc.clip();
        oc.drawImage(icv, ipx, ipy);
        oc.restore();
        oc.save();
        shotRoundPath(oc, ipx, ipy, icv.width, icv.height, 12 * S);
        oc.lineWidth = 2 * S;
        oc.strokeStyle = 'rgba(255, 255, 255, 0.4)';
        oc.stroke();
        oc.scale(S, S);
        oc.font = '600 13px "IBM Plex Sans", sans-serif';
        var lw = oc.measureText(grp.cfg.name).width + 16;
        var lx = Math.max(12, insetX + iw / 2 - lw / 2), ly = H - PAD - ih - 32;
        shotRoundPath(oc, lx, ly, lw, 24, 7);
        oc.fillStyle = 'rgba(14, 15, 18, 0.88)';
        oc.fill();
        oc.textAlign = 'center';
        oc.textBaseline = 'middle';
        oc.fillStyle = 'rgba(255, 255, 255, 0.95)';
        oc.fillText(grp.cfg.name, lx + lw / 2, ly + 13);
        oc.restore();
        insetX += iw + 14;
        icv.width = icv.height = 1;
      }
      if (metSlots.length) {
        for (var mti = 0; mti < metSlots.length; mti++) {
          var metSl = metSlots[mti], metCfg = metSl.cfg, metV = metSl.view, metH = metSl.h, metW = metSl.w, metY = metSl.y;
          var metWant = metH / metW, metVw = metV.w, metVh = metV.h;
          if (metVh / metVw < metWant) metVh = metVw * metWant; else metVw = metVh / metWant;   // widen or heighten the area to fit the box's shape
          var metB = { x: metV.x + metV.w / 2 - metVw / 2, y: metV.y + metV.h / 2 - metVh / 2, w: metVw, h: metVh };
          var metCv = document.createElement('canvas');
          metCv.width = Math.max(2, Math.round(metW * S));
          metCv.height = Math.max(2, Math.round(metH * S));
          canvas = metCv;
          ctx = metCv.getContext('2d');
          baseScale = (metW / metB.w) * metB.w / base.w;
          offX = 0;
          offY = 0;
          view = metB;
          await settle();
          var metPx = metSl.x * S, metPy = (metY + metTitleH) * S;
          oc.drawImage(metCv, metPx, metPy);
          oc.save();
          oc.scale(S, S);
          oc.fillStyle = '#000000';   // the black bar with the name, above the map
          oc.fillRect(metSl.x, metY, metW, metTitleH);
          oc.font = '600 14px "IBM Plex Sans", sans-serif';
          oc.textAlign = 'center';
          oc.textBaseline = 'middle';
          oc.fillStyle = 'rgba(255, 255, 255, 0.96)';
          oc.fillText(metCfg.name, metSl.x + metW / 2, metY + metTitleH / 2 + 1, metW - 20);
          oc.lineWidth = 2;
          oc.strokeStyle = 'rgba(255, 255, 255, 0.4)';
          oc.strokeRect(metSl.x, metY, metW, metTitleH + metH);   // one outline around the bar and the map
          oc.restore();
          metCv.width = metCv.height = 1;
        }
      }
      oc.setTransform(S, 0, 0, S, 0, 0);
      if (areaTitle) {
        oc.save();
        oc.font = WM_FONT;
        var titleW = oc.measureText(areaTitle).width + 2 * WM_PADX;
        shotRoundPath(oc, PAD, PAD, titleW, WM_H, 12);
        oc.fillStyle = 'rgba(14, 15, 18, 0.92)';
        oc.fill();
        oc.lineWidth = 1;
        oc.strokeStyle = 'rgba(255, 255, 255, 0.16)';
        oc.stroke();
        oc.textAlign = 'left';
        oc.textBaseline = 'middle';
        oc.fillStyle = 'rgba(255, 255, 255, 0.96)';
        oc.fillText(areaTitle, PAD + WM_PADX, PAD + WM_H / 2 + 1);
        oc.restore();
      }
      var px = W - PAD - panelW, py = PAD + metDy, tx = px + PANEL_PADX, ty = py + PANEL_PADY;
      oc.save();
      shotRoundPath(oc, px, py, panelW, panelH, 14);
      oc.fillStyle = 'rgba(14, 15, 18, 0.92)';
      oc.fill();
      oc.lineWidth = 1;
      oc.strokeStyle = 'rgba(255, 255, 255, 0.16)';
      oc.stroke();
      oc.textAlign = 'left';
      oc.textBaseline = 'middle';
      oc.font = PANEL_WM_FONT;
      oc.fillStyle = 'rgba(255, 255, 255, 0.96)';
      oc.fillText(WM_TEXT, tx, ty + 14);
      ty += 28 + 7;
      oc.beginPath();
      oc.moveTo(tx, ty);
      oc.lineTo(tx + innerW, ty);
      oc.lineWidth = 1;
      oc.strokeStyle = 'rgba(255, 255, 255, 0.14)';
      oc.stroke();
      ty += 7;
      if (statName) {
        oc.font = '600 13px "IBM Plex Sans", sans-serif';
        oc.fillStyle = 'rgba(255, 255, 255, 0.65)';
        oc.fillText(statName, tx, ty + 11);
        ty += 22;
      }
      if (statText) {
        var fsz = 30;
        for (; fsz > 15; fsz--) {
          oc.font = '700 ' + fsz + 'px "IBM Plex Sans", sans-serif';
          if (oc.measureText(statText).width <= innerW) break;
        }
        oc.fillStyle = '#ffffff';
        oc.fillText(statText, tx, ty + 21);
        ty += 44;
      }
      ty += 8;
      if (legend) {
        oc.translate(tx, ty);
        oc.scale(K, K);
        shotDrawLegend(oc, legend);
      }
      oc.restore();
      if (basemapOn && geoProj) {
        oc.save();
        oc.font = '400 11px "IBM Plex Sans", sans-serif';
        oc.textAlign = 'left';
        oc.textBaseline = 'alphabetic';
        oc.fillStyle = 'rgba(255, 255, 255, 0.55)';
        oc.fillText('Map data © OpenStreetMap contributors · OpenFreeMap · OpenMapTiles', PAD, H - 14);
        oc.restore();
      }

      var blob = await shotBlob(out, 'image/png'), ext = 'png';
      if (!blob || blob.size > 4.8e6) {
        blob = await shotBlob(out, 'image/jpeg', 0.95);
        ext = 'jpg';
        if (blob && blob.size > 4.9e6) blob = await shotBlob(out, 'image/jpeg', 0.88);
      }
      out.width = out.height = 1;
      if (!blob) throw new Error('the browser could not make the picture');
      var slug = (mapNameInput.value.trim() || 'civitas-map').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'civitas-map';
      var url = URL.createObjectURL(blob), a = document.createElement('a');
      a.href = url;
      var byName = opts.by === 'units' ? geoUnit(true).replace(/\s+/g, '-') : opts.by;
      var what = individual ? byName + '-' + areaTitle.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') + (solid ? '-solid' : '-detail')
                            : 'statewide-' + byName;
      a.download = slug + '-' + what + '.' + ext;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function() { URL.revokeObjectURL(url); }, 4000);
    } finally {
      canvas = saved.canvas; ctx = saved.ctx; dpr = saved.dpr; baseScale = saved.baseScale; offX = saved.offX; offY = saved.offY;
      view = saved.view; hoverShape = saved.hoverShape; brushCursor = saved.brushCursor; lodForScale = saved.lod;
      districtFillLod = saved.fills; overlayPieces = saved.pieces; highlightDistrict = saved.highlight; showUnitsInDistrict = saved.unitsIn; showDistrictLabels = saved.labels;
      showCountyResults = saved.countyRes; showCityResults = saved.cityRes;
      showCountyBorders = saved.countyBord; showCityBorders = saved.cityBord;
      for (var r = 0; r < shapes.length; r++) shapes[r].districtId = saved.ids[r];
      districtExtentVersion++;
      cityFillByName = {};
      computeGroupPopScale();
      shotBinned = false;
      recolorAll();
      shotCv.width = shotCv.height = 1;
      if (shapeLayerCanvas) { shapeLayerCanvas.width = 1; shapeLayerCanvas.height = 1; }
      borderCache = null; drawnState = null;
      shotBusy = false;
      shotMinBorderPx = 0;
      borderBase = savedBorderBase;
      districtBorderBase = savedDistrictBorder;
      SEAM_PLUG_WIDTH = savedSeamPlug;
      BORDER_PIXEL_BUDGET = savedBudget;
      borderSafeMode = savedSafe;
      DISTRICT_PLUG_WIDTH = savedDistrictPlug;
      countyBorderBase = savedCountyBorder;
      cityBorderBase = savedCityBorder;
      resizeCanvas();
      computeFit();
      draw();
    }
  }
  // The screenshot menu's "Map layer": any election race (margin or turnout) or demographic layer. The map is switched to it for the
  // picture and put back as it was afterwards. opts.layer is null for "as shown on the map now".
  async function shotSwitchLayer(spec) {
    if (shiftMode) setShiftMode(false);
    if (spec.kind === 'demo') {
      if (spec.year) setDemoYear(spec.year);
      if (spec.from && spec.to) { chgFrom = spec.from; chgTo = spec.to; chgFromSel.value = chgFrom; chgToSel.value = chgTo; chgSyncButton(); }
      popKey = spec.key;
      layerMode = 'population';
      computePopScale();
      syncLayerUI();
      recomputeDistricts();
      return;
    }
    var race = raceByKey(spec.key);
    if (!race) return;
    electionView = spec.view === 'turnout' && race.group !== 'more' ? 'turnout' : 'margin';
    if (electionView === 'turnout') await ensureRaceTurnouts();
    selectedRaceKey = race.key;
    layerMode = 'election';
    Object.keys(raceButtonEls).forEach(function(k) { raceButtonEls[k].classList.remove('active'); });
    if (raceButtonEls[race.key]) raceButtonEls[race.key].classList.add('active');
    loadRace(race);
    await lastRaceLoad;
    syncLayerUI();
  }
  async function shotRestoreLayer(sv) {
    setDemoYear(sv.year);
    chgFrom = sv.from; chgTo = sv.to; chgFromSel.value = chgFrom; chgToSel.value = chgTo; chgSyncButton();
    electionView = sv.view;
    popKey = sv.popKey;
    selectedRaceKey = sv.raceKey;
    Object.keys(raceButtonEls).forEach(function(k) { raceButtonEls[k].classList.remove('active'); });
    if (sv.race && activeRace !== sv.race) { loadRace(sv.race); await lastRaceLoad; }
    layerMode = sv.mode;
    if (sv.mode === 'population') computePopScale();
    if (sv.shift) setShiftMode(true);
    else if (sv.mode === 'election' && sv.raceKey && raceButtonEls[sv.raceKey]) raceButtonEls[sv.raceKey].classList.add('active');
    syncLayerUI();
    recomputeDistricts();
  }
  async function renderShotWithLayer(opts) {
    if (!opts.layer) return renderShot(opts);
    var sv = { mode: layerMode, popKey: popKey, raceKey: selectedRaceKey, race: activeRace, view: electionView, shift: shiftMode,
               year: demoYear, from: chgFrom, to: chgTo };
    try {
      await shotSwitchLayer(opts.layer);
      await renderShot(opts);
    } finally {
      await shotRestoreLayer(sv);
    }
  }
  var shotRunning = false;
  function takeScreenshot(opts) {
    if (shotRunning) return;
    if (!shapes.length) { alert('Open a map first.'); return; }
    shotRunning = true;
    showExportLoading('Rendering screenshot…');
    setTimeout(function() {
      renderShotWithLayer(opts).catch(function(err) {
        alert('Could not make the screenshot: ' + (err && err.message || err));
      }).then(function() { shotRunning = false; hideExportLoading(); });
    }, 60);
  }
  (function() {
    var modal = document.getElementById('shot-modal'), areaSelect = document.getElementById('shot-area-select');
    var scopeRadios = document.getElementsByName('shot-scope'), byRadios = document.getElementsByName('shot-by'), aspectRadios = document.getElementsByName('shot-aspect');
    var areaField = document.getElementById('shot-area-field');
    var layerSelect = document.getElementById('shot-layer-select'), viewChoice = document.getElementById('shot-view-choice'), viewRadios = document.getElementsByName('shot-view');
    // Three menus, like the map's own layer panel: the kind of layer (an election or a demographic), its category (an election's year,
    // a demographic's heading) and the specific layer.
    var typeSelect = document.getElementById('shot-layer-type'), catSelect = document.getElementById('shot-layer-cat'), distSelect = document.getElementById('shot-layer-dist'), layerTree = null;
    var yearSel = document.getElementById('shot-layer-year'), fromSel = document.getElementById('shot-layer-from'), toSel = document.getElementById('shot-layer-to');
    function fillSelect(sel, list) {
      sel.innerHTML = '';
      list.forEach(function(o) {
        var el = document.createElement('option');
        el.value = o[0];
        el.textContent = o[1];
        sel.appendChild(el);
      });
    }
    function buildLayerTree() {
      var elections = [], byYear = {};
      var DIST = { house: 'U.S. House (Separate)', senate: 'State Senate', assembly: lowerChamber() };
      allRaces.forEach(function(r) {
        var y = byYear[r.year];
        if (!y) { y = byYear[r.year] = { name: r.year, items: [], subs: {} }; elections.push(y); }
        if (r.group !== 'more' || r.moreGroup === 'statewide') { y.items.push(['race:' + r.key, r.label === 'U.S. House' ? 'U.S. House (Combined)' : r.label]); return; }
        var g = r.moreGroup === 'senate' ? 'senate' : r.moreGroup === 'assembly' ? 'assembly' : 'house';
        if (!y.subs[g]) y.subs[g] = [];
        y.subs[g].push(['race:' + r.key, r.label]);
      });
      elections.forEach(function(y) {   // each district group is one entry of the third menu, its districts a fourth
        ['house', 'senate', 'assembly'].forEach(function(g) { if (y.subs[g]) y.items.push(['grp:' + g, DIST[g]]); });
      });
      var demos = [], cur = null, keyOf = new Map();
      Object.keys(demoButtons).forEach(function(k) { keyOf.set(demoButtons[k], k); });
      Array.prototype.forEach.call(demoList.querySelectorAll('.race-year-label, .race-box'), function(el) {
        if (el.classList.contains('race-year-label')) { cur = { name: el.textContent.trim().replace(/\s*\([^)]*\)\s*$/, ''), items: [] }; demos.push(cur); return; }
        var k = keyOf.get(el);
        if (k === undefined) return;
        if (!cur) { cur = { name: 'Population', items: [] }; demos.push(cur); }
        cur.items.push(['demo:' + k, el.title]);
      });
      return { elections: elections.filter(function(g) { return g.items.length; }), demographics: demos.filter(function(g) { return g.items.length; }) };
    }
    function fillLayerChoices() {
      layerTree = buildLayerTree();
      var types = [['cur', 'As shown on the map now']];
      if (layerTree.elections.length) types.push(['elections', 'Elections']);
      if (layerTree.demographics.length) types.push(['demographics', 'Demographics']);
      fillSelect(typeSelect, types);
      fillSelect(yearSel, [['2024', '2024'], ['2020', '2020']]);
      yearSel.value = demoYear;
      var years = [['2000', '2000'], ['2010', '2010'], ['2020', '2020'], ['2024', '2024']];
      fillSelect(fromSel, years);
      fillSelect(toSel, years);
      fromSel.value = chgFrom;
      toSel.value = chgTo;
      typeSelect.value = 'cur';
      syncType();
    }
    function syncType() {
      var t = typeSelect.value, groups = t === 'elections' ? layerTree.elections : t === 'demographics' ? layerTree.demographics : [];
      catSelect.hidden = layerSelect.hidden = !groups.length;
      distSelect.hidden = yearSel.hidden = fromSel.hidden = toSel.hidden = true;
      if (groups.length) {
        fillSelect(catSelect, groups.map(function(g, i) { return [String(i), g.name]; }));
        syncCat();
      } else syncView();
    }
    function syncCat() {
      var t = typeSelect.value, groups = t === 'elections' ? layerTree.elections : layerTree.demographics, g = groups[Number(catSelect.value) || 0];
      fillSelect(layerSelect, g ? g.items : []);
      // a demographic category has a Year menu (2020 or 2024), except Population, whose layers carry their own years, and
      // Population Change, whose layer is its two years (From and To)
      var demo = t === 'demographics' && !!g, chg = demo && g.name === 'Population Change';
      yearSel.hidden = !demo || chg || g.name === 'Population';
      fromSel.hidden = toSel.hidden = !chg;
      layerSelect.hidden = chg;
      syncLayer();
    }
    function syncLayer() {   // a district group (U.S. House, State Senate, State House) has a fourth menu with its districts
      var t = typeSelect.value, v = layerSelect.value, g = t === 'elections' && v.indexOf('grp:') === 0 ? layerTree.elections[Number(catSelect.value) || 0].subs[v.slice(4)] : null;
      distSelect.hidden = !g;
      if (g) fillSelect(distSelect, g);
      syncView();
    }
    function chosenLayer() {
      if (typeSelect.value === 'cur') return '';
      return distSelect.hidden ? layerSelect.value : distSelect.value;
    }
    function syncView() {
      var v = chosenLayer(), race = v.indexOf('race:') === 0 ? raceByKey(v.slice(5)) : null;
      viewChoice.hidden = !race || race.group === 'more';
    }
    typeSelect.addEventListener('change', syncType);
    catSelect.addEventListener('change', syncCat);
    layerSelect.addEventListener('change', syncLayer);
    distSelect.addEventListener('change', syncView);
    function checkedValue(radios) { for (var i = 0; i < radios.length; i++) if (radios[i].checked) return radios[i].value; return ''; }
    function radioFor(radios, value) { for (var i = 0; i < radios.length; i++) if (radios[i].value === value) return radios[i]; return null; }
    function hasDistricts() { return districtCount > 0 && shapes.some(function(s) { return s.districtId !== null; }); }
    function hasCities() { return Object.keys(cityPathByName).length > 0; }
    function fillAreaChoices(by) {
      var opts = [];
      if (by === 'district') {
        var seen = {};
        shapes.forEach(function(s) { if (s.districtId !== null) seen[s.districtId] = true; });
        Object.keys(seen).map(Number).sort(function(a, b) { return a - b; }).forEach(function(k) { opts.push([String(k), districtLabel(k)]); });
      } else if (by === 'county') {
        var counties = {};
        shapes.forEach(function(s) { if (s.county) counties[s.county] = true; });
        Object.keys(counties).sort().forEach(function(c) { opts.push([c, c]); });
      } else {
        Object.keys(cityPathByName).sort().forEach(function(c) { opts.push([c, c]); });
      }
      var keep = areaSelect.getAttribute('data-by') === by ? areaSelect.value : '';
      areaSelect.innerHTML = '';
      opts.forEach(function(o) {
        var el = document.createElement('option');
        el.value = o[0];
        el.textContent = o[1];
        areaSelect.appendChild(el);
      });
      areaSelect.setAttribute('data-by', by);
      if (keep) areaSelect.value = keep;
    }
    function sync() {
      var by = checkedValue(byRadios), scope = checkedValue(scopeRadios);
      var individualRadio = radioFor(scopeRadios, 'individual');
      individualRadio.disabled = by === 'units';   // the precincts / block groups only have the statewide picture
      individualRadio.parentNode.classList.toggle('disabled', by === 'units');
      if (by === 'units' && scope === 'individual') { radioFor(scopeRadios, 'statewide').checked = true; scope = 'statewide'; }
      var showArea = scope === 'individual' && by !== 'units';
      areaField.hidden = !showArea;
      document.getElementById('shot-metro-field').hidden = scope !== 'statewide' || !(currentState && SHOT_METROS[currentState.base]);
      if (showArea) {
        document.getElementById('shot-area-label').textContent = by === 'city' ? 'City' : by === 'county' ? 'County' : 'District';
        document.getElementById('shot-show-units-label').textContent = 'Show the ' + geoUnit(true) + ' inside it';
        fillAreaChoices(by);
      }
    }
    for (var ri = 0; ri < scopeRadios.length; ri++) scopeRadios[ri].addEventListener('change', sync);
    for (var rj = 0; rj < byRadios.length; rj++) byRadios[rj].addEventListener('change', sync);
    document.getElementById('nav-screenshot').addEventListener('click', function() {
      document.getElementById('export-menu').hidden = true;
      if (!shapes.length) { alert('Open a map first.'); return; }
      document.getElementById('shot-by-units-label').textContent = capFirst(geoUnit(true));
      radioFor(scopeRadios, 'statewide').checked = true;
      radioFor(aspectRadios, '1x1').checked = true;
      document.getElementById('shot-bins').checked = false;
      radioFor(byRadios, hasDistricts() ? 'district' : 'units').checked = true;
      [['district', hasDistricts()], ['city', hasCities()]].forEach(function(c) {
        var radio = radioFor(byRadios, c[0]);
        radio.disabled = !c[1];
        radio.parentNode.classList.toggle('disabled', !c[1]);
        if (!c[1] && radio.checked) radioFor(byRadios, 'units').checked = true;
      });
      sync();
      fillLayerChoices();
      radioFor(viewRadios, electionView === 'turnout' ? 'turnout' : 'margin').checked = true;
      syncView();
      modal.hidden = false;
    });
    document.getElementById('shot-cancel-btn').addEventListener('click', function() { modal.hidden = true; });
    modal.addEventListener('mousedown', function(e) { if (e.target === modal) modal.hidden = true; });
    document.getElementById('shot-go-btn').addEventListener('click', function() {
      var by = checkedValue(byRadios), scope = checkedValue(scopeRadios);
      if (scope === 'individual' && by !== 'units' && !areaSelect.value) { alert('Pick a ' + by + ' first.'); return; }
      modal.hidden = true;
      var lv = chosenLayer(), layer = lv.indexOf('race:') === 0 ? { kind: 'race', key: lv.slice(5), view: checkedValue(viewRadios) }
        : lv.indexOf('demo:') === 0 ? { kind: 'demo', key: lv.slice(5), year: yearSel.hidden ? null : yearSel.value,
                                          from: fromSel.hidden ? null : fromSel.value, to: toSel.hidden ? null : toSel.value } : null;
      takeScreenshot({ layer: layer, by: by, scope: scope, key: areaSelect.value, showUnits: document.getElementById('shot-show-units').checked,
                       aspect: checkedValue(aspectRadios), binned: document.getElementById('shot-bins').checked,
                       metros: scope === 'statewide' && !document.getElementById('shot-metro-field').hidden && document.getElementById('shot-metros').checked });
    });
    document.addEventListener('keydown', function(e) { if (e.key === 'Escape') modal.hidden = true; });
  })();
  function saveGeoJSONFile(name, doc) {
    var blob = new Blob([JSON.stringify(doc)], { type: 'application/geo+json' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = (name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'civitas-map') + '.geojson';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function() { URL.revokeObjectURL(url); }, 2000);
  }
  document.getElementById('readonly-copy').addEventListener('click', saveCopyOfSharedMap);

  var BLOCK_STATIC_KEYS = ['totreg', 'pop', 'pop20', 'pop10', 'pop00'].concat(ETH_SUM_KEYS, EDU_KEYS, AGE_KEYS, ORIGIN_KEYS, LANG_KEYS, INC_KEYS, HOUS_KEYS, POP_MORE_KEYS);
  var BLOCK_DYNAMIC_KEYS = ['dem', 'rep', 'other', 'third'].concat(SHIFT_KEYS);
  editor = createCivitasBlocks({
    dataDir: function() { return currentState.dataDir; },
    unit: function() { return geoUnit(false); },
    readOnly: function() { return mapReadOnly; },
    cityBox: function(name) { return cityBoxByName[name] && cityPathByName[name] ? cityBoxByName[name] : null; },
    inCity: cityContains,
    cityRings: function(name) { return cityRingsByName[name] || null; },
    path: function(s) { return shapePath(s, 0); },
    staticKeys: function() { return BLOCK_STATIC_KEYS; },
    dynamicKeys: function() { return BLOCK_DYNAMIC_KEYS; },
    allKeys: function() { return BLOCK_STATIC_KEYS.concat(BLOCK_DYNAMIC_KEYS); },
    voteWeighted: function(key) { return key === 'totreg' || POP_MORE_KEYS.indexOf(key) >= 0; },
    shapes: function(next) {
      if (detailShape && detailShape._parent && detailShape._atoms && next.indexOf(detailShape) < 0) {
        var first = detailShape._atoms[0];
        for (var q = 0; q < next.length; q++) {
          var c = next[q];
          if (c._atoms ? c._atoms.indexOf(first) >= 0 : (c._children && c._children.indexOf(first) >= 0)) { detailShape = c; break; }
        }
      }
      shapes = next; adjCache = null; countyAggCache = {};
      shapeIndexVersion++; districtExtentVersion++;   // the shape index and district boxes are rebuilt for the new list
    },
    markDirty: markDistrictDirty,
    geometryChanged: function() { computeDistrictBorders(); draw(); },
    refresh: recomputeDistricts,
    meta: function() { return { count: districtCount, mode: districtColorMode, names: districtNames, locked: districtLocked }; },
    setMeta: function(m) {
      districtCount = Math.max(0, Math.min(1000, m.count | 0));
      districtCountInput.value = districtCount;
      districtColorMode = m.mode === 'by-lean' ? 'by-lean' : 'by-district';
      districtModeByDistrictBtn.classList.toggle('active', districtColorMode === 'by-district');
      districtModeByLeanBtn.classList.toggle('active', districtColorMode === 'by-lean');
      districtNames = m.names;
      districtLocked = m.locked;
      if (activeDistrictId !== null && activeDistrictId > districtCount) activeDistrictId = null;
      markAllBordersDirty();
    },
    changed: function() { hasUnsavedChanges = true; },
    persist: saveDraft,
    zoom: zoomToBox
  });

  renderHomeSavedList();
  restoreFromHash();
  { var rdRaw = recomputeDistricts; recomputeDistricts = function() { pstatsMapStamp++; return rdRaw.apply(this, arguments); }; }   // the map changed: the stats page's kept totals are stale
  renderPrecinctStats = dbgWrap('renderPrecinctStats', renderPrecinctStats);
  pstatsAggregate = dbgWrap('pstatsAggregate', pstatsAggregate);
  renderPstatsChart = dbgWrap('renderPstatsChart', renderPstatsChart);
  drawPstatsScatter = dbgWrap('drawPstatsScatter', drawPstatsScatter);
  openStats = dbgWrap('openStats', openStats);
  renderDistrictLean = dbgWrap('renderDistrictLean', renderDistrictLean);
  renderStatsExtras = dbgWrap('renderStatsExtras', renderStatsExtras);
  recomputeDistricts = dbgWrap('recomputeDistricts', recomputeDistricts);
  // Timed only while a performance report records (each costs two clock reads per call otherwise skipped).
  draw = dbgWrap('map redraw', draw, true);
  panFast = dbgWrap('slide last frame (pan/zoom)', panFast, true);
  drawBasemap = dbgWrap('background map', drawBasemap, true);
  drawBasemapLabels = dbgWrap('background map labels', drawBasemapLabels, true);
  drawRasterDistrictBorders = dbgWrap('district border tracing', drawRasterDistrictBorders, true);
  buildNext = dbgWrap('background tile decode', buildNext, true);
  drawHoverOutline = dbgWrap('hover outline', drawHoverOutline, true);
  pickAt = dbgWrap('find shape under pointer', pickAt, true);
  showDetail = dbgWrap('info panel update', showDetail, true);
  shapesUnderBrush = dbgWrap('find shapes under brush', shapesUnderBrush, true);
  paintAlong = dbgWrap('paint stroke step', paintAlong, true);
  endPaint = dbgWrap('finish stroke', endPaint, true);
  computeDistrictBorders = dbgWrap('district outlines rebuild', computeDistrictBorders, true);
  renderDistrictList = dbgWrap('district list panel', renderDistrictList, true);
  updateDistrictInfo = dbgWrap('district info panel', updateDistrictInfo, true);
  refreshGroupColors = dbgWrap('county/city recolor', refreshGroupColors, true);
  syncLayerUI = dbgWrap('layer controls update', syncLayerUI, true);
  saveDraftNow = dbgWrap('autosave draft', saveDraftNow, true);
  resizeCanvas = dbgWrap('canvas resize', resizeCanvas, true);
  glRenderShapes = dbgWrap('gpu shape drawing', glRenderShapes, true);
  glRebuildChunks = dbgWrap('gpu pieces rebuild', glRebuildChunks, true);
  glJobDone = dbgWrap('gpu triangles received', glJobDone, true);
})();
</script>
"""
    html = html.replace("__BUILD_ID__", str(int(time.time())))
    # The states in the page: the one just built, and any other whose data has been built before.
    # What the page needs from a state is a handful of constants written in its module. Importing a state module also reads that
    # state's election files (to define its races), which is slow, so the constants are remembered in data/.page_info.json beside
    # the stamp (size and modified time) of the files they come from, and another state's module is imported only when it changed.
    _page_attrs = ("STATE_KEY", "STATE_KEY_BG", "BUILD_BLOCK_GROUPS", "STATE_BASE", "STATE_NAME", "CONG_DISTRICTS", "SOURCES_JS",
                   "CITY_NOTE_HTML", "STATE_AREAS_JS", "SHOT_INSETS", "SHOT_METROS", "DIRECTION_BANDS", "PRESETS_JS", "LOWER_CHAMBER")
    _info_path = os.path.join(CIVITAS_DIR, "data", ".page_info.json")
    _here = os.path.dirname(os.path.abspath(__file__))

    def _module_stamp(name):
        stamp = []
        for fname in (name + ".py", "civitas_common.py"):
            st = os.stat(os.path.join(_here, fname))
            stamp.append([fname, st.st_size, st.st_mtime_ns])
        return stamp
    try:
        with open(_info_path, encoding="utf-8") as f:
            page_info = json.load(f)
    except (OSError, ValueError):
        page_info = {}

    def _remember(name, mod):
        try:
            page_info[name] = {"stamp": _module_stamp(name), "attrs": {a: getattr(mod, a, None) for a in _page_attrs}}
            with open(_info_path, "w", encoding="utf-8") as f:
                json.dump(page_info, f)
        except (OSError, TypeError, ValueError):
            pass
    page_states = []
    for name in STATE_MODULES:
        try:
            if name == _state_mod.__name__:
                mod = _state_mod
                _remember(name, mod)
            else:
                known = page_info.get(name)
                if known and known.get("stamp") == _module_stamp(name):
                    mod = types.SimpleNamespace(**known["attrs"])
                else:
                    mod = importlib.import_module(name)
                    _remember(name, mod)
        except Exception as err:
            print(f"page: state module {name} could not be loaded ({err!r}); left out of the page")
            continue
        if mod is not _state_mod and not all(os.path.exists(os.path.join(CIVITAS_DIR, "data", k, "races.json"))
                                              for k in [mod.STATE_KEY] + ([mod.STATE_KEY_BG] if mod.BUILD_BLOCK_GROUPS else [])):
            print(f"page: {mod.STATE_NAME} has not been built yet; left out of the page")
            continue
        page_states.append(mod)

    def _state_js(mod, key, geo):
        return ("    '%s': { key: '%s', base: '%s', label: '%s', geo: '%s', dataDir: 'data/%s/', districts: %d, population: %d, population20: %d },\n"
                % (key, key, mod.STATE_BASE, mod.STATE_NAME, geo, key, mod.CONG_DISTRICTS,
                   POP_TOTALS.get(key) or _geometry_total(key, "pop"), _geometry_total(key, "pop20")))
    states_js = "".join(_state_js(m, m.STATE_KEY, "precinct") + (_state_js(m, m.STATE_KEY_BG, "blockgroup") if m.BUILD_BLOCK_GROUPS else "")
                        for m in page_states)
    by_base = lambda f: "({" + ", ".join("%s: %s" % (json.dumps(m.STATE_BASE), f(m)) for m in page_states) + "})[currentState.base] || ''"
    html = html.replace("__STATES_JS__", states_js)
    html = html.replace("__SOURCES__", by_base(lambda m: "(" + m.SOURCES_JS + ")"))
    html = html.replace("__CITY_NOTE__", "(" + by_base(lambda m: json.dumps(m.CITY_NOTE_HTML)) + ")")
    html = html.replace("__STATE_AREAS_JS__", "{" + ", ".join("%s: %s" % (json.dumps(m.STATE_BASE), m.STATE_AREAS_JS) for m in page_states if getattr(m, "STATE_AREAS_JS", None)) + "}")
    html = html.replace("__SHOT_INSETS_JS__", json.dumps({m.STATE_BASE: m.SHOT_INSETS for m in page_states if getattr(m, "SHOT_INSETS", None)}))
    html = html.replace("__SHOT_METROS_JS__", json.dumps({m.STATE_BASE: m.SHOT_METROS for m in page_states if getattr(m, "SHOT_METROS", None)}))
    html = html.replace("__DIRECTION_BANDS_JS__", json.dumps({m.STATE_BASE: m.DIRECTION_BANDS for m in page_states if getattr(m, "DIRECTION_BANDS", None)}))
    html = html.replace("__PRESETS_JS__","".join(m.PRESETS_JS for m in page_states))
    html = html.replace("__LOWER_CHAMBERS_JS__", "{" + ", ".join("%s: %s" % (json.dumps(m.STATE_BASE), json.dumps(m.LOWER_CHAMBER)) for m in page_states) + "}")
    html = html.replace("__LOWER_CHAMBER_LIST__", ", ".join(json.dumps(n) for n in sorted({m.LOWER_CHAMBER for m in page_states})))
    html = html.replace("__STATE_KEY__", page_states[0].STATE_KEY).replace("__STATE_BASE__", page_states[0].STATE_BASE)
    with open(HTML_OUT_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    print("wrote", HTML_OUT_PATH, "bytes(KB):", len(html.encode("utf-8")) / 1e3)


STAMP_PATH = os.path.join(CIVITAS_DIR, "data", ".build_stamp.json")


# ============================================================================
# Rebuild detection and data builds
# Decides what is out of date and rebuilds it.
# ============================================================================
def base_fingerprint():
    """Hash of everything behind the map geometry, demographics and the block-group overlay: the shape and
    demographic code, their settings, and the Census/TIGER/ACS input files. It deliberately leaves out the
    election-result inputs and code, so changing only results does not rebuild the geometry."""
    files = [BG_ZIP_PATH, COUNTY_GEOJSON_PATH, COUNTY_CSV_PATH, CITIES_PATH, os.path.join(DEMO_DIR, VAP22_CSV),
             os.path.join(DEMO_DIR, VAP18_CSV), os.path.join(DEMO_DIR, VAP16_CSV), BG10_PATH,
             os.path.join(DEMO_DIR, ETH_CSV), os.path.join(DEMO_DIR, EDU_CSV), os.path.join(DEMO_DIR, AGE_CSV),
             os.path.join(DEMO_DIR, ORIGIN_CSV), os.path.join(DEMO_DIR, LANG_CSV), os.path.join(DEMO_DIR, INC_CSV),
             os.path.join(DEMO_DIR, VAP20_CSV), os.path.join(DEMO_DIR, VAP_ACS_CSV),
             os.path.join(DEMO_DIR, ETH20_CSV), os.path.join(DEMO_DIR, EDU20_CSV), os.path.join(DEMO_DIR, AGE20_CSV),
             os.path.join(DEMO_DIR, ORIGIN20_CSV), os.path.join(DEMO_DIR, LANG20_CSV), os.path.join(DEMO_DIR, INC20_CSV),
             os.path.join(DEMO_DIR, HOUSING_CSV), os.path.join(DEMO_DIR, HOUSING20_CSV)] + \
            [os.path.join(DEMO_DIR, c["csv"]) for c in CVAP_SOURCES.values()]
    for cfg in POP_SOURCES.values():
        files.append(os.path.join(DEMO_DIR, cfg["csv"]))
        if "block_csv" in cfg:
            files.append(os.path.join(DEMO_DIR, cfg["block_csv"]))
    return _hash_inputs(
        (slugify, overlay_areas, transfer_weights, build_dasymetric_points, locate_points, overlay_transfer, load_block_groups, records_shape_hash, save_overlay_cache,
         load_bg_population, load_bg_ethnicity, load_bg_education, load_bg_age, load_tract_origin,
         load_bg_language, load_bg_income, load_bg_housing, load_bg_vap_2020, load_bg_vap_acs, load_bg_cvap,
         allocate_old_bg_population, points_to_block_group_index, old_bg_transfer, allocate_acs_vap_old_bg, interpolate_to_block_groups, ring_to_path, geom_to_path, snap_to_grid,
         simplify_as_coverage, _in_chunks, albers_raw, _polygonal, _mean_width, heal_coverage, build_geometry, merge_county_shapes, build_county_borders, border_line_paths,
         *STATE_HASH_FUNCS, load_tiger_city_shapes, _plain_city_name, _tidy_city, _polygons, load_city_shapes, city_map_shapes, assign_cities, build_city_borders, write_data),
        ("STATE_KEY", "STATE_KEY_BG", "BUILD_BLOCK_GROUPS", "BG_ZIP_PATH", "EQUAL_AREA_CRS", "POP_STATE_FIPS",
         "POP_SOURCES", "POP_FIELDS", "ETH_VARS", "ETH_CSV", "EDU_CSV", "EDU_FIELDS", "EDU_GROUPS", "AGE_CSV",
         "AGE_FIELDS", "AGE_GROUPS", "AGE_MIDPOINTS", "ORIGIN_CSV", "ORIGIN_VARS", "LANG_CSV", "LANG_FIELDS",
         "LANG_GROUPS", "INC_CSV", "INC_FIELDS", "INC_GROUPS", "INC_TOP_GROUPS", "INC_MED_VAR", "VAP20_CSV",
         "VAP20_VAR", "VAP_ACS_CSV", "ETH20_CSV", "ETH20_VARS", "AGE20_CSV", "AGE20_VAR_FMT", "EDU20_CSV", "ORIGIN20_CSV",
         "LANG20_CSV", "INC20_CSV", "HOUSING_CSV", "HOUSING20_CSV", "HOUSING_FIELDS", "YB_MIDS", "YB_MIDS20", "DEMO20_FIELDS", "VAP22_CSV", "VAP22_URL", "VAP18_CSV", "VAP18_URL", "VAP16_CSV", "VAP16_URL", "KEEP_WATER_BGS", "DROP_BGS", "CVAP_SOURCES",
         "OLD_BLOCK_SHAPES", "COUNTY_GEOJSON_PATH", "COUNTY_CSV_PATH", "COUNTY_TOLERANCE", "CITIES_PATH", "CITIES_CRS", "GRID_UNIT",
         "COVERAGE_TOLERANCE", "GAP_HOLE_WIDTH_KM", "GAP_EDGE_CLOSE_KM", "OVERLAP_MAX_SHARE", "STATE_PROJECTION", "COUNTY_FILTER", "TARGET_W", "TOLERANCE", "ZIP_PATH"),
        files)


def data_outputs_exist():
    keys = [STATE_KEY] + ([STATE_KEY_BG] if BUILD_BLOCK_GROUPS else [])
    return all(
        os.path.exists(os.path.join(CIVITAS_DIR, "data", k, "races.json"))
        and os.path.exists(os.path.join(CIVITAS_DIR, "data", k, "geometry", "manifest.json"))
        for k in keys
    )


def _geometry_total(key, field):
    """Sum of one population field over every unit of a written geometry layer (0 if the layer is not built yet).
    Read from the written files so it is right even when the data build was skipped as unchanged."""
    gdir = os.path.join(CIVITAS_DIR, "data", key, "geometry")
    sidecar = os.path.join(gdir, ".totals.json")
    try:
        with open(os.path.join(gdir, "manifest.json"), encoding="utf-8") as f:
            files = json.load(f)["files"]
        # The sum only changes when a geometry file does, so it is kept beside them under their name/size/mtime stamp
        # and the (large) files are read again only after a rebuild.
        stamp = []
        for name in ["manifest.json"] + list(files):
            st = os.stat(os.path.join(gdir, name))
            stamp.append([name, st.st_size, st.st_mtime_ns])
        cached = {"stamp": stamp, "totals": {}}
        try:
            with open(sidecar, encoding="utf-8") as f:
                loaded = json.load(f)
            if loaded.get("stamp") == stamp:
                cached = loaded
        except (OSError, ValueError, AttributeError):
            pass
        if field in cached["totals"]:
            return cached["totals"][field]
        total = 0.0
        for fname in files:
            with open(os.path.join(gdir, fname), encoding="utf-8") as f:
                total += sum(r.get(field, 0) or 0 for r in json.load(f)["records"])
        cached["totals"][field] = int(round(total))
        try:
            with open(sidecar, "w", encoding="utf-8") as f:
                json.dump(cached, f)
        except OSError:
            pass
        return cached["totals"][field]
    except (OSError, ValueError, KeyError):
        return 0


def build_data(records=None):
    t_start = [time.time()]

    def stage(text):   # one line per stage with how long it took, so a slow one is easy to see (this function is not part of the build fingerprint)
        now = time.time()
        print(f"[stage] {text}: {now - t_start[0]:.0f}s", flush=True)
        t_start[0] = now

    print("[stage] loading sources and the precinct records ...", flush=True)
    srcs = load_all_sources()
    records = records if records is not None else extract_records()
    attach_sources_to_precincts(records, srcs)
    stage("sources and precinct records done")
    bg_records = interpolate_to_block_groups(records, srcs, base_fingerprint()) if BUILD_BLOCK_GROUPS else None
    stage("block groups interpolated and cached")
    POP_TOTALS[STATE_KEY] = int(round(sum(r.get("pop", 0) for r in records)))
    if bg_records is not None:
        POP_TOTALS[STATE_KEY_BG] = int(round(sum(r.get("pop", 0) for r in bg_records)))
    print("[stage] precinct map: healing, snapping and simplifying the shapes, then the cities ...", flush=True)
    geo_records, W, H = build_geometry(records)
    stage("precinct map geometry done")
    write_data(records, geo_records, W, H, STATE_KEY)
    stage("precinct map files written")
    if BUILD_BLOCK_GROUPS:
        print("[stage] block group map: healing, snapping and simplifying the shapes, then the cities ...", flush=True)
        bg_geo_records, bgW, bgH = build_geometry(bg_records)
        stage("block group map geometry done")
        write_data(bg_records, bg_geo_records, bgW, bgH, STATE_KEY_BG)
        stage("block group map files written")


def rebuild_result_sets(stale_years):
    """Rewrite only the vote files of the given election years (plus races.json), reusing the geometry,
    demographics and cached precinct->block-group overlay from the last full build.

    Returns (done, records); done is False if a full build is needed (the map shapes changed, or there is no
    usable cache), and `records` is whatever was already extracted so the full build need not redo it."""
    keys = race_keys_for(stale_years)
    use_old = [k for k in keys if "swdb" in RACES[k]]
    cache = load_overlay_cache() if BUILD_BLOCK_GROUPS else {}
    if cache is None:
        print("no overlay cache from a previous full build; doing a full build")
        return False, None
    t_stage = [time.time()]

    def stage(name):
        now = time.time()
        print(f"[timing] {name}: {now - t_stage[0]:.0f}s")
        t_stage[0] = now

    records = extract_records()
    stage("read the 2024 precinct file")
    if BUILD_BLOCK_GROUPS and (str(cache["base_fp"]) != base_fingerprint()
                               or str(cache["geom_hash"]) != records_shape_hash(records)):
        print("the precinct shapes or registration changed (or the cache is out of date); doing a full build")
        return False, records
    stage("check the cache")

    srcs = ov_by_set = None
    if use_old:
        srcs = load_all_sources(use_old)
        stage("load the older elections' precinct maps and results")
        attach_sources_to_precincts(records, srcs)
        stage("allocate older results onto the 2024 precincts")
    bg_units = None
    if BUILD_BLOCK_GROUPS:
        pid, bgi, area, nbg = cache["pid"], cache["bgi"], cache["a"], int(cache["nbg"])
        w = transfer_weights(pid, area, cache["f"], len(records))
        ov_by_set = {}
        if use_old:
            _, bg_m = load_block_groups()
            b_geoms = list(bg_m.geometry.values)
            for set_name, src_set in srcs.items():
                ov_set = overlay_transfer(src_set["geoms"], b_geoms, f"{set_name} precincts -> block groups")
                ov_by_set[set_name] = (ov_set, transfer_weights(ov_set["pid"], ov_set["a"], ov_set["f"], len(src_set["geoms"])))
            stage("overlay older precincts onto block groups")
        race_bg = bg_race_votes([str(g) for g in cache["geoid"]], keys) if "bg_race_votes" in globals() else {}   # standard-format states: already allocated onto the block groups
        # Those arrays have one entry per kept block group, in the cache's geoid order; the others have one per block group of the
        # whole overlay (nbg), which keep_idx points into. (With block groups dropped, the two differ.)
        row_of_unit = range(len(cache["geoid"])) if race_bg else cache["keep_idx"]
        for rkey in ([] if race_bg else keys):
            race_bg[rkey] = {}
            for f in race_sides():
                if rkey in use_old:
                    set_name = RACES[rkey]["swdb"]["set"]
                    ov_set, w_set = ov_by_set[set_name]
                    src, p_idx, t_idx, ww = srcs[set_name]["races"][rkey][f], ov_set["pid"], ov_set["tid"], w_set
                else:
                    src, p_idx, t_idx, ww = np.array([r["races"][rkey].get(f, 0.0) for r in records]), pid, bgi, w
                dst = np.bincount(t_idx, weights=src[p_idx] * ww, minlength=nbg)
                race_bg[rkey][f] = np.rint(dst)
                print(f"  {rkey}.{f}: source {src.sum():,.0f} -> block groups {dst.sum():,.0f}")
        bg_units = [
            {"precinct": str(g), "county": str(c),
             "races": {rk: {f: float(race_bg[rk][f][i]) for f in race_sides()} for rk in keys}}
            for i, g, c in zip(row_of_unit, cache["geoid"], cache["county"])
        ]
        stage("allocate to block groups")

    ok = write_races_index(STATE_KEY, write_race_sets(records, STATE_KEY, keys))
    stage("write the precinct vote files")
    if bg_units is not None:
        ok = write_races_index(STATE_KEY_BG, write_race_sets(bg_units, STATE_KEY_BG, keys)) and ok
        stage("write the block group vote files")
    return ok, records


def _load_stamps():
    try:
        with open(STAMP_PATH, encoding="utf-8") as f:
            stamps = json.load(f)
        if isinstance(stamps.get("states"), dict):
            return stamps
    except (OSError, ValueError):
        pass
    return {"states": {}}


def _save_stamps(stamps):
    try:
        os.makedirs(os.path.dirname(STAMP_PATH), exist_ok=True)
        with open(STAMP_PATH, "w", encoding="utf-8") as f:
            json.dump(stamps, f)
    except (OSError, TypeError) as err:
        print(f"could not write build stamp ({err!r}); the next run will rebuild the data")


# ============================================================================
# Presets
# Builds the ready-made district maps shipped with the app.
# ============================================================================
def _preset_inverse(p):
    """Map coordinates -> (lon, lat) for the map's Albers projection."""
    d = math.pi / 180
    phi1, phi2, phi0, lam0 = p["lat1"] * d, p["lat2"] * d, p["lat0"] * d, p["lon0"] * d
    n = (math.sin(phi1) + math.sin(phi2)) / 2
    c = math.cos(phi1) ** 2 + 2 * n * math.sin(phi1)
    rho0 = math.sqrt(c - 2 * n * math.sin(phi0)) / n

    def inv(X, Y):
        x = np.asarray(X, dtype=float) / p["scale"] + p["xmin"]
        y = p["ymax"] - np.asarray(Y, dtype=float) / p["scale"]
        dy = rho0 - y
        rho = np.sqrt(x * x + dy * dy)
        th = np.arctan2(x, dy)
        s = (c - rho * rho * n * n) / (2 * n)
        lon = (lam0 + th / n) / d
        lon = np.where(lon < -180, lon + 360, lon)   # past the 180th meridian (Alaska's Aleutians) the source files use positive longitudes
        return lon, np.arcsin(np.clip(s, -1, 1)) / d

    return inv


def _preset_forward(p):
    """(lon, lat) -> map coordinates."""
    d = math.pi / 180
    phi1, phi2, phi0, lam0 = p["lat1"] * d, p["lat2"] * d, p["lat0"] * d, p["lon0"] * d
    n = (math.sin(phi1) + math.sin(phi2)) / 2
    c = math.cos(phi1) ** 2 + 2 * n * math.sin(phi1)
    rho0 = math.sqrt(c - 2 * n * math.sin(phi0)) / n

    def fwd(lon, lat):
        rho = np.sqrt(c - 2 * n * np.sin(np.asarray(lat, dtype=float) * d)) / n
        dl = np.asarray(lon, dtype=float) - p["lon0"]
        dl = np.where(dl > 180, dl - 360, np.where(dl < -180, dl + 360, dl))   # wrap across the 180th meridian (the same as the page's projection)
        th = n * dl * d
        return (rho * np.sin(th) - p["xmin"]) * p["scale"], (p["ymax"] - (rho0 - rho * np.cos(th))) * p["scale"]

    return fwd


def _preset_to_map(geom, fwd):
    """A lon/lat geometry projected into map coordinates."""
    def ring(r):
        x, y = fwd([c[0] for c in r], [c[1] for c in r])
        return list(zip(x.tolist(), y.tolist()))

    out = []
    for poly in ([geom] if geom.geom_type == "Polygon" else list(geom.geoms)):
        if not poly.is_empty:
            out.append(shapely.Polygon(ring(poly.exterior.coords), [ring(h.coords) for h in poly.interiors]))
    return shapely.union_all([shapely.make_valid(o) for o in out]) if out else shapely.Polygon()


def _preset_features(path):
    """The features of a preset source as GeoJSON-style dicts: a GeoJSON file, or a zipped shapefile (as the
    redistricting commission publishes its maps; its DISTRICT column is read as the district number)."""
    if path.lower().endswith(".zip"):
        import geopandas
        import zipfile
        with zipfile.ZipFile(path) as zf:   # a shapefile inside a folder of the zip is not found by the bare zip path
            shps = [n for n in zf.namelist() if n.lower().endswith(".shp") and not n.startswith("__MACOSX")]
        gdf = geopandas.read_file("zip://" + path + ("!" + shps[0] if shps and "/" in shps[0] else ""))
        if len(gdf.columns) <= 1 and shps:
            # No attributes came through: the zip's .dbf is named in a different case than its .shp (SC_lower_2002.DBF next to
            # SC_Lower_2002.shp), which GDAL cannot pair up. Unpack the files under one name and read them from disk.
            import shutil
            import tempfile
            tmp = tempfile.mkdtemp(prefix="civitas_preset_")
            try:
                stem = os.path.splitext(os.path.basename(shps[0]))[0]
                with zipfile.ZipFile(path) as zf:
                    for n in zf.namelist():
                        base, ext = os.path.splitext(os.path.basename(n))
                        if base.lower() == stem.lower() and ext.lower() in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
                            with zf.open(n) as src, open(os.path.join(tmp, stem + ext.lower()), "wb") as dst:
                                shutil.copyfileobj(src, dst)
                gdf = geopandas.read_file(os.path.join(tmp, stem + ".shp"))
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        if gdf.crs is not None and not gdf.crs.is_geographic:
            gdf = gdf.to_crs("EPSG:4326")
        cols = {c.lower(): c for c in gdf.columns}
        st_col = cols.get("statefp") or cols.get("statefp10")
        if st_col is not None and gdf[st_col].astype(str).nunique() > 1:   # a nationwide Census file (us_cd112): keep this state's districts
            gdf = gdf[gdf[st_col].astype(str) == POP_STATE_FIPS].reset_index(drop=True)
        # DISTRICT (the commission's maps), or SLDUST10 / SLDUST (the Census TIGER state legislative district files)
        col = next((cols[k] for k in ("district", "id", "sldust10", "sldust", "sldlst10", "sldlst", "district_n", "districtn", "house") if k in cols), None)
        if col is None:   # the Census TIGER congressional district files: CD118FP, CD119FP, CD120FP, ...
            col = next((c for k, c in cols.items() if k.startswith("cd") and k.endswith("fp") and k[2:-2].isdigit()), None)
        if col is None:
            raise SystemExit(f"preset {os.path.basename(path)} has no DISTRICT column: {list(gdf.columns)}")
        import re

        def number(row):
            # some files leave the district column empty and only name the district ("State House District 11")
            v = row[col]
            if v is not None and re.fullmatch(r"\s*0*[A-Za-z]\s*", str(v)):   # lettered districts (Alaska's State Senate: "00A"): ranked below
                return str(v).strip().lstrip("0").upper()
            sub = re.fullmatch(r"\s*(?:\D*?)0*(\d+)([A-Za-z])\s*", str(v)) if v is not None else None
            if sub:   # a subdistrict ("26A", "State House District 26B"): kept whole, see below
                return sub.group(1) + sub.group(2).upper()
            m = re.search(r"(\d+)\s*$", str(v).strip()) if v is not None and not str(v).strip().isdigit() else None
            if m:   # "HD-001" -> 1
                return m.group(1)
            if v is None or not re.search(r"\d", str(v)):
                name = row[cols["dist_name"]] if "dist_name" in cols else ""
                m = re.search(r"(\d+)\s*$", str(name or "").strip())
                if m:
                    return m.group(1)
            return v
        nums = [number(row) for _, row in gdf.iterrows()]
        labels = [None] * len(nums)
        if nums and all(re.fullmatch(r"[A-Z]", str(n)) for n in nums):
            # A lettered map (Alaska's State Senate A-T): the letters in order become 1, 2, 3, ... and the name stays "District A".
            for rank, i in enumerate(sorted(range(len(nums)), key=lambda i: nums[i]), 1):
                labels[i] = "District %s" % nums[i]
                nums[i] = rank
        elif any(re.fullmatch(r"\d+[A-Z]", str(n)) for n in nums):
            # A map with subdistricts (South Dakota's 26A and 26B): every district, subdistrict or not, gets its own number in order
            # and its real name ("District 26A") is kept as the label that build_presets stores as the district's name.
            key = lambda n: (int(re.match(r"\d+", str(n)).group()), str(n)[len(re.match(r"\d+", str(n)).group()):])
            for rank, i in enumerate(sorted(range(len(nums)), key=lambda i: key(nums[i])), 1):
                labels[i] = "District %d%s" % key(nums[i])
                nums[i] = rank
        return [{"properties": {"id": n, "label": lab}, "geometry": mapping(row.geometry)}
                for n, lab, (_, row) in zip(nums, labels, gdf.iterrows())]
    with open(path, encoding="utf-8") as f:
        feats = json.load(f).get("features", [])
    for feat in feats:   # state GIS services name the number DISTRICT (or similar); the rest of the build reads "id"
        props = feat.get("properties") or {}
        if props.get("id") is None:
            low = {k.lower(): v for k, v in props.items()}
            feat["properties"] = {"id": next((low[k] for k in ("district_num", "district", "district_n", "name") if low.get(k) not in (None, "")), None)}
    return feats


def _read_legacy_district_features(raw):
    """_preset_features, plus a fallback for old state legislative shapefiles that name the district in DISTRICT2 / SD / LABEL
    (Georgia's 2003-2006 maps) instead of one of the columns it knows. It only runs where `raw` would have stopped the build with
    "has no DISTRICT column", so no existing preset changes. functools.wraps keeps inspect.getsource (and so the preset stamps)
    looking at the original function, so adding this did not make any state's presets stale."""
    import functools

    @functools.wraps(raw)
    def wrapper(path):
        try:
            return raw(path)
        except SystemExit as err:
            if not (str(path).lower().endswith(".zip") and "has no DISTRICT column" in str(err.code)):
                raise
        import re
        import shutil
        import tempfile
        import zipfile

        import geopandas
        tmp = tempfile.mkdtemp(prefix="civitas_preset_")
        try:
            with zipfile.ZipFile(path) as zf:
                shp = next(n for n in zf.namelist() if n.lower().endswith(".shp") and not n.startswith("__MACOSX"))
                stem = os.path.splitext(os.path.basename(shp))[0]
                for n in zf.namelist():   # unpacked under one name: the .dbf and .shp of an old file can differ in case
                    base, ext = os.path.splitext(os.path.basename(n))
                    if base.lower() == stem.lower() and ext.lower() in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
                        with zf.open(n) as src, open(os.path.join(tmp, stem + ext.lower()), "wb") as dst:
                            shutil.copyfileobj(src, dst)
            gdf = geopandas.read_file(os.path.join(tmp, stem + ".shp"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if gdf.crs is not None and not gdf.crs.is_geographic:
            gdf = gdf.to_crs("EPSG:4326")
        cols = {c.lower(): c for c in gdf.columns}
        for key in ("district2", "sd", "label"):
            col = cols.get(key)
            if col is not None and all(re.search(r"(\d+)\s*$", str(v)) for v in gdf[col]):
                break
        else:
            raise SystemExit(f"preset {os.path.basename(path)} has no DISTRICT column: {list(gdf.columns)}")
        return [{"properties": {"id": int(re.search(r"(\d+)\s*$", str(row[col])).group(1)), "label": None}, "geometry": mapping(row.geometry)}
                for _, row in gdf.iterrows()]
    return wrapper


_preset_features = _read_legacy_district_features(_preset_features)


def _preset_districts(path):
    """The source as (district numbers, lon/lat geometries); stray zero-area rings are dropped."""
    ids, geoms = [], []
    for feat in _preset_features(path):
        props = feat.get("properties") or {}
        try:
            did = int(props.get("id", props.get("district", props.get("NAME"))))
        except (TypeError, ValueError):
            raise SystemExit(f"preset district without a number: {props}")
        g = feat["geometry"]
        parts = []
        for poly in (g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]):
            ring = poly[0]
            if len(ring) < 4 or abs(shapely.Polygon(ring).area) < 1e-12:
                continue
            parts.append(shapely.make_valid(shapely.Polygon(ring, [h for h in poly[1:] if len(h) >= 4])))
        ids.append(did)
        geoms.append(shapely.union_all(parts) if parts else shapely.Polygon())
    return ids, geoms


def _preset_locate(tree, ids, lon, lat, snap=None):
    """The district of each point (-1 = none): inside a polygon, else the nearest one within `snap` degrees (PRESET_SNAP_DEG)."""
    snap = PRESET_SNAP_DEG if snap is None else snap
    pts = shapely.points(lon, lat)
    out = np.full(len(lon), -1, dtype=int)
    pi, gi = tree.query(pts, predicate="intersects")
    out[pi] = ids[gi]
    miss = np.nonzero(out < 0)[0]
    if len(miss):
        near, dist = tree.query_nearest(pts[miss], return_distance=True, all_matches=False)
        for k, g, dd in zip(near[0], near[1], dist):
            if dd <= snap:
                out[miss[k]] = ids[g]
    return out


def _preset_assign(state_key, ids, geoms):
    """Assign every block group / precinct of a map to a district: the one holding most of its voting-age people, with
    each census block that lies in another district as a block exception (what the Block tool saves). A block goes to
    the district holding most of its AREA; blocks no district line touches are decided by one corner, since the whole
    block is then on one side."""
    data_dir = os.path.join(CIVITAS_DIR, "data", state_key)
    with open(os.path.join(data_dir, "geometry", "manifest.json"), encoding="utf-8") as f:
        proj = json.load(f)["projection"]
    inv, fwd = _preset_inverse(proj), _preset_forward(proj)
    ids = np.array(ids)
    ll_tree = STRtree(geoms)
    mgeoms = [_preset_to_map(g, fwd) for g in geoms]
    mtree = STRtree(mgeoms)
    pieces = []
    for g in mgeoms:
        for poly in ([g] if g.geom_type == "Polygon" else list(g.geoms)):
            for r in [poly.exterior, *poly.interiors]:
                cs = list(r.coords)
                for i in range(0, len(cs) - 1, 40):
                    pieces.append(shapely.LineString(cs[i:i + 41]))
    btree = STRtree(pieces)

    assignments, overrides, seen = {}, {}, set()
    near_total = changed = 0
    block_area = off_area = 0.0
    for fn in sorted(glob.glob(os.path.join(data_dir, BLOCK_DIR_NAME, "atoms-*.json.gz"))):
        with gzip.open(fn, "rt", encoding="utf-8") as f:
            parents = json.load(f)["parents"]
        keys, recs = [], []
        for key, rs in parents.items():
            for r in rs:
                keys.append(key)
                recs.append(r)
        n = len(recs)
        first = np.empty((n, 2))
        boxes = np.empty((n, 4))
        polys = []
        for i, r in enumerate(recs):
            mp = r["p"]
            polys.append(mp)
            xs = [pt[0] for poly in mp for ring in poly for pt in ring]
            ys = [pt[1] for poly in mp for ring in poly for pt in ring]
            first[i] = (mp[0][0][0][0], mp[0][0][0][1])
            boxes[i] = (min(xs), min(ys), max(xs), max(ys))
        dist = np.full(n, -1, dtype=int)
        pi, gi = mtree.query(shapely.points(first[:, 0], first[:, 1]), predicate="intersects")
        dist[pi] = ids[gi]
        near_i, _ = btree.query(shapely.box(boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]), predicate="intersects")
        near = np.unique(near_i)
        near_total += len(near)
        for i in near:
            blk = shapely.make_valid(shapely.MultiPolygon([shapely.Polygon(poly[0], poly[1:]) for poly in polys[i] if len(poly[0]) >= 4]))
            best, best_area = -1, 0.0
            for g in mtree.query(blk, predicate="intersects"):
                a = blk.intersection(mgeoms[g]).area
                if a > best_area:
                    best, best_area = int(ids[g]), a
            block_area += blk.area
            if best >= 0:
                off_area += blk.area - best_area
                if best != dist[i]:
                    changed += 1
                dist[i] = best
        # A block that no district covers (the district files of some years leave thin gaps between neighbouring districts, so a
        # whole block can sit in one) would otherwise keep its block group's district. Give it the nearest district instead.
        gap = np.nonzero(dist < 0)[0]
        if len(gap):
            glon, glat = inv(first[gap, 0].tolist(), first[gap, 1].tolist())
            dist[gap] = _preset_locate(ll_tree, ids, np.asarray(glon), np.asarray(glat), PRESET_GAP_DEG)
        at = 0
        while at < n:
            key = keys[at]
            end = at
            while end < n and keys[end] == key:
                end += 1
            seen.add(key)
            tally = {}
            for i in range(at, end):
                if dist[i] >= 0:
                    tally[int(dist[i])] = tally.get(int(dist[i]), 0.0) + float(recs[i]["v"]) + 1e-12
            if tally:
                home = max(tally, key=tally.get)
                assignments[key] = home
                ov = {recs[i]["id"]: int(dist[i]) for i in range(at, end) if dist[i] >= 0 and dist[i] != home}
                if ov:
                    overrides[key] = ov
            at = end
    for fn in sorted(glob.glob(os.path.join(data_dir, "geometry", "precincts-*.json"))):
        with open(fn, encoding="utf-8") as f:
            records = json.load(f)["records"]
        for r in records:
            key = f"{r['county']}|{r['precinct']}"
            if key in seen or key in assignments:
                continue
            geom = _block_path_to_geom(r.get("d", ""))
            if geom.is_empty:
                continue
            pt = shapely.make_valid(geom).representative_point()
            lon, lat = inv([pt.x], [pt.y])
            d = int(_preset_locate(ll_tree, ids, lon, lat)[0])
            if d >= 0:
                assignments[key] = d
    print(f"  {state_key}: {len(assignments)} units assigned, {len(overrides)} split along district lines, "
          f"{sum(len(v) for v in overrides.values())} block exceptions ({near_total} blocks measured against a district "
          f"line, {changed} of them moved by area); {off_area / max(block_area, 1e-12):.2%} of the land in those blocks lies "
          f"in another district than the one its block was given (a block cannot be cut)")
    return {"assignments": assignments, "blockOverrides": overrides}


def build_presets():
    """Write every preset's map files and outlines (see PRESETS). Skipped while the source file, the block layer and
    this code are unchanged."""
    keys = [STATE_KEY] + ([STATE_KEY_BG] if BUILD_BLOCK_GROUPS else [])
    for preset_id, src, name in PRESETS:
        if not os.path.exists(src):
            print(f"preset {preset_id}: {src} not found, skipped")
            continue
        outs = {k: os.path.join(CIVITAS_DIR, "data", k, "presets") for k in keys}
        algos = []
        for k in keys:
            try:
                with open(os.path.join(CIVITAS_DIR, "data", k, BLOCK_DIR_NAME, BLOCK_STATE_NAME), encoding="utf-8") as f:
                    algos.append(json.load(f).get("algo"))
            except (OSError, ValueError):
                algos.append(None)
        if any(a is None for a in algos):
            print(f"preset {preset_id}: the block layer is not built, skipped")
            continue
        stamp = _hash_inputs((_preset_inverse, _preset_forward, _preset_to_map, _preset_features, _preset_districts, _preset_locate,
                              _preset_assign, build_presets), ("PRESET_SNAP_DEG", "PRESET_GAP_DEG"), [src]) + "|" + "|".join(algos)
        stamp_path = os.path.join(outs[keys[0]], preset_id + ".stamp")
        done = all(os.path.exists(os.path.join(o, preset_id + ".json")) for o in outs.values()) \
            and os.path.exists(os.path.join(outs[STATE_KEY], preset_id + "-districts.geojson"))
        try:
            with open(stamp_path, encoding="utf-8") as f:
                done = done and f.read() == stamp
        except OSError:
            done = False
        if done:
            print(f"preset {preset_id}: up to date")
            continue
        t0 = time.time()
        ids, geoms = _preset_districts(src)
        print(f"preset {preset_id}: {len(ids)} districts from {os.path.basename(src)}")
        for k in keys:
            os.makedirs(outs[k], exist_ok=True)
            body = _preset_assign(k, ids, geoms)
            names = {str(f["properties"]["id"]): f["properties"]["label"] for f in _preset_features(src) if f["properties"].get("label")}
            payload = {"state": k, "count": max(ids), "mode": "by-district", "names": names, "locked": {}, **body}
            with open(os.path.join(outs[k], preset_id + ".json"), "w", encoding="utf-8") as f:
                json.dump({"format": "civitas-map", "version": 1, "name": name, "payload": payload}, f, separators=(",", ":"))

        def rounded(c):
            return [round(c[0], 6), round(c[1], 6)] if isinstance(c[0], (int, float)) else [rounded(x) for x in c]

        features = []
        for feat in _preset_features(src):
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            features.append({"type": "Feature", "properties": {"id": props.get("id")},
                             "geometry": {"type": geom.get("type"), "coordinates": rounded(geom.get("coordinates", []))}})
        with open(os.path.join(outs[STATE_KEY], preset_id + "-districts.geojson"), "w", encoding="utf-8") as f:
            json.dump({"type": "FeatureCollection", "features": features}, f, separators=(",", ":"))
        with open(stamp_path, "w", encoding="utf-8") as f:
            f.write(stamp)
        print(f"preset {preset_id}: written in {time.time() - t0:.0f}s")


# ============================================================================
# Entry point
# Runs the whole build.
# ============================================================================
def main():
    t0 = time.time()
    force = "--force" in sys.argv or FORCE_REBUILD
    stamps = _load_stamps()
    st = stamps["states"].get(STATE_KEY)
    years = result_years()
    done = False
    records = None
    if not force and st and data_outputs_exist():
        try:
            fps = {y: group_fingerprint(y) for y in years}
            base_ok = st.get("base") == base_fingerprint()
        except (OSError, TypeError) as err:
            print(f"fingerprint unavailable ({err!r}); rebuilding data")
            base_ok = False
        if base_ok:
            POP_TOTALS.update(st.get("pop_totals", {}))
            stale = [y for y in years if st.get("groups", {}).get(y) != fps[y]]
            if not stale:
                print(f"{STATE_KEY}: data inputs and build code unchanged: skipping the data build, rewriting the "
                      "page only (set FORCE_REBUILD = True or pass --force to rebuild the data anyway)")
                done = True
            else:
                print(f"{STATE_KEY}: only the {', '.join(stale)} results changed; rebuilding just those "
                      "(geometry and demographics are reused)")
                done, records = rebuild_result_sets(stale)
                if done:
                    st.setdefault("groups", {}).update({y: fps[y] for y in stale})
                    _save_stamps(stamps)
    if not done:
        build_data(records)
        try:
            stamps["states"][STATE_KEY] = {
                "base": base_fingerprint(),
                "groups": {y: group_fingerprint(y) for y in years},
                "pop_totals": POP_TOTALS,
            }
            _save_stamps(stamps)
        except (OSError, TypeError) as err:
            print(f"could not write build stamp ({err!r}); the next run will rebuild the data")
    try:
        build_block_layer()
    except Exception:
        import traceback
        traceback.print_exc()
        print("block layer FAILED (see above): the page is still written, but the Block tool needs this data")
    build_presets()
    write_html()
    print("done in %.1fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
