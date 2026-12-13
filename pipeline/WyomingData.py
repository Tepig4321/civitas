"""WyomingData: turns Wyoming's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python WyomingData.py                    every year
    python WyomingData.py 2026 2024          only those years
    python WyomingData.py --county=Teton --county="Hot Springs"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Wyoming/...   the Secretary of State's precinct-by-precinct workbooks of each year (<year>_Wyoming_General_
                                             Results.zip), the Redistricting Data Hub's 2026 precinct shapes (wy_2026_gen_prec.zip: the app's
                                             map) and 2024 shapes (wy_2024_gen_prec.zip), VEST's
                                             2016/2018/2020 shapes (wy_<year>.zip) and Park County's own 2022 precinct map
                                             (fw2022precinctmaps.zip)
Writes  Election Info/Formatted Data/Wyoming/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (0: the maps have no registration)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2026map.csv           the same votes moved onto the 2026 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, CNG (the one at-large U.S. House seat; no district), GOV, SOS, AUD, TRS (treasurer), SPI, SEN (State Senate), HSE
(State House); district is two digits. Candidate ID = contest + party code + number (CNGREP01); only unique together with contest and
district.

Where the votes come from (the same sources the old wyoming.py used):
  2026        the Secretary of State's workbooks, matched to the 2026 precinct shapes (the RDH map: the 2024 map with new boundaries in
              Johnson and Laramie counties) by county and precinct number (no allocation).
  2024, 2022  the same, matched to the 2024 precinct shapes and then moved onto the 2026 precincts (a precinct with the same shape is copied,
              the rest are allocated). In 2022, Park County had 29 precincts and 22 on the 2024 map, so its votes are placed on the county's
              own 2022 map and allocated. Laramie 06-02 (annexed by Cheyenne) is shared between 02-01 and 02-02.
  2016-2020   the workbooks matched to that year's VEST precinct map (by the precinct number at the end of the name) and allocated.
Votes are moved between maps the way the app always did: in proportion to the voting-age population living in each overlap.
The check compares the layers with the whole of each year's workbooks (votes of precincts with no shape included)."""
import csv
import datetime
import io
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Wyoming")
ELECTION_DIR = RAW_DIR   # (the pasted-in code below calls it that)
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Wyoming")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Wyoming")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_56_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_56_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "wy_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()
ZIP_PATH = os.path.join(RAW_DIR, "wy_2024_gen_prec.zip")   # the RDH 2024 precinct shapes
BASE_ZIP = os.path.join(RAW_DIR, "wy_2026_gen_prec.zip")   # the RDH 2026 precinct shapes: the app's precinct map
BASE_FOLDER = "wy_2026_gen_all_prec"
common.FD_LAYER_NAMES["map2026"] = "2026 Map"
BASE_YEAR = "2026"   # the year whose precinct map is the app's map; every other election is carried onto it
EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2026 precinct by at least this share of their union is the same precinct
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]


def say(msg):
    print(msg, flush=True)


# ---- code carried over from the old wyoming.py: workbook readers, matching rules ----
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _clean(s):
    return " ".join(str(s).split())


def _column(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n


def _sheets(z):
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(_NS + "si"):
            shared.append("".join(t.text or "" for t in si.iter(_NS + "t")))
    rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    for sh in ET.fromstring(z.read("xl/workbook.xml")).find(_NS + "sheets"):
        target = rels[sh.get(_REL)].lstrip("/")
        yield sh.get("name"), shared, target if target.startswith("xl/") else "xl/" + target


def _rows(z, shared, part):
    """{row number: {column number: text}} of one sheet."""
    out = {}
    for r in ET.fromstring(z.read(part)).iter(_NS + "row"):
        row = {}
        for c in r.findall(_NS + "c"):
            v = c.find(_NS + "v")
            if v is not None:
                row[_column(c.get("r"))] = shared[int(v.text)] if c.get("t") == "s" else v.text
            else:
                t = c.find(_NS + "is")
                if t is not None:
                    row[_column(c.get("r"))] = "".join(x.text or "" for x in t.iter(_NS + "t"))
        out[int(r.get("r"))] = row
    return out


def _precinct_id(text):
    """A precinct number such as 01-02 that Excel turned into a date (Jan 2, 2022 is 44563) is given back its text."""
    text = _clean(text)
    if re.fullmatch(r"\d{5}(\.0+)?", text):
        d = datetime.date(1899, 12, 30) + datetime.timedelta(days=int(float(text)))
        return "%02d-%02d" % (d.month, d.day)
    return text


def _votes(text):
    try:
        return float(str(text).replace(",", ""))
    except ValueError:
        return 0.0


_OFFICE_TITLES = (("united states president", "PRE"), ("united states senator", "USS"), ("united states representative", "HAL"),
                  ("governor", "GOV"), ("secretary of state", "SOS"), ("state auditor", "AUD"), ("state treasurer", "TRE"),
                  ("superintendent of public instruction", "SPI"))
_PARTY_LETTER = {"R": "REP", "D": "DEM", "L": "LBT", "C": "CON", "CONST": "CON", "CONST.": "CON", "I": "IND"}


def _office(title):
    """(office code, district) of a contest title ("Governor", "House District 13"), or None for judges, amendments and the rest."""
    t = _clean(title).lower()
    for text, code in _OFFICE_TITLES:
        if t.startswith(text):
            return code, ""
    m = re.fullmatch(r"(senate|house) district (\d+)", t)
    if m:
        return ("SEN" if m.group(1) == "senate" else "HSE"), str(int(m.group(2)))
    return None


def _candidate(head, office):
    """(name, party word) of a candidate column heading such as `Liz Cheney (R)`, or None for over- and undervotes."""
    h = _clean(head)
    if re.fullmatch(r"(?i)(over|under)\s*votes?", h):
        return None
    if re.fullmatch(r"(?i)write-?\s*ins?", h):
        return "Write-ins", "OTHER"
    m = re.search(r"\(([^)]*)\)$", h)
    party = _PARTY_LETTER.get(m.group(1).strip().upper(), "OTHER") if m else "OTHER"
    name = _clean(re.sub(r"\s*\([^)]*\)$", "", h))
    if office == "PRE":
        name = name.split(" and ")[0]
    return name, party


def _county_sheets(zip_path):
    """[(county, workbook zip, shared strings, sheet part)] of a year's precinct-by-precinct results: one workbook with a sheet per
    county (2022 on), or one workbook per county (2016-2020, named like 2018_Hot_Springs_County_General_PbP.xlsx)."""
    out = []
    zf = zipfile.ZipFile(zip_path)
    for member in zf.namelist():
        base = member.split("/")[-1]
        if not base.lower().endswith(".xlsx") or "pbp" not in base.lower() or "tbc" in base.lower():
            continue
        m = re.match(r"^\d{4}_(.+)_County_General_PbP\.xlsx$", base)
        wb = zipfile.ZipFile(zf.open(member))
        for name, shared, part in _sheets(wb):
            out.append((m.group(1).replace("_", " ") if m else name, wb, shared, part))
    return out


def read_sos_zip(zip_path):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) for every candidate of the president,
    U.S. Senate, U.S. House, governor, Secretary of State, Auditor, Treasurer, Superintendent, State Senate and State House
    contests of one election's Secretary of State precinct-by-precinct results. A field is `office|district|name`. Contests are
    found by their titles and candidates by their headings, so any year's layout works."""
    precincts, cands = {}, {}
    for county, wb, shared, part in _county_sheets(zip_path):
        rows = _rows(wb, shared, part)
        head_row = next((rn for rn in sorted(rows) if any(re.fullmatch(r"(?i)write-?\s*ins?", _clean(v)) for v in rows[rn].values())), None)
        if head_row is None:
            continue
        titles = sorted((c, t) for c, t in rows.get(head_row - 1, {}).items() if t and _clean(t))
        heads = rows[head_row]
        fields = {}
        for k, (start, title) in enumerate(titles):
            office = _office(title)
            if office is None:
                continue
            end = titles[k + 1][0] if k + 1 < len(titles) else max(heads, default=start) + 1
            for col in range(start, end):
                cand = _candidate(heads[col], office[0]) if col in heads else None
                if cand:
                    fld = "%s|%s|%s" % (office[0], office[1], cand[0])
                    fields[col] = fld
                    lst = cands.setdefault(office, [])
                    if fld not in [c[0] for c in lst]:
                        lst.append((fld, cand[0], cand[1]))
        for rn in sorted(rows):
            if rn <= head_row:
                continue
            first = rows[rn].get(1)
            if not first or _clean(first).lower().startswith(("precinct", "total", "county")):
                continue
            votes = precincts.setdefault((county, _precinct_id(first)), {})
            for col, f in fields.items():
                votes[f] = votes.get(f, 0.0) + _votes(rows[rn].get(col, ""))
    return precincts, cands


SOS_ZIPS = {   # year -> zip in Election Info/Wyoming holding the Secretary of State's workbooks
    "2026": "2026_Wyoming_General_Results.zip",
    "2024": "2024_Wyoming_General_Results.zip",
    "2022": "2022_Wyoming_General_Results.zip",
    "2020": "2020_Wyoming_General_Results.zip",
    "2018": "2018_Wyoming_General_Results.zip",
    "2016": "2016_Wyoming_General_Election_Results.zip",
}
PRECINCT_MERGES = {}   # {year: {(county, old precinct): (county, precinct that now covers it)}}; none are needed now
OVERLAY_2022 = {"county": "Park", "zip": os.path.join(ELECTION_DIR, "fw2022precinctmaps.zip"), "shp": "ParkCounty_precincts2022.shp"}
# Laramie 06-02 (79 votes in 2022) was annexed by Cheyenne and its voters reassigned for 2024. Its 2022 district (Senate 4, House 7) holds
# only 02-01 and 02-02 on the 2024 map, so its votes are shared between them by 2020 population (3,329 and 5,604 people).
PRECINCT_SPREADS = {"2022": {("Laramie", "06-02"): [(("Laramie", "02-01"), 0.373), (("Laramie", "02-02"), 0.627)]}}
ALL_FOLDER = "wy_2024_gen_all_prec"   # the 2024 shapes inside the RDH zip
SHAPE_YEARS = {y: {"zip": os.path.join(ELECTION_DIR, "wy_%s.zip" % y), "shp": "wy_%s.shp" % y, "set": "wy" + y}
               for y in ("2020", "2018", "2016")}
COUNTY_BY_FIPS = {"001": "Albany", "003": "Big Horn", "005": "Campbell", "007": "Carbon", "009": "Converse", "011": "Crook",
                  "013": "Fremont", "015": "Goshen", "017": "Hot Springs", "019": "Johnson", "021": "Laramie", "023": "Lincoln",
                  "025": "Natrona", "027": "Niobrara", "029": "Park", "031": "Platte", "033": "Sheridan", "035": "Sublette",
                  "037": "Sweetwater", "039": "Teton", "041": "Uinta", "043": "Washakie", "045": "Weston"}
# The workbooks spell a few candidates two ways: the votes of both spellings are added up under the first one.
NAME_FIXES = {"2016": {"HSE|27|Robert D. McDonough,Jr.": "Robert D. McDonough, Jr.", "HSE|28|Howard Samuelson": "Howard Samelson"},
              "2026": {"HSE|22|Andrew P Byron": "Andrew Byron"}}
_SOS = {}


def _year_data(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}, {field: votes in the whole state}) of one
    election from the Secretary of State's workbooks, read once, with NAME_FIXES applied."""
    if year in _SOS:
        return _SOS[year]
    precincts, cands = read_sos_zip(os.path.join(ELECTION_DIR, SOS_ZIPS[year]))
    merges = PRECINCT_MERGES.get(year, {})
    for old, new in merges.items():
        votes = precincts.pop(old, None)
        if votes:
            into = precincts.setdefault(new, {})
            for fld, v in votes.items():
                into[fld] = into.get(fld, 0.0) + v
    for old, parts in PRECINCT_SPREADS.get(year, {}).items():
        votes = precincts.pop(old, None)
        if votes:
            for new, share in parts:
                into = precincts.setdefault(new, {})
                for fld, v in votes.items():
                    into[fld] = into.get(fld, 0.0) + v * share
    fixes = {old: old.rsplit("|", 1)[0] + "|" + name for old, name in NAME_FIXES.get(year, {}).items()}
    if fixes:
        for votes in precincts.values():
            for old, new in fixes.items():
                if old in votes:
                    votes[new] = votes.get(new, 0.0) + votes.pop(old)
    for key, lst in cands.items():
        merged = []
        for fld, name, party in lst:
            fld = fixes.get(fld, fld)
            if fld in [c[0] for c in merged]:
                continue
            merged.append((fld, fld.split("|", 2)[2], party))
        cands[key] = merged
    totals = {}
    for votes in precincts.values():
        for fld, v in votes.items():
            totals[fld] = totals.get(fld, 0.0) + v
    _SOS[year] = (precincts, cands, totals)
    return _SOS[year]


def _map_key(precinct):
    """The precinct number (first, second) at the start of a 2022 precinct ("02-02", "24-2" and a shape's "10-1-2" are (2, 2),
    (24, 2) and (10, 1)), or None."""
    m = re.match(r"^\s*(\d+)\s*-\s*(\d+)", str(precinct))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _vtd_key(vtd):
    """The precinct number (first, second) in a VEST file's VTDST20 ("000101" and "0005-1" are 1-1 and 5-1), or None for its
    "Voting Districts Not Defined" placeholder."""
    if "-" in vtd:
        a, b = vtd.split("-", 1)
    elif re.fullmatch(r"\d{6}", vtd):
        a, b = vtd[:4], vtd[4:]
    else:
        return None
    return int(a), int(b)


def _sos_key(precinct):
    """The precinct number at the end of a 2016-2020 precinct name ("Newcastle - State Forestry Building 1-2" is 1-2), or None."""
    m = re.search(r"(\d+)\s*-\s*(\d+)\s*$", precinct)
    return (int(m.group(1)), int(m.group(2))) if m else None



# ============================================================================
# The standard-format pieces
# ============================================================================
CHECK_CONTESTS = ("PRS", "USS", "CNG", "GOV", "SOS", "AUD", "TRS", "SPI", "SEN", "HSE")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "HAL": "CNG", "GOV": "GOV", "SOS": "SOS", "AUD": "AUD", "TRE": "TRS", "SPI": "SPI",
                  "SEN": "SEN", "HSE": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "CON": "Constitution", "LBT": "Libertarian", "IND": "Independent", "OTH": "Other"}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTY_BY_FIPS.values()}
FIPS_OF = {v: k for k, v in COUNTY_BY_FIPS.items()}


def party3(p):
    return "OTH" if p == "OTHER" or p not in PARTY_FULL else p


def _canon_county(name):
    c = _clean(name)
    return _COUNTY_BY_LOWER.get(c.lower(), c)


class Registry:
    """Hands out the candidate ids (CNGREP01) and keeps the candidate table."""

    def __init__(self):
        self.ids, self.count, self.rows = {}, {}, []

    def cid(self, contest, district, name, party):
        if name.strip().lower().startswith("write"):
            name, party = "Write-ins", "OTHER"
        key = (contest, district, name)
        if key not in self.ids:
            p3 = party3(party)
            n = self.count.get((contest, district, p3), 0) + 1
            self.count[(contest, district, p3)] = n
            self.ids[key] = "%s%s%02d" % (contest, p3, n)
            self.rows.append((contest, district, self.ids[key], name, PARTY_FULL.get(p3, "Other"), 0))
        return self.ids[key]

    def frame(self):
        return pd.DataFrame(self.rows, columns=["contest", "district", "cid", "candidate", "party", "incumbent"])


def _unique(ids):
    ids = pd.Series(list(ids), dtype=str).reset_index(drop=True)
    n = ids.groupby(ids).cumcount()
    return ids.where(n == 0, ids + "#" + n.astype(str)).to_numpy()


def _only_polygons(geom):
    """make_valid can leave stray lines or points beside the polygons (a shapefile layer holds one geometry type): keep the polygons."""
    if geom is None or geom.is_empty:
        return geom
    parts = [p for g in shapely.get_parts(geom) for p in (shapely.get_parts(g) if g.geom_type == "GeometryCollection" else [g])
             if p.geom_type in ("Polygon", "MultiPolygon") and not p.is_empty]
    parts = [q for p in parts for q in shapely.get_parts(p)]
    if not parts:
        return shapely.Polygon()
    return parts[0] if len(parts) == 1 else shapely.MultiPolygon(parts)


def _shapes_frame(ids, names, counties, geoms):
    return gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": counties,
                             "countyfp": ["56" + FIPS_OF[c] if c in FIPS_OF else "" for c in counties], "totreg": 0.0},
                            geometry=list(geoms), crs="EPSG:4326")


def shapes_2024():
    """The RDH 2024 precinct map (the app's precinct layer): (frame lon/lat, {(county, precinct): row})."""
    gdf = gpd.read_file("zip://%s!%s/%s.shp" % (ZIP_PATH, ALL_FOLDER, ALL_FOLDER)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_canon_county(c) for c in gdf["County"]]
    names = [str(p).strip() for p in gdf["Precinct"]]
    ids = _unique([str(u) for u in gdf["UNIQUE_ID"]])
    index = {}
    for i, k in enumerate(zip(county, names)):
        index.setdefault(k, i)
    return _shapes_frame(ids, names, county, gdf.geometry.values), index


def shapes_base():
    """The RDH 2026 precinct map (the app's precinct layer): (frame lon/lat, {(county, precinct): row})."""
    gdf = gpd.read_file("zip://%s!%s/%s.shp" % (BASE_ZIP, BASE_FOLDER, BASE_FOLDER)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_canon_county(c) for c in gdf["County"]]
    names = [str(p).strip() for p in gdf["Precinct"]]
    ids = _unique([str(u) for u in gdf["UNIQUE_ID"]])
    index = {}
    for i, k in enumerate(zip(county, names)):
        index.setdefault(k, i)
    return _shapes_frame(ids, names, county, gdf.geometry.values), index


def _vest_shapes(year):
    """VEST's precinct map of 2016, 2018 or 2020: (frame lon/lat, {(county, (a, b)): row})."""
    gdf = gpd.read_file("zip://%s!%s" % (os.path.join(RAW_DIR, "wy_%s.zip" % year), "wy_%s.shp" % year)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["_key"] = [(COUNTY_BY_FIPS[str(c)[-3:]], _vtd_key(str(v))) for c, v in zip(gdf["COUNTYFP20"], gdf["VTDST20"])]
    gdf = gdf[[k[1] is not None for k in gdf["_key"]]].reset_index(drop=True)
    gdf["_ks"] = [str(k) for k in gdf["_key"]]
    gdf["geometry"] = gdf.geometry.make_valid()
    first = gdf.drop_duplicates("_ks").set_index("_ks")["_key"]
    dis = gdf[["_ks", "geometry"]].dissolve(by="_ks", sort=False)
    keys = [first[k] for k in dis.index]
    ids = ["%s %d-%d" % (c, a, b) for c, (a, b) in keys]
    names = ["%d-%d" % (a, b) for c, (a, b) in keys]
    return _shapes_frame(ids, names, [k[0] for k in keys], dis.geometry.values), {k: i for i, k in enumerate(keys)}


def _park_2022_shapes():
    """Park County's own 2022 precinct map, one shape per precinct: (frame lon/lat, {(a, b): row})."""
    gdf = gpd.read_file("zip://%s!%s" % (OVERLAY_2022["zip"], OVERLAY_2022["shp"]))
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True).to_crs("EPSG:4326")
    gdf["_key"] = [_map_key(p) for p in gdf["precinct_n"]]
    gdf = gdf[[k is not None for k in gdf["_key"]]].reset_index(drop=True)
    gdf["_ks"] = [str(k) for k in gdf["_key"]]
    gdf["geometry"] = gdf.geometry.make_valid()
    first = gdf.drop_duplicates("_ks").set_index("_ks")["_key"]
    dis = gdf[["_ks", "geometry"]].dissolve(by="_ks", sort=False)
    keys = [first[k] for k in dis.index]
    county = OVERLAY_2022["county"]
    ids = ["%s 2022 %d-%d" % (county, a, b) for a, b in keys]
    names = ["%d-%d" % (a, b) for a, b in keys]
    return _shapes_frame(ids, names, [county] * len(keys), dis.geometry.values), {k: i for i, k in enumerate(keys)}


def read_year(year):
    """(sets, candidate frame, reference county totals) of one election. Each set is {"name", "shapes" (lon/lat), "votes", "direct"}:
    `direct` sets are on the 2026 precincts themselves (their votes are copied to the 2026 map); the others are moved onto it."""
    t0 = time.time()
    precincts, cands = _year_data(year)[:2]
    reg = Registry()
    cid_of = {}
    order = lambda c: (c[1] == "Write-ins", c[2] != "DEM", c[2] != "REP", c[1])
    for (office, district), lst in sorted(cands.items()):
        contest, dist = OFFICE_CONTEST[office], ("%02d" % int(district) if district else "")
        for fld, name, party in sorted(lst, key=order):
            cid_of[fld] = (contest, dist, reg.cid(contest, dist, name, party))
    ref = pd.DataFrame([(_canon_county(k[0]), cid_of[f][0], cid_of[f][2], v) for k, vs in precincts.items() for f, v in vs.items()],
                       columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()

    def long(pairs, ids):
        rows = [(ids[i], cid_of[f][0], cid_of[f][1], cid_of[f][2], v) for i, votes in pairs for f, v in votes.items() if v]
        out = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
        return out.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()

    sets, lost = [], 0.0
    if year in ("2026", "2024", "2022"):
        frame, index = shapes_base() if year == BASE_YEAR else shapes_2024()
        ids = frame["prec_id"].to_numpy()
        pairs = []
        for (county, precinct), votes in precincts.items():
            if year == "2022" and _canon_county(county) == OVERLAY_2022["county"]:
                continue
            i = index.get((_canon_county(county), precinct))
            if i is None:
                lost += sum(votes.values())
            else:
                pairs.append((i, votes))
        sets.append({"name": "", "shapes": frame, "votes": long(pairs, ids), "direct": year == BASE_YEAR})
        if year == "2022":
            pf, pindex = _park_2022_shapes()
            pids = pf["prec_id"].to_numpy()
            ppairs = []
            for (county, precinct), votes in precincts.items():
                if _canon_county(county) != OVERLAY_2022["county"]:
                    continue
                i = pindex.get(_map_key(precinct))
                if i is None:
                    lost += sum(votes.values())
                else:
                    ppairs.append((i, votes))
            sets.append({"name": "park", "shapes": pf, "votes": long(ppairs, pids), "direct": False})
    else:
        frame, index = _vest_shapes(year)
        ids = frame["prec_id"].to_numpy()
        pairs = []
        for (county, precinct), votes in precincts.items():
            i = index.get((_canon_county(county), _sos_key(precinct)))
            if i is None:
                lost += sum(votes.values())
            else:
                pairs.append((i, votes))
        sets.append({"name": "", "shapes": frame, "votes": long(pairs, ids), "direct": False})
    placed = sum(s["votes"]["votes"].sum() for s in sets)
    say(f"{year}: {len(precincts):,} results precincts; {placed:,.0f} votes placed, {lost:,.0f} (all races) with no matching shape "
        f"in {time.time() - t0:.0f}s")
    return sets, reg.frame(), ref


def _same_shape_rows(ov, src_geoms, tgt_geoms):
    """Rows of an overlay table that pair a source precinct with the target that has the same shape (overlap at least EXACT_IOU of
    their union); each source and each target is in at most one pair."""
    pid, tid, a = ov["pid"], ov["tid"], ov["a"]
    src = np.empty(len(src_geoms), dtype=object)
    src[:] = list(src_geoms)
    tgt = np.empty(len(tgt_geoms), dtype=object)
    tgt[:] = list(tgt_geoms)
    iou = a / np.maximum(shapely.area(src)[pid] + shapely.area(tgt)[tid] - a, 1e-9)
    rows = np.flatnonzero(iou >= EXACT_IOU)
    same = np.zeros(len(a), dtype=bool)
    used_s, used_t = set(), set()
    for r in rows[np.argsort(-iou[rows])]:
        if pid[r] in used_s or tid[r] in used_t:
            continue
        used_s.add(pid[r])
        used_t.add(tid[r])
        same[r] = True
    return same


# ============================================================================
# Writing
# ============================================================================
def write_shapes(shapes_ll, folder):
    shapes_ll = shapes_ll.copy()
    shapes_ll["geometry"] = [_only_polygons(g) for g in shapes_ll.geometry.values]
    path = os.path.join(folder, "precincts.shp")
    shapes_ll[["prec_id", "prec_name", "county", "countyfp", "totreg", "geometry"]].to_file(path, driver="ESRI Shapefile", encoding="utf-8")
    say(f"  wrote {path} ({len(shapes_ll):,} precincts)")


def load_bg_shapes():
    bg = gpd.read_file("zip://" + BG_ZIP_PATH).reset_index(drop=True)
    county = bg["COUNTYFP"].astype(str).str[-3:].map(COUNTY_BY_FIPS)
    bg_m = bg.to_crs(EQUAL_AREA_CRS)
    bg_m["geometry"] = bg_m.geometry.make_valid()
    drop = bg["GEOID"].isin(DROP_BGS).to_numpy()
    return bg["GEOID"].astype(str).to_numpy(), county.to_numpy(), list(bg_m.geometry.values), drop


VOTE_COLS = ["unit", "contest", "district", "cid", "votes"]


def build_year(year, bg, points, counties=None):
    t0 = time.time()
    say(f"===== {year} =====")
    folder = os.path.join(OUT_DIR, year)
    os.makedirs(folder, exist_ok=True)
    common.fd_clear_old_files(folder, ["precincts", "blockgroups", "precincts_2026map"], counties)
    sets, cands, ref = read_year(year)
    native = pd.concat([s["votes"] for s in sets], ignore_index=True)
    common.fd_contest_totals(native, "reported", ("PRS", "USS", "GOV"))
    totals = native.groupby(["contest", "district", "cid"], as_index=False)["votes"].sum()
    cands = cands.merge(totals, on=["contest", "district", "cid"], how="left").fillna({"votes": 0})
    cands["votes"] = cands["votes"].round().astype(int)
    cands = cands.sort_values(["contest", "district", "cid"]).reset_index(drop=True)
    cands.to_csv(os.path.join(folder, "candidates.csv"), index=False,
                 header=["Contest", "District", "Candidate ID", "Candidate", "Party", "Incumbent", "Votes"])

    all_shapes = pd.concat([s["shapes"] for s in sets], ignore_index=True)
    write_shapes(gpd.GeoDataFrame(all_shapes, geometry="geometry", crs="EPSG:4326"), folder)
    county_of = dict(zip(all_shapes["prec_id"], all_shapes["county"]))
    layers = {"precincts": common.fd_write_county_csvs(native, "Precinct ID", county_of, cands, folder, "precincts", counties)}

    base_ll = shapes_base()[0]   # the app's precincts, the 2026 map
    ids_base = base_ll["prec_id"].astype(str).to_numpy()
    base_geoms = [_only_polygons(g) for g in base_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values]
    geoids, bg_county, b_geoms, drop = bg
    on_base, bgs = [], []
    for s in sets:
        shapes_m = s["shapes"].reset_index(drop=True).to_crs(EQUAL_AREA_CRS)
        src_ids = shapes_m["prec_id"].to_numpy()
        votes = s["votes"]
        if counties:   # only the chosen counties' precincts need moving (the overlay is the slow part)
            pick = shapes_m["county"].isin(counties).to_numpy()
            shapes_m, src_ids = shapes_m[pick], src_ids[pick]
            votes = votes[votes["unit"].isin(set(src_ids))]
        src_geoms = [_only_polygons(g) for g in shapes_m.geometry.make_valid().values]
        label = f"{year} {s['name'] or 'statewide'}"
        if s["direct"]:
            on_base.append(votes)   # already on the 2026 precincts
        else:
            ov = common.fd_overlay_transfer(src_geoms, base_geoms, f"{label} precincts -> 2026 precincts", points)
            same = _same_shape_rows(ov, src_geoms, base_geoms)
            copied = np.zeros(len(src_geoms), dtype=bool)
            copied[ov["pid"][same]] = True
            say(f"  {int(copied.sum()):,} of {len(src_geoms):,} precincts have the same shape as a 2026 precinct and are copied; "
                f"the other {len(src_geoms) - int(copied.sum()):,} are allocated by overlap")
            keep = same | ~copied[ov["pid"]]
            ov = {k: v[keep] for k, v in ov.items()}
            alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
            alloc["unit"] = ids_base[alloc["target"].to_numpy()]
            on_base.append(alloc[VOTE_COLS])
        ov = common.fd_overlay_transfer(src_geoms, b_geoms, f"{label} precincts -> block groups", points)
        keep = ~drop[ov["tid"]]
        ov = {k: v[keep] for k, v in ov.items()}
        alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
        alloc["unit"] = geoids[alloc["target"].to_numpy()]
        bgs.append(alloc[VOTE_COLS])
    mb = pd.concat(on_base, ignore_index=True).groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    common.fd_contest_totals(mb, "on 2026 precincts", ("PRS", "USS", "GOV"))
    layers["map2026"] = common.fd_write_county_csvs(mb, "Precinct ID", dict(zip(ids_base, base_ll["county"])), cands, folder, "precincts_2026map", counties)
    b = pd.concat(bgs, ignore_index=True)
    common.fd_contest_totals(b, "on block groups", ("PRS", "USS", "GOV"))
    layers["blockgroups"] = common.fd_write_county_csvs(b, "GEOID", dict(zip(geoids, bg_county)), cands, folder, "blockgroups", counties)
    common.fd_validate(year, folder, layers, counties, ref, CHECK_CONTESTS)
    say(f"{year} done in {time.time() - t0:.0f}s")


def main(argv):
    counties = []
    for a in argv:
        if a.startswith("--county="):
            for name in a.split("=", 1)[1].split(","):
                if name.strip().lower() not in _COUNTY_BY_LOWER:
                    raise SystemExit(f"unknown county {name!r}; choose from {sorted(_COUNTY_BY_LOWER.values())}")
                counties.append(_COUNTY_BY_LOWER[name.strip().lower()])
    argv = [a for a in argv if not a.startswith("--county=")]
    unknown = [a for a in argv if a not in YEARS]
    if unknown:
        raise SystemExit(f"unknown year(s) {unknown}; choose from {YEARS}")
    years = [y for y in YEARS if y in argv] or list(YEARS)
    t0 = time.time()
    os.makedirs(OUT_DIR, exist_ok=True)
    common.fd_ensure_blocks(os.path.basename(BG_ZIP_PATH).split("_")[2], BG_ZIP_PATH, BLOCK20_ZIP, BLOCK_VAP20_CSV)
    points = common.fd_dasymetric_points(BLOCK20_ZIP, BLOCK_VAP20_CSV, EQUAL_AREA_CRS)
    bg = load_bg_shapes()
    for year in years:
        build_year(year, bg, points, counties or None)
    common.fd_write_report(OUT_DIR, YEARS, "Wyoming")
    common.fd_ensure_demographics("WyomingMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
