"""State-independent helpers shared by build_all.py and the state modules (california.py and any later state): Census API
downloads, CSV caching, area/people overlay weights between two sets of shapes, and the build fingerprint hash."""
import numpy as np
import concurrent.futures
import json
import os
import re
import sys
import time
import hashlib
import inspect
import urllib.request
import csv
import geopandas as gpd
import shapely
from shapely import STRtree
from shapely import set_precision
from shapely.geometry import Polygon
from shapely.ops import unary_union


__all__ = ['CDP_NAMES', 'CdpName', 'load_tiger_city_shapes', '_plain_city_name', '_tidy_city', '_polygons', '_CENSUS_KEY', '_CENSUS_DEC_URL', '_census_get', '_num', '_state_counties', '_census_rows', '_write_csv', '_drop_stale_csv', '_read_counts', '_print_totals', 'overlay_areas', 'transfer_weights', 'locate_points', '_concat_cols', '_hash_inputs', 'MAIN_THIRD_SHARE', 'arrange_slots', 'add_house_third_columns']


_CENSUS_KEY = ""  # set the CENSUS_API_KEY environment variable (free key: https://api.census.gov/data/key_signup.html)


_CENSUS_DEC_URL = "https://api.census.gov/data/2020/dec/pl"


def _census_get(url, required=True):
    """GET one Census API query (the key is appended) and return its parsed JSON; None on failure if not required."""
    key = os.environ.get("CENSUS_API_KEY", _CENSUS_KEY).strip()
    if not key:
        raise SystemExit("The Census API requires a free key. Request one at https://api.census.gov/data/key_signup.html, "
                         "then set the CENSUS_API_KEY environment variable and re-run, or put your own CSV in the data folder.")
    req = urllib.request.Request(url + f"&key={key}", headers={"User-Agent": "civitas-build/1.0"})
    err = None
    for attempt in range(4):   # the Census servers sometimes time out (HTTP 502/503/504/524): wait and try again
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            err = e
            code = getattr(e, "code", None)
            if code is not None and code < 500:   # a real refusal (bad key, bad query): retrying will not help
                break
            if attempt < 3:
                time.sleep(5 * (attempt + 1))
    if not required:
        return None
    raise SystemExit(f"Census API request failed ({err!r}); check the key / network: {url[:120]}")


def _num(d, var):
    """A Census value as a non-negative int (the ACS "no data" sentinels and blanks become 0)."""
    try:
        return max(int(float(d[var])), 0)
    except (TypeError, ValueError):
        return 0


def _state_counties(fips):
    return [row[-1] for row in _census_get(f"{_CENSUS_DEC_URL}?get=NAME&for=county:*&in=state:{fips}")[1:]]


def _census_rows(tag, url, var_list, row_fn, fips, tracts=False):
    """Download `var_list` for every block group (or tract) of the state, one county at a time; row_fn(geoid, d)
    turns each record into one CSV row."""
    rows = []
    for cfp in _state_counties(fips):
        geo = "tract:*&in=state:%s%%20county:%s" if tracts else "block%%20group:*&in=state:%s%%20county:%s%%20tract:*"
        data = _census_get(f"{url}?get={var_list}&for=" + geo % (fips, cfp))
        hdr = data[0]
        for row in data[1:]:
            d = dict(zip(hdr, row))
            rows.append(row_fn(d["state"] + d["county"] + d["tract"] + ("" if tracts else d["block group"]), d))
        print(f"{tag}: county {cfp} -> {len(data) - 1} {'tracts' if tracts else 'block groups'}")
    return rows


def _write_csv(path, header, rows, tag, unit="block groups"):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    print(f"{tag}: wrote {len(rows)} {unit} to {path}")


def _drop_stale_csv(path, tag, what, required):
    """Delete a cached CSV that lacks any of the `required` columns so it is downloaded again."""
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            header = next(csv.reader(f), [])
        if not all(c in header for c in required):
            print(f"{tag}: {os.path.basename(path)} is missing {what}, re-downloading")
            os.remove(path)


def _read_counts(path, fields):
    """{field: {GEOID: non-negative int}} for the given CSV columns."""
    out = {field: {} for field in fields}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            for field in fields:
                out[field][row["GEOID"]] = max(int(float(row[field])), 0)
    return out


def _print_totals(tag, out, unit, first, strip="", skip=(), tail=""):
    print(f"{tag}: {len(out[first])} {unit}, " + ", ".join(
        f"{f.replace(strip, '')} {sum(v.values()):,}" for f, v in out.items() if f not in skip) + tail)


def overlay_areas(src_geoms, tgt_geoms, label):
    """Overlap area (equal-area CRS) between each source geometry and every target geometry it touches.

    Returns {"pid": source index, "tid": target index, "a": overlap area} as parallel arrays."""
    t0 = time.time()
    n = len(src_geoms)
    src = np.empty(n, dtype=object)
    src[:] = list(src_geoms)
    tgt = np.empty(len(tgt_geoms), dtype=object)
    tgt[:] = list(tgt_geoms)
    tree = STRtree(tgt)
    usable = np.flatnonzero(~(shapely.is_missing(src) | shapely.is_empty(src)))
    pi, tj = tree.query(src[usable], predicate="intersects")
    pi = usable[pi]
    order = np.lexsort((tj, pi))
    pi, tj = pi[order], tj[order]

    def one_pair(sgeom, tgeom):
        """The original pair-at-a-time path, with its fallbacks; (area, needed a retry), area None if unrecoverable."""
        try:
            return sgeom.intersection(tgeom).area, False
        except Exception:
            try:
                return sgeom.buffer(0).intersection(tgeom.buffer(0)).area, True
            except Exception:
                try:
                    return set_precision(sgeom, 0.01).intersection(set_precision(tgeom, 0.01)).area, True
                except Exception:
                    return None, True

    def overlap_chunk(lo):
        """Overlap areas of pairs lo..lo+CHUNK in one vectorized GEOS call (which releases the GIL, so chunks run
        on several threads); a chunk GEOS rejects is redone pair by pair. Returns (areas, retries, failures)."""
        sg, tg = src[pi[lo:lo + CHUNK]], tgt[tj[lo:lo + CHUNK]]
        try:
            return shapely.area(shapely.intersection(sg, tg)), 0, 0
        except shapely.errors.GEOSException:
            pass
        areas = np.zeros(len(sg))
        n_retry = n_fail = 0
        for k in range(len(sg)):
            area, retried = one_pair(sg[k], tg[k])
            n_retry += retried
            if area is None:
                n_fail += 1
            else:
                areas[k] = area
        return areas, n_retry, n_fail

    CHUNK = 4000
    starts = list(range(0, len(pi), CHUNK))
    areas = np.zeros(len(pi))
    n_retry = n_fail = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(os.cpu_count() or 1, 8))) as pool:
        for done, (lo, (a, r, f)) in enumerate(zip(starts, pool.map(overlap_chunk, starts)), 1):
            areas[lo:lo + len(a)] = a
            n_retry += r
            n_fail += f
            if done % 20 == 0:
                print(f"  overlaid {min(lo + CHUNK, len(pi)):,}/{len(pi):,} pairs ({label}, {time.time()-t0:.0f}s)")
    keep = areas > 0
    print(f"overlay[{label}]: {n_retry} pairs needed a retry, {n_fail} unrecoverable, {time.time()-t0:.1f}s")
    return {"pid": pi[keep].astype(int), "tid": tj[keep].astype(int), "a": areas[keep]}


def transfer_weights(idx, a, f, n):
    """Share of each unit (on the `idx` side of the overlay table) that goes to each row's other side.

    Uses `f`, the population living in the overlap (dasymetric), for every unit that has any; units with no
    located population (an empty precinct or one smaller than a census block) fall back to overlap area `a`.
    Sums to 1 per unit with any overlap."""
    sf = np.zeros(n)
    np.add.at(sf, idx, f)
    sa = np.zeros(n)
    np.add.at(sa, idx, a)
    use_f = sf[idx] > 0
    return np.where(use_f, f / np.where(use_f, sf[idx], 1.0), a / np.where(sa[idx] > 0, sa[idx], 1.0))


def locate_points(points, geoms):
    """Index of the geometry containing each point (-1 if none). A point on a boundary, or in a gap, goes to the
    nearest geometry within 2 km; the first match wins where geometries overlap."""
    tree = STRtree(geoms)
    pi, gi = tree.query(points, predicate="within")
    out = np.full(len(points), -1, dtype=int)
    out[pi[::-1]] = gi[::-1]
    miss = np.where(out < 0)[0]
    if len(miss):
        near = tree.query_nearest(points[miss], max_distance=2000.0, all_matches=False)
        out[miss[near[0]]] = near[1]
    return out


def _concat_cols(df, cols, as_str=False):
    s = df[cols[0]].astype(str) if as_str else df[cols[0]]
    for c in cols[1:]:
        s = s + (df[c].astype(str) if as_str else df[c])
    return s


def _hash_inputs(funcs, setting_keys, files):
    caller = sys._getframe(1).f_globals
    h = hashlib.sha256()
    for fn in funcs:
        h.update(inspect.getsource(fn).encode("utf-8"))
    settings = {k: caller[k] for k in setting_keys}
    try:
        dumped = json.dumps(settings, sort_keys=True, default=str)
    except TypeError:   # a setting is a dict with tuple keys (Oregon's 2022 aliases): json refuses those, so join them into text
        def _plain(v):
            if isinstance(v, dict):
                return {("|".join(map(str, k)) if isinstance(k, tuple) else k): _plain(x) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [_plain(x) for x in v]
            return v
        dumped = json.dumps(_plain(settings), sort_keys=True, default=str)
    h.update(dumped.encode("utf-8"))
    for f in files:
        st = os.stat(f) if os.path.exists(f) else None
        h.update(f"{f}|{st.st_size if st else None}|{st.st_mtime_ns if st else None}".encode("utf-8"))
    return h.hexdigest()


# ---- Which candidates a race's two sides (and its "other" column) show ---------------------------------------------------------
# One set of rules for every state. A race is drawn as a Democratic side, a Republican side and, only when it needs one, a third
# column. A candidate counts as a main third candidate when they got MAIN_THIRD_SHARE or more of the race's total vote (write-in
# lines never count). Then:
#   - Democrat vs. Republican: the two sides. Smaller candidates and write-ins are "Other" (a gray share, not a column).
#   - Democrat vs. Republican and at least one main third candidate: the same sides plus a third column, gray, holding every
#     other candidate (named after the candidate when there is one, "Others" when there are several).
#   - Two Democrats, or two Republicans, and nobody else (California's top two): the two candidates are the two sides.
#   - Only one of the two major parties ran: each main third candidate takes an empty side, biggest first, in gray (as if they
#     were the missing Democrat or Republican). A main third candidate who is left over after that (a Democrat with two main
#     third candidates) is the third column, as above.
#   - Only one major-party candidate and no main third candidate (an uncontested race): everyone else together, write-ins included,
#     is "Other", in gray, on the empty side, so the race is that candidate against "Other".
#   - No major-party candidate at all: the two candidates with the most votes are the two sides, in gray.
MAIN_THIRD_SHARE = 0.10


def arrange_slots(cands, party, votes, is_writein, threshold=None):
    """cands: the race's candidates (any objects). party(c) is "D", "R" or anything else; votes(c) their total votes;
    is_writein(c) is True for write-in lines. Returns a dict:
      "kind":   "two" (just the sides), "three" (the sides and a third column), "same" (two of one major party), "unopposed"
                (the one major-party candidate against "Other") or "none" (no candidates);
      "dem", "rep": the candidates on each side (lists; empty only when nobody can take the side);
      "swaps":  {"dem" or "rep": candidate} for a main third candidate placed on a side that has no major-party candidate;
      "third":  the candidates in the third column ("three" only; the column also gets every candidate in "others");
      "others": everyone not on a side (their votes are the "Other" share, or the third column's);
      "empty":  for "unopposed", the side that "Other" takes."""
    threshold = MAIN_THIRD_SHARE if threshold is None else threshold
    cands = list(cands)
    ds = [c for c in cands if party(c) == "D"]
    rs = [c for c in cands if party(c) == "R"]
    rest = [c for c in cands if party(c) not in ("D", "R")]
    out = {"kind": "none" if not cands else "two", "dem": ds, "rep": rs, "swaps": {}, "third": [], "others": rest, "empty": None}
    if not cands:
        return out
    total = sum(votes(c) for c in cands)
    main = sorted([c for c in rest if not is_writein(c) and total > 0 and votes(c) / total >= threshold], key=lambda c: -votes(c))
    if (len(ds) == 2 and not rs) or (len(rs) == 2 and not ds):
        if not rest or not main:
            out["kind"] = "same"
            out["dem"], out["rep"] = ([ds[0]], [ds[1]]) if ds else ([rs[0]], [rs[1]])
        return out
    if len(ds) > 1 or len(rs) > 1:
        return out   # several candidates of one party next to others: shown as they come, by party
    empty = [side for side, group in (("dem", ds), ("rep", rs)) if not group]
    if not empty:
        if main:
            out["kind"], out["third"] = "three", main
        return out
    if len(empty) == 2:   # no major-party candidate
        ranked = sorted([c for c in cands if not is_writein(c)], key=lambda c: -votes(c))[:2]
        for side, c in zip(empty, ranked):
            out["swaps"][side] = c
            out[side] = [c]
        out["others"] = [c for c in cands if c not in ranked]
        return out
    side = empty[0]
    if not main:
        out["kind"], out["empty"] = "unopposed", side
        return out
    taker, left = main[0], main[1:]
    out["swaps"][side] = taker
    out[side] = [taker]
    out["others"] = [c for c in rest if c is not taker]
    if left:
        out["kind"], out["third"] = "three", left
    return out


def add_house_third_columns(races, race_meta, gray="#696969"):
    """Give each year's combined U.S. House race (key "house-YYYY") a third column when an independent or third-party candidate is a
    main part of one of its districts: a main third candidate (the district race is a "threeWay" one) or one who takes the side of a
    major party that did not run (that district race's Democratic or Republican side is drawn in `gray`). Without it, such a
    candidate is only part of the gray "Other" share, and the two-color view cannot show a precinct that they win. The candidates are
    read from the district races ("house-YYYY-...") and must be among the combined race's "other" fields, so a state whose combined
    race is built another way is left as it is. The third column is always called "3rd/Other", since several candidates can qualify in different districts.
    Call it once, after the state module has defined every race."""
    import re
    for key, meta in list(race_meta.items()):
        m = re.fullmatch(r"house-(\d{4})", key)
        spec = races.get(key)
        if not m or spec is None or meta.get("threeWay"):
            continue
        inner = spec.get("swdb") or spec
        pool = list(inner.get("other") or ())
        if inner.get("third") or not pool:
            continue
        thirds, labels = [], []   # the fields (a candidate's votes) and the (name, short name) of each district's third candidate
        for dkey, dmeta in race_meta.items():
            if dkey == key or not dkey.startswith("house-%s-" % m.group(1)) or dkey not in races:
                continue
            dinner = races[dkey].get("swdb") or races[dkey]
            found = []
            if dmeta.get("threeWay"):
                found.append((dinner.get("third") or [], dmeta.get("otherName"), dmeta.get("otherShort")))
            for side in ("dem", "rep"):
                if dmeta.get(side + "Color") == gray:
                    found.append((dinner.get(side) or [], dmeta.get(side + "Name"), dmeta.get(side + "Short")))
            for fields, name, short in found:
                for f in fields:
                    if f in pool and f not in thirds:
                        thirds.append(f)
                        labels.append(((name or short) if (name or short) != "Others" else "Several third-party candidates", short or name))
        if not thirds:
            continue
        inner["third"] = [f for f in pool if f in thirds]
        meta.update({"threeWay": True, "otherName": "3rd/Other", "otherShort": "3rd/Other", "otherColor": gray, "hasOther": True})
        meta["blurb"] += " %s took a main place in a district race (10%% or more of the vote, or a major party's side), so the third color, “3rd/Other” in gray, shows them%s." % (
            ", ".join(l[0] for l in labels), " together" if len(labels) > 1 else "")


# ============================================================================
# City boundaries
# Reads a state's Census TIGER/Line places file and keeps only its incorporated cities and towns.
# ============================================================================
MIN_CITY_PIECE_M2 = 250_000   # separate pieces and holes smaller than this (about 0.25 km2) are dropped; a city always keeps its largest piece
_TIGER_CITIES = {}
class CdpName(str):
    """The name of a census-designated place that shares its name with a city or another place: build_all adds its county to it (Evans becomes Evans (Columbia County))."""


CDP_NAMES = set()   # the places load_tiger_city_shapes added that are census-designated places, not cities (the page can hide them)


def _polygons(g):
    if g.geom_type == "Polygon":
        return [g]
    return [p for part in getattr(g, "geoms", ()) for p in _polygons(part)]


def _tidy_city(geom):
    """The city without the tiny annexed parcels and tiny holes the places file records as separate pieces."""
    polys = [p for p in _polygons(geom) if not p.is_empty]
    if not polys:
        return geom
    kept = [p for p in polys if p.area >= MIN_CITY_PIECE_M2] or [max(polys, key=lambda p: p.area)]
    return unary_union([Polygon(p.exterior, [h for h in p.interiors if Polygon(h).area >= MIN_CITY_PIECE_M2]) for p in kept])


def _plain_city_name(name):
    """The city's everyday name: "Augusta-Richmond County consolidated government (balance)" and "Macon-Bibb County" are
    "Augusta" and "Macon", as the metro areas call them. Every other name is left as it is."""
    base = re.sub(r"\s+(consolidated|unified|metropolitan)\s+government\s+\(balance\)$", "", name)
    m = re.match(r"^([^-]+)-[^-]+ County$", base)
    return m.group(1) if m else base


def load_tiger_city_shapes(path, metric_crs):
    """The incorporated cities and towns (FUNCSTAT "A"), consolidated governments, and the unincorporated census-designated places
    (cut back so they never overlap a city) of a TIGER/Line places zip as [(name, shapely geometry in longitude/latitude)]. A place in several polygons is merged into one shape; pieces are
    measured in metric_crs. Read once per build; empty if the file is missing."""
    if path in _TIGER_CITIES:
        return _TIGER_CITIES[path]
    out = []
    if os.path.exists(path):
        gdf = gpd.read_file(path)
        # Consolidated city-county governments (Augusta-Richmond County, Athens-Clarke County) are "F" (functioning, but not a plain
        # incorporated place) with a "(balance)" suffix: the part that is not inside another city. They are cities for this purpose.
        is_city = (gdf["FUNCSTAT"] == "A") | ((gdf["FUNCSTAT"] == "F") & gdf["NAME"].str.contains(r"\(balance\)", regex=True))
        valid = gdf.geometry.notna() & ~gdf.geometry.is_empty
        cdps = gdf[(gdf["FUNCSTAT"] == "S") & valid].to_crs(metric_crs)
        gdf = gdf[is_city & valid].to_crs(metric_crs)
        parts = {}
        for name, geom in zip(gdf["NAME"], gdf.geometry.values):
            parts.setdefault(_plain_city_name(name), []).append(shapely.make_valid(geom))
        names = [name for name in parts if name]
        tidy = [_tidy_city(shapely.make_valid(unary_union(parts[name]))) for name in names]
        # Unincorporated census-designated places (FUNCSTAT "S") are listed too, cut back so they never overlap a city. One whose name
        # a city already has, or that two places share, comes as a CdpName and gets its county added to the name (build_all).
        if len(cdps):
            t0 = time.time()
            taken = set(names)
            counts = cdps["NAME"].value_counts()
            # Only the few cities that touch a place are cut out of it (one tree lookup each), never the union of every city:
            # in a big state that union has millions of vertices and cutting it out of a thousand places takes many minutes.
            city_tree = STRtree(np.array(tidy, dtype=object)) if tidy else None
            n_cities = len(tidy)
            for name, geom in zip(cdps["NAME"], cdps.geometry.values):
                if not name:
                    continue
                ambiguous = name in taken or counts[name] > 1
                geom = shapely.make_valid(geom)
                if city_tree is not None:
                    near = city_tree.query(geom, predicate="intersects")
                    if len(near):
                        geom = geom.difference(unary_union([tidy[i] for i in near]))
                if geom.is_empty or geom.area < MIN_CITY_PIECE_M2:
                    continue
                names.append(CdpName(name) if ambiguous else name)
                tidy.append(_tidy_city(geom))
                if not ambiguous:
                    CDP_NAMES.add(name)
            print("city layer: %d cities and %d unincorporated places in %.1fs" % (n_cities, len(tidy) - n_cities, time.time() - t0), flush=True)
        out = list(zip(names, gpd.GeoSeries(tidy, crs=metric_crs).to_crs("EPSG:4326").values))
    else:
        print("city boundaries not found (%s); no city borders in this build" % path)
    _TIGER_CITIES[path] = out
    return out


# ============================================================================
# Formatted election data (shared by the <State>Data.py scripts)
# Moving votes between maps, writing the standard county CSVs, and checking the totals against official ones.
# ============================================================================
def fd_say(msg):
    print(msg, flush=True)


def fd_dasymetric_points(block_zip, vap_csv, crs):
    """Where a state's adults live: 2020 census block points weighted by voting-age population, in the equal-area CRS `crs`.
    `vap_csv` is the GEOID,pop table of adults per 2020 block that the first build writes."""
    import pandas as pd
    import pyogrio

    attrs = pyogrio.read_dataframe("zip://" + block_zip, read_geometry=False)
    cols = {c.upper(): c for c in attrs.columns}
    col = lambda prefix: next(c for u, c in cols.items() if u.startswith(prefix))
    block_id = attrs[col("GEOID")].astype(str)
    pop = pd.read_csv(vap_csv, dtype={"GEOID": str}).set_index("GEOID")["pop"]
    w = block_id.map(pop).fillna(0).to_numpy(dtype=float)
    keep = w > 0
    lat = attrs[col("INTPTLAT")].astype(float).to_numpy()[keep]
    lon = attrs[col("INTPTLON")].astype(float).to_numpy()[keep]
    pts = gpd.GeoDataFrame(geometry=gpd.points_from_xy(lon, lat), crs="EPSG:4269").to_crs(crs)
    fd_say(f"population points: {int(keep.sum()):,} populated 2020 blocks, {w[keep].sum():,.0f} adults")
    return shapely.points(pts.geometry.x.to_numpy(), pts.geometry.y.to_numpy()), w[keep]


def fd_overlay_transfer(src_geoms, tgt_geoms, label, points):
    """{"pid", "tid", "a" (overlap area), "f" (adults living in the overlap)}; feed to transfer_weights."""
    import pandas as pd

    pts, pw = points
    inter = overlay_areas(src_geoms, tgt_geoms, label)
    s_idx = locate_points(pts, src_geoms)
    t_idx = locate_points(pts, tgt_geoms)
    ok = (s_idx >= 0) & (t_idx >= 0)
    flows = pd.DataFrame({"pid": s_idx[ok], "tid": t_idx[ok], "f": pw[ok]}).groupby(["pid", "tid"], as_index=False)["f"].sum()
    area = pd.DataFrame({"pid": inter["pid"], "tid": inter["tid"], "a": inter["a"]})
    m = area.merge(flows, on=["pid", "tid"], how="outer")
    m["a"] = m["a"].fillna(0.0)
    m["f"] = m["f"].fillna(0.0)
    has_pop = np.zeros(len(src_geoms), dtype=bool)
    has_pop[m["pid"].to_numpy(dtype=int)[m["f"].to_numpy() > 0]] = True
    fd_say(f"overlay[{label}]: {int(has_pop.sum())} of {len(src_geoms)} source units weighted by population, "
           f"{len(src_geoms) - int(has_pop.sum())} by area")
    return {"pid": m["pid"].to_numpy(dtype=int), "tid": m["tid"].to_numpy(dtype=int),
            "a": m["a"].to_numpy(dtype=float), "f": m["f"].to_numpy(dtype=float)}


def fd_allocate(votes, src_ids, ov, n_src):
    """Move `votes` (columns unit, contest, district, cid, votes; unit = a source id) onto the target units of the overlay `ov`;
    returns the same columns with `target` = the target row, rounded, zero rows dropped."""
    import pandas as pd

    w = transfer_weights(ov["pid"], ov["a"], ov["f"], n_src)
    table = pd.DataFrame({"row": ov["pid"], "target": ov["tid"], "w": w})
    v = votes.assign(row=votes["unit"].map(pd.Series(np.arange(len(src_ids)), index=src_ids))).dropna(subset=["row"])
    v["row"] = v["row"].astype(int)
    m = v.merge(table, on="row")
    m["votes"] = m["votes"] * m["w"]
    out = m.groupby(["target", "contest", "district", "cid"], as_index=False)["votes"].sum()
    out["votes"] = np.rint(out["votes"])
    return out[out["votes"] != 0]


def fd_write_merged(path, df, counties):
    """Write df as a CSV; when only some counties were rebuilt, keep the other counties' rows already in the file."""
    import pandas as pd

    if counties and os.path.exists(path):
        old = pd.read_csv(path, dtype=str, keep_default_na=False)
        if "County" in old.columns:
            df = pd.concat([old[~old["County"].isin(counties)], df.astype(str)], ignore_index=True)
    df.to_csv(path, index=False)


def fd_write_county_csvs(df, unit_col, county_of_unit, cands, folder, suffix, counties=None):
    """df: unit, contest, district, cid, votes -> one CSV per county named <County>_<suffix>.csv (only `counties` if given).
    Columns: <unit_col>, Contest, District, Candidate ID, Candidate, Party, Votes. Returns the merged frame."""
    df = df.merge(cands[["contest", "district", "cid", "candidate", "party"]], on=["contest", "district", "cid"], how="left")
    df["candidate"] = df["candidate"].fillna(df["cid"])
    df["county"] = df["unit"].map(county_of_unit)
    df = df.dropna(subset=["county"])
    if counties:
        df = df[df["county"].isin(counties)]
    df["votes"] = df["votes"].round().astype(int)
    out_cols = ["unit", "contest", "district", "cid", "candidate", "party", "votes"]
    header = [unit_col, "Contest", "District", "Candidate ID", "Candidate", "Party", "Votes"]
    n = 0
    for county, grp in df.groupby("county"):
        grp = grp.sort_values(["unit", "contest", "district", "cid"])
        grp[out_cols].to_csv(os.path.join(folder, f"{county}_{suffix}.csv"), index=False, header=header)
        n += 1
    fd_say(f"  wrote {n} county files *_{suffix}.csv ({len(df):,} rows)")
    return df


def fd_clear_old_files(folder, suffixes, counties=None):
    import glob

    for suffix in suffixes:
        for path in glob.glob(os.path.join(folder, f"*_{suffix}.csv")):
            if not counties or os.path.basename(path)[:-len(f"_{suffix}.csv")] in counties:
                os.remove(path)


def fd_contest_totals(votes, label, contests=("PRS", "GOV", "USS")):
    parts = []
    for contest in contests:
        t = votes[votes["contest"] == contest]["votes"].sum()
        if t:
            parts.append(f"{contest} {t:,.0f}")
    fd_say(f"    {label}: " + ", ".join(parts))


FD_CHECK_PCT, FD_CHECK_MIN = 0.5, 50   # a county/contest is reported when a layer is off by more than 0.5% AND at least 50 votes
FD_LAYER_NAMES = {"official": "Official", "precincts": "Precincts", "map2024": "2024 Map", "blockgroups": "Block Groups"}


def fd_reference_from_csv(path):
    """Official county totals from a county_totals_<year>.csv (columns County, Candidate ID, Votes; ids as in this program's output):
    a frame of county, contest, cid, votes, or None if there is no file."""
    import pandas as pd

    if not os.path.exists(path):
        return None
    extra = pd.read_csv(path, dtype=str)
    extra.columns = [c.strip().lower().replace(" ", "_") for c in extra.columns]
    rows = [(r.county, r.candidate_id[:-5], r.candidate_id, float(r.votes)) for r in extra.itertuples()]
    return pd.DataFrame(rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()


def fd_validate(year, folder, layers, counties, ref, check_contests):
    """Compare each layer's county totals (the statewide contests) with the official ones (`ref`, a frame of county, contest, cid,
    votes, or None to compare with the precinct file), print where votes went missing or were counted twice, and write validation.csv and
    disparities.csv (by county) to the year's folder."""
    import pandas as pd

    tbl = None
    sources = {}
    if ref is not None:
        sources["official"] = ref[ref["contest"].isin(check_contests)].set_index(["county", "contest", "cid"])["votes"]
    for name, df in layers.items():
        sub = df[df["contest"].isin(check_contests)]
        sources[name] = sub.groupby(["county", "contest", "cid"])["votes"].sum()
    for name, ser in sources.items():
        ser = ser.rename(name)
        tbl = ser.to_frame() if tbl is None else tbl.join(ser, how="outer")
    tbl = tbl.fillna(0.0).reset_index()
    if counties:
        tbl = tbl[tbl["county"].isin(counties)]
    nice = tbl.rename(columns={"county": "County", "contest": "Contest", "cid": "Candidate ID", **FD_LAYER_NAMES})
    for c in nice.columns[3:]:
        nice[c] = nice[c].round().astype(int)
    fd_write_merged(os.path.join(folder, "validation.csv"), nice, counties)
    base = "official" if "official" in tbl.columns else "precincts"
    fd_say(f"  CHECK {year}: votes in each layer against {'the official county totals' if base == 'official' else 'the precinct file (no official totals for this year)'}")
    by = tbl.groupby(["county", "contest"], as_index=False).sum(numeric_only=True)
    layer_cols = [c for c in tbl.columns if c in FD_LAYER_NAMES and c != base]
    bad, disparities = [], []
    for r in by.itertuples(index=False):
        row = r._asdict()
        if row[base] <= 0 and not any(row[c] for c in layer_cols):
            continue
        for c in layer_cols:
            diff = row[c] - row[base]
            past = abs(diff) >= FD_CHECK_MIN and abs(diff) > row[base] * FD_CHECK_PCT / 100
            if past:
                bad.append((abs(diff), row["county"], row["contest"], c, row[base], row[c]))
            if past or (c == "precincts" and round(diff) != 0):
                disparities.append({"Year": year, "County": row["county"], "Contest": row["contest"], "Layer": FD_LAYER_NAMES[c],
                                    "Compared With": FD_LAYER_NAMES[base], "Reference Votes": int(round(row[base])),
                                    "Layer Votes": int(round(row[c])), "Difference": int(round(diff)),
                                    "Percent Difference": "%.2f" % (diff / row[base] * 100) if row[base] else ""})
    for contest, row in by.groupby("contest").sum(numeric_only=True).iterrows():
        cells = "  ".join(f"{c} {row[c]:,.0f}" + ("" if c == base else f" ({(row[c] - row[base]) / row[base] * 100:+.2f}%)" if row[base] else "")
                          for c in [base] + layer_cols)
        fd_say(f"    {contest:5s} {cells}")
    if not bad:
        fd_say(f"    every county and contest is within {FD_CHECK_PCT}% (or {FD_CHECK_MIN} votes) of {base}")
    else:
        bad.sort(reverse=True)
        fd_say(f"    {len(bad)} county/contest/layer combinations are off by more than {FD_CHECK_PCT}% and {FD_CHECK_MIN} votes ('{base}' is the reference):")
        for diff, county, contest, layer, b, v in bad[:30]:
            fd_say(f"      {county:16s} {contest:5s} {layer:11s} {base} {b:>10,.0f}  {layer} {v:>10,.0f}  ({v - b:+,.0f}, {(v - b) / b * 100 if b else 0:+.1f}%)")
        if len(bad) > 30:
            fd_say(f"      ... and {len(bad) - 30} more; see validation.csv")
    dcols = ["Year", "County", "Contest", "Layer", "Compared With", "Reference Votes", "Layer Votes", "Difference", "Percent Difference"]
    fd_write_merged(os.path.join(folder, "disparities.csv"), pd.DataFrame(disparities, columns=dcols), counties)


def fd_write_report(out_dir, years, state_name):
    """One report for every year already checked, in the formatted folder: Validation Report.csv and Validation Report.txt."""
    import pandas as pd

    frames, lines = [], [f"{state_name}: formatted votes compared with the official county totals (statewide contests)", ""]
    for year in years:
        folder = os.path.join(out_dir, year)
        dpath, vpath = os.path.join(folder, "disparities.csv"), os.path.join(folder, "validation.csv")
        if not os.path.exists(vpath):
            continue
        val = pd.read_csv(vpath)
        cols = [c for c in ("Official", "Precincts", "2024 Map", "2026 Map", "Block Groups") if c in val.columns]
        base = cols[0]
        lines.append(f"{year} (compared with {'the official county totals' if base == 'Official' else 'the precinct file: no official totals for this year'})")
        for contest, row in val.groupby("Contest")[cols].sum().iterrows():
            lines.append(f"  {contest:5s} " + "  ".join(f"{c} {int(row[c]):,}" + ("" if c == base or not row[base] else f" ({(row[c] - row[base]) / row[base] * 100:+.2f}%)") for c in cols))
        d = pd.read_csv(dpath) if os.path.exists(dpath) else pd.DataFrame()
        if len(d):
            frames.append(d)
            d = d.assign(_abs=d["Difference"].abs()).sort_values("_abs", ascending=False)
            lines.append(f"  {len(d)} disparities (largest first):")
            for r in d.head(15).itertuples(index=False):
                lines.append(f"    {r.County:16s} {r.Contest:5s} {r.Layer:12s} reference {r[5]:>10,}  layer {r[6]:>10,}  ({r.Difference:+,})")
            if len(d) > 15:
                lines.append(f"    ... {len(d) - 15} more in Validation Report.csv")
        else:
            lines.append("  no disparities")
        lines.append("")
    if frames:
        report = pd.concat(frames, ignore_index=True)
        report = report.assign(_abs=report["Difference"].abs()).sort_values(["Year", "_abs"], ascending=[False, False]).drop(columns="_abs")
    else:
        report = pd.DataFrame(columns=["Year", "County", "Contest", "Layer", "Compared With", "Reference Votes", "Layer Votes", "Difference", "Percent Difference"])
    report.to_csv(os.path.join(out_dir, "Validation Report.csv"), index=False)
    with open(os.path.join(out_dir, "Validation Report.txt"), "w", encoding="utf-8") as f:
        f.write(chr(10).join(lines))
    fd_say(f"report: {len(report)} disparities -> {os.path.join(out_dir, 'Validation Report.csv')} (and .txt)")


# ============================================================================
# First-time Census downloads for a state (called by every <State>Data.py; a state whose files are already there does nothing).
# ============================================================================
def fd_download(url, path):
    """Download one file to `path` (through a .part file, so an interrupted download is never mistaken for a finished one)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd_say(f"downloading {url} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "civitas-build/1.0"})
    tmp = path + ".part"
    with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as out:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
    os.replace(tmp, path)


def fd_ensure_blocks(state_fips, bg_zip, block_zip, vap_csv):
    """The three Census files the vote moving needs: the 2025 block groups, the 2020 blocks and the adults of each 2020 block
    (GEOID,pop, from the Census API, which needs your CENSUS_API_KEY). Downloaded only when they are missing."""
    for path, url in ((bg_zip, f"https://www2.census.gov/geo/tiger/TIGER2025/BG/{os.path.basename(bg_zip)}"),
                      (block_zip, f"https://www2.census.gov/geo/tiger/TIGER2020/TABBLOCK20/{os.path.basename(block_zip)}")):
        if not os.path.exists(path):
            fd_download(url, path)
    if os.path.exists(vap_csv):
        return
    rows = []
    for cfp in _state_counties(state_fips):
        base = f"{_CENSUS_DEC_URL}?get=P3_001N&for=block:*&in=state:{state_fips}%20county:{cfp}"

        def rows_from(data):
            hdr = data[0]
            return [(d["state"] + d["county"] + d["tract"].ljust(6, "0") + d["block"], _num(d, "P3_001N"))
                    for d in (dict(zip(hdr, row)) for row in data[1:])]

        data = _census_get(base + "%20tract:*", required=False)
        if data is None:   # a big county can time out: ask tract by tract
            tracts = [t[-1] for t in _census_get(f"{_CENSUS_DEC_URL}?get=NAME&for=tract:*&in=state:{state_fips}%20county:{cfp}")[1:]]
            got = [r for t in tracts for r in rows_from(_census_get(base + f"%20tract:{t}"))]
        else:
            got = rows_from(data)
        fd_say(f"block adults: county {cfp} -> {len(got)} blocks")
        rows.extend(got)
    _write_csv(vap_csv, ["GEOID", "pop"], rows, "block adults", "blocks")


def fd_ensure_demographics(main_name, vap_csv):
    """Generate every demographic file the build reads (population of each census, voting-age and citizen voting-age population,
    ethnicity, education, age, origin, language, income, housing, and the old and new TIGER shapes) by running the state's own
    loaders from its Main module, which download and cache what is missing. Does nothing when the state's files are already there
    (it looks for three of the last ones the loaders write), so only a state set up for the first time downloads anything.
    Run it after the election files are written: the Main module reads them when it is imported."""
    import importlib

    demo_dir, prefix = os.path.dirname(vap_csv), os.path.basename(vap_csv).split("_")[0]
    if all(os.path.exists(os.path.join(demo_dir, f"{prefix}_{n}")) for n in
           ("bg_inc_acs2024.csv", "bg_housing_acs2021.csv", "tract_origin_acs2024.csv")):
        return
    fd_say("demographic files: some are missing, generating them from the Census Bureau ...")
    try:
        m = importlib.import_module(main_name)
    except SystemExit as e:
        fd_say(f"demographic files not generated yet ({e}); re-run the Data file for every year to finish them")
        return
    g = lambda name, default=None: getattr(m, name, default)
    shapes = [(g("BG_ZIP_PATH"), g("BG_URL")), (g("BG10_PATH"), g("BG10_URL"))]
    shapes += list((g("OLD_BLOCK_SHAPES") or {}).values())   # (file name, url) of the 2020, 2010 and 2000 blocks
    if g("CITIES_PATH"):
        shapes.append((g("CITIES_PATH"), "https://www2.census.gov/geo/tiger/TIGER2020/PLACE/" + os.path.basename(g("CITIES_PATH"))))
    for path, url in shapes:
        if path and url:
            path = path if os.path.isabs(path) else os.path.join(demo_dir, path)
            if not os.path.exists(path):
                fd_download(url, path)
    for src, cfg in (g("POP_SOURCES") or {}).items():
        m.load_bg_population(src, "block group")
        if "block_csv" in cfg:
            m.load_bg_population(src, "block")
    m.load_bg_vap_2020()
    m.load_bg_vap_acs()
    for tag in ("22", "18", "16"):
        if g(f"VAP{tag}_CSV"):
            m.load_bg_vap_acs(g(f"VAP{tag}_CSV"), g(f"VAP{tag}_URL"), f"vap_acs{tag}")
    for vintage in (g("CVAP_SOURCES") or {}):
        m.load_bg_cvap(vintage)
    m.load_bg_ethnicity(); m.load_bg_education(); m.load_bg_age(); m.load_tract_origin()
    m.load_bg_language(); m.load_bg_income(); m.load_bg_housing()
    if g("ETH20_CSV"):
        m.load_bg_ethnicity(g("ETH20_CSV"), g("ETH20_URL"), g("ETH20_VARS"))
        m.load_bg_education(g("EDU20_CSV"), g("EDU20_URL"))
        m.load_bg_age(g("AGE20_CSV"), g("AGE20_URL"), g("AGE20_TOTAL_VAR"), g("AGE20_VAR_FMT"))
        m.load_tract_origin(g("ORIGIN20_CSV"), g("ORIGIN20_URL"))
        m.load_bg_language(g("LANG20_CSV"), g("LANG20_URL"))
        m.load_bg_income(g("INC20_CSV"), g("INC20_URL"))
        m.load_bg_housing(g("HOUSING20_CSV"), g("HOUSING20_URL"), g("YB_MIDS20"))
    fd_say("demographic files: done")


# ============================================================================
# On-disk memo of the slow overlay steps
# overlay_areas (every precinct x block-group intersection) and locate_points (which unit each census-block point is in) are the
# hours-long part of a full build and of the <State>Data.py scripts, and they depend on nothing but the shapes they are given. So each
# call's answer is kept in data/.cache/overlay_memo, named by a hash of the exact shapes (and of the function's own code), and reused
# whenever the same shapes come round again: a forced full rebuild, a rebuild after a change to something unrelated (the map snapping,
# a demographic table, a results file) or a <State>Data.py re-run all skip it. Change a precinct shape and only the overlays that
# involve that shape set are redone. functools.wraps keeps inspect.getsource (and so the build fingerprint) looking at the original
# functions, so adding this memo did not make any state's data stale. Set CIVITAS_NO_OVERLAY_MEMO=1 to bypass it, CIVITAS_REFRESH_OVERLAY_MEMO=1 to recompute and overwrite it, or delete the folder.
# ============================================================================
import functools

OVERLAY_MEMO_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", ".cache", "overlay_memo")
OVERLAY_MEMO_KEEP = 300   # newest files kept; each is small (the overlap table of one pair of shape sets)


def _memo_geoms(h, geoms):
    arr = np.empty(len(geoms), dtype=object)
    arr[:] = list(geoms)
    h.update(str(len(arr)).encode("utf-8"))
    for lo in range(0, len(arr), 20000):
        for wkb in shapely.to_wkb(arr[lo:lo + 20000]):
            h.update(b"-" if wkb is None else wkb)
            h.update(b"|")


def _memo_load(key):
    try:
        with np.load(os.path.join(OVERLAY_MEMO_DIR, key + ".npz"), allow_pickle=False) as z:
            return {k: z[k] for k in z.files}
    except (OSError, ValueError, KeyError):
        return None


def _memo_save(key, arrays):
    try:
        os.makedirs(OVERLAY_MEMO_DIR, exist_ok=True)
        tmp = os.path.join(OVERLAY_MEMO_DIR, f"{key}.{os.getpid()}.tmp.npz")
        np.savez_compressed(tmp, **arrays)
        os.replace(tmp, os.path.join(OVERLAY_MEMO_DIR, key + ".npz"))
        files = sorted((os.path.join(OVERLAY_MEMO_DIR, n) for n in os.listdir(OVERLAY_MEMO_DIR) if n.endswith(".npz") and ".tmp." not in n),
                       key=os.path.getmtime)
        for old in files[:-OVERLAY_MEMO_KEEP]:
            os.remove(old)
    except OSError as err:
        print(f"  (could not save the overlay memo: {err!r}; it will be recomputed next time)")


def _memoize_overlay(raw, kind, hash_args, pack, unpack):
    @functools.wraps(raw)
    def wrapper(*args, **kwargs):
        if os.environ.get("CIVITAS_NO_OVERLAY_MEMO"):
            return raw(*args, **kwargs)
        t0 = time.time()
        h = hashlib.sha256()
        h.update(f"{kind}|v1|".encode("utf-8"))
        h.update(inspect.getsource(raw).encode("utf-8"))
        hash_args(h, *args)
        key = h.hexdigest()[:40]
        hit = None if os.environ.get("CIVITAS_REFRESH_OVERLAY_MEMO") else _memo_load(key)   # refresh: recompute and overwrite
        if hit is not None:
            label = args[2] if len(args) > 2 else ""
            print(f"  {kind}[{label}]: reused the saved result ({time.time() - t0:.1f}s to check the shapes are unchanged)")
            return unpack(hit)
        out = raw(*args, **kwargs)
        _memo_save(key, pack(out))
        return out
    return wrapper


def _hash_overlay_args(h, src_geoms, tgt_geoms, label=None):
    _memo_geoms(h, src_geoms)
    h.update(b"##")
    _memo_geoms(h, tgt_geoms)


def _hash_locate_args(h, points, geoms):
    pts = np.empty(len(points), dtype=object)
    pts[:] = list(points)
    h.update(np.ascontiguousarray(shapely.get_coordinates(pts)).tobytes())
    h.update(b"##")
    _memo_geoms(h, geoms)


overlay_areas = _memoize_overlay(overlay_areas, "overlay_areas", _hash_overlay_args,
                                 lambda o: {"pid": o["pid"], "tid": o["tid"], "a": o["a"]},
                                 lambda z: {"pid": z["pid"], "tid": z["tid"], "a": z["a"]})
locate_points = _memoize_overlay(locate_points, "locate_points", _hash_locate_args,
                                 lambda o: {"idx": o}, lambda z: z["idx"])
