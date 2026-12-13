"""NevadaData: turns Nevada's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python NevadaData.py                     every year
    python NevadaData.py 2024 2022           only those years (2024 first if the 2024 map has never been written)
    python NevadaData.py --county=Washoe --county="Carson City"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Nevada/...
Writes  Election Info/Formatted Data/Nevada/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (2024: the Redistricting Data Hub map; older years: that election's map)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2024map.csv           the same votes moved onto the 2024 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, LTG, ATG, SOS, TRS (treasurer), CNT (controller), CNG (U.S. House), SEN (State Senate), ASS (State Assembly);
district is two digits. Candidate ID = contest + party code + number (CNGDEM01); only unique together with contest and district.

Where the votes come from (the same sources the old nevada.py used):
  results     the Secretary of State's precinct-level results CSV of each election (a "*" is a count the state hides: it is zero here).
  parties     2022 and 2024: the README of the Redistricting Data Hub zip (its vote column names carry the party letter);
              2016-2020: nevada_parties.py (from the certified candidate lists).
  maps        2024: the RDH 2024 precinct shapes; 2022: the RDH 2022 shapes; 2016-2020: the RDH shapes of those years. An election's results
              are matched to its own map by county and precinct (a precinct drawn in several pieces is joined into one shape).
Votes are moved between maps the way the app always did: in proportion to the voting-age population living in each overlap.
Without a county_totals_<year>.csv (County, Candidate ID, Votes) the check compares the layers with the whole results file (including
the provisional and special precincts that have no shape)."""
import csv
import io
import os
import re
import sys
import time
import zipfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common
import nevada_parties

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Nevada")
ELECTION_DIR = RAW_DIR
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Nevada")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Nevada")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_32_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_32_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "nv_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()   # no offshore block groups in Nevada
ZIP_PATH = os.path.join(RAW_DIR, "nv_2024_gen_prec.zip")
YEARS = ["2024", "2022", "2020", "2018", "2016"]
ALL_FOLDER = "nv_2024_gen_all_prec"
COUNTIES = {
    "001": "Churchill", "003": "Clark", "005": "Douglas", "007": "Elko", "009": "Esmeralda", "011": "Eureka", "013": "Humboldt",
    "015": "Lander", "017": "Lincoln", "019": "Lyon", "021": "Mineral", "023": "Nye", "027": "Pershing", "029": "Storey",
    "031": "Washoe", "033": "White Pine", "510": "Carson City",
}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTIES.values()}
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "LTG": "LTG", "ATG": "ATG", "SOS": "SOS", "TRE": "TRS", "CNT": "CNT",
                  "CON": "CNG", "SEN": "SEN", "ASS": "ASS"}
CHECK_CONTESTS = ("PRS", "USS", "GOV", "LTG", "ATG", "SOS", "TRS", "CNT", "CNG", "SEN", "ASS")
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "IAP": "Independent American",
              "NPP": "No Party Preference", "NON": "Nonpartisan", "OTH": "Other"}


def say(msg):
    print(msg, flush=True)


def party3(p):
    return "OTH" if p == "OTHER" or p not in PARTY_FULL else p


# ---- code carried over from the old nevada.py: result files, parties, precinct names ----
RESULT_FILES = {"2024": "2024StatewideGeneralElectionResults.csv", "2022": "2022 General Election Results by Precinct.csv",
                "2020": "2020 General Election Precinct-Level Results.csv", "2018": "Precinct Results 2018 General Election csv.zip",
                "2016": "2016 General Election Results (CSV Format).csv"}   # 2018's is a zip holding the one CSV
RESULT_ENCODINGS = {"2024": "utf-8-sig", "2022": "cp1252", "2020": "cp1252", "2018": "utf-8-sig", "2016": "utf-8-sig"}
README_ZIPS = {"2024": ZIP_PATH, "2022": os.path.join(RAW_DIR, "nv_2022_gen_prec.zip")}
LISTED_PARTY_YEARS = ("2020", "2018", "2016")
SHAPE_YEARS = {
    "2022": {"zip": os.path.join(RAW_DIR, "nv_2022_gen_prec.zip"), "shp": "nv_2022_gen_all_pber/nv_2022_gen_all_pber.shp",
             "county": "CNTY_NAME", "precinct": "PREC"},
    **{y: {"zip": os.path.join(RAW_DIR, "nv_%s.zip" % y), "shp": "nv_%s.shp" % y, "county": "COUNTY", "precinct": "NAME"}
       for y in ("2020", "2018", "2016")},
}
_PARTY_BY_LETTER = {"D": "DEM", "R": "REP", "L": "LBT", "A": "IAP", "I": "NPP", "N": "NON", "O": "OTHER"}
_PARTIES = {}


def _clean(s):
    return " ".join(str(s).split())


def _norm_id(text):
    """A precinct id with its spaces tidied and in capitals, so "Precinct 3N" and "PRECINCT  3N" are one precinct."""
    return _clean(text).upper()


def _old_precinct_key(county, precinct):
    """One spelling for a precinct of a 2016, 2018 or 2020 election, used for both the results file's names and the map's names, which
    differ ("Precinct 101" / "101", "01-Centerville" / "PRECINCT 01 - CENTERVILLE", "ARGENTA 01" / "PRECINCT 1 - ARGENTA"). The
    precinct's own number is the first number in the name, as a plain integer. Washoe's numbers are four digits (the 2018 results add
    two more, "100200" is 1002; 2020's names have a town in front and "(MP)" behind). Lyon is the exception: its precincts are named
    "FERNLEY 1", with a "27_" in front and " - in city" / " - out of city" behind in 2018. A precinct split in pieces (Douglas "01-1" and
    "01-2", Humboldt "Precinct 4 - City" and "- County", Lincoln "2 - CALIENTE-0" and "-1") has the same key in each piece, so the
    pieces are added up. A name with no number (Washoe's "PROVISIONAL" or "NEW RESIDENT") is kept as it is; it has no shape."""
    p = _clean(precinct)
    if county == "Lyon":
        p = re.sub(r"^\d+_", "", p)
        p = re.sub(r"\s*-\s*(in|out of) city$", "", p, flags=re.I)
        return p.upper()
    nums = re.findall(r"\d+", p)
    if not nums:
        return p.upper()
    return nums[0][:4] if county == "Washoe" else str(int(nums[0]))


def _map_precinct(year, county, precinct):
    """The precinct id of an official results line as the election's own map spells it. In 2022 Douglas County's results name its
    precincts "01-Centerville" and its map numbers them 1, 2, ...; Eureka County's results split precinct 3 into 3N and 3S and its map
    has the whole precinct."""
    if year in LISTED_PARTY_YEARS:
        return _old_precinct_key(county, precinct)
    p = _clean(precinct)
    if year == "2022":
        if county == "Douglas":
            m = re.match(r"^(\d+)\s*-", p)
            if m:
                p = str(int(m.group(1)))
        elif county == "Eureka":
            p = re.sub(r"^(Precinct \d+)[NS]$", r"\1", p, flags=re.I)
    return _norm_id(p)


_STATEWIDE_TITLES = {"president and vice president of the united states": "PRE", "united states senator": "USS", "governor": "GOV",
                     "lieutenant governor": "LTG", "attorney general": "ATG", "secretary of state": "SOS", "state treasurer": "TRE",
                     "state controller": "CNT"}   # in lower case: 2018 prints "Secretary Of State"
_DISTRICT_TITLES = (("CON", re.compile(r"^U\.S\. Representative in Congress, Dist(?:rict|\.) (\d+)$", re.I)),
                    ("SEN", re.compile(r"^State Senate, Dist(?:rict|\.) (\d+)$", re.I)),
                    ("ASS", re.compile(r"^State Assembly, Dist(?:rict|\.) (\d+)$", re.I)))


def _contest(title):
    """(office code, district) of a contest title, or None for a contest this app does not show (judges, school boards, ballot
    questions, county and local races)."""
    t = _clean(title)
    if t.lower() in _STATEWIDE_TITLES:
        return _STATEWIDE_TITLES[t.lower()], ""
    for office, pattern in _DISTRICT_TITLES:
        m = pattern.match(t)
        if m:
            return office, str(int(m.group(1)))
    return None


_README_FIELD = re.compile(r"^G(?:\d\d)?(PRE|USS|GOV|LTG|ATG|SOS|TRE|CNT|CON\d\d|SL\d{2,3}|SU\d{2})([A-Z])\w{3}\s+(\S.*?)\s*$")


def _readme_parties(year):
    """{(office, district): [(description, party)]} of the RDH file of one election, from the field list in its README: the vote column's
    name carries the party letter and its description holds the contest and the candidate. Descriptions are lower case, spaces tidied."""
    if year in _PARTIES:
        return _PARTIES[year]
    text = zipfile.ZipFile(README_ZIPS[year]).read("README.txt").decode("utf-8", "replace")
    out = {}
    for line in text.splitlines():
        m = _README_FIELD.match(line.strip())
        if not m:
            continue
        code, letter, desc = m.groups()
        office = {"SL": "ASS", "SU": "SEN", "CO": "CON"}.get(code[:2], code[:3])
        district = str(int(code[3:])) if office == "CON" else str(int(code[2:])) if office in ("ASS", "SEN") else ""
        out.setdefault((office, district), []).append((_clean(desc).lower(), _PARTY_BY_LETTER.get(letter, "OTHER")))
    _PARTIES[year] = out
    return out


_UPPER_OK = {"II", "III", "IV"}


def _display_name(raw):
    """"Last, First" as "First Last"; names the state prints in capitals ("SISOLAK, Steve", "MICHELEE") are put in ordinary case."""
    n = _clean(raw)
    if "," in n:
        last, first = [x.strip() for x in n.split(",", 1)]
        m = re.match(r"^(Jr\.?|Sr\.?|II|III|IV),\s*(.+)$", first, re.I)   # "Strawder, Jr., Robert Van": the suffix goes last
        if m:
            last, first = last + " " + m.group(1), m.group(2)
        n = first + " " + last
    out = []
    for w in n.split():
        letters = re.sub(r"[^A-Za-z]", "", w)
        if len(letters) > 1 and letters.isupper() and letters not in _UPPER_OK:
            w = re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), w)
            w = re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), w)
        out.append(w)
    return " ".join(out)


def _candidate(year, office, district, raw, unknown):
    """(name, party) of a candidate line. The president is listed as a ticket ("Harris, Kamala D. and Walz, Tim"); it is shown by the
    first name. "None Of These Candidates" is party OTHER. A candidate the README does not list is reported in `unknown` (party OTHER)."""
    n = _clean(raw)
    if n.lower() == "none of these candidates":
        return "None of These Candidates", "OTHER"
    target = n.lower()
    party = None
    if year in LISTED_PARTY_YEARS:
        party = nevada_parties.PARTIES[year].get((office, district, n))
    else:
        for desc, p in _readme_parties(year).get((office, district), ()):
            if target in desc:
                party = p
                break
    if party is None:
        unknown.add((office, district, n))
        party = "OTHER"
    if office == "PRE" and " and " in n:
        n = n.split(" and ")[0]
    return _display_name(n), party


def _canonical_county(name):
    c = _clean(name)
    return _COUNTY_BY_LOWER.get(c.lower(), c)


def _read_official(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) of one election's official CSV. A field is
    `office|district|name`."""
    path = os.path.join(RAW_DIR, RESULT_FILES[year])
    if path.lower().endswith(".zip"):   # 2018: a zip holding the one CSV
        with zipfile.ZipFile(path) as z:
            text = z.read(next(n for n in z.namelist() if n.lower().endswith(".csv"))).decode(RESULT_ENCODINGS[year])
        rows = list(csv.reader(io.StringIO(text, newline="")))
    else:
        with open(path, encoding=RESULT_ENCODINGS[year], newline="") as fh:
            rows = list(csv.reader(fh))
    head = next(i for i, r in enumerate(rows) if r and _clean(r[0].lstrip("\ufeff")).lower() == "jurisdiction")
    cols = {}
    for j, name in enumerate(rows[head]):
        n = _clean(name.lstrip("\ufeff")).lower()
        if n in ("jurisdiction", "precinct", "votes"):
            cols[n] = j
        elif n in ("race", "contest"):
            cols["race"] = j
        elif n in ("candidate", "selection"):
            cols["candidate"] = j
    need = max(cols.values())
    precincts, cands, unknown, hidden = {}, {}, set(), 0
    for r in rows[head + 1:]:
        if len(r) <= need:
            continue
        contest = _contest(r[cols["race"]])
        if contest is None:
            continue
        office, district = contest
        name, party = _candidate(year, office, district, r[cols["candidate"]], unknown)
        county = _canonical_county(r[cols["jurisdiction"]])
        key = (county, _map_precinct(year, county, r[cols["precinct"]]))
        fld = "%s|%s|%s" % (office, district, name)
        txt = r[cols["votes"]].strip().replace(",", "")
        if not txt.isdigit():
            hidden += 1
            txt = "0"
        votes = precincts.setdefault(key, {})
        votes[fld] = votes.get(fld, 0.0) + int(txt)
        lst = cands.setdefault((office, district), [])
        if fld not in [c[0] for c in lst]:
            lst.append((fld, name, party))
    if hidden:
        say(f"{year}: {hidden:,} vote counts are hidden (*) in the results file and count as zero")
    if unknown:
        say(f"{year}: {len(unknown)} candidates are not in the README/party list, so their party is unknown (shown as other): "
            + "; ".join("%s %s %s" % u for u in sorted(unknown)[:8]))
    return precincts, cands


# ---- the standard-format pieces -----------------------------------------------------------------------------------------------
class Registry:
    """Hands out the candidate ids (CNGDEM01) and keeps the candidate table."""

    def __init__(self):
        self.ids, self.count, self.rows = {}, {}, []

    def cid(self, contest, district, name, party):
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


def _district(d):
    d = str(d).strip()
    return "%02d" % int(d) if d.isdigit() else d


def _countyfp(name):
    code = next((k for k, v in COUNTIES.items() if v == name), "")
    return "32" + code if code else ""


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
    return gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": counties, "countyfp": [_countyfp(c) for c in counties],
                             "totreg": 0.0}, geometry=geoms, crs="EPSG:4326")


def _shapes_2024():
    """The RDH 2024 precinct map: (frame lon/lat, keys), key = (county, normalized precinct)."""
    gdf = gpd.read_file("zip://%s!%s/%s.shp" % (ZIP_PATH, ALL_FOLDER, ALL_FOLDER)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf = gdf[[_clean(c) not in ("", "0") for c in gdf["County"]]].reset_index(drop=True)   # RDH's placeholder shape of county "0"
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_canonical_county(c) for c in gdf["County"]]
    ids = gdf["UNIQUE_ID"].astype(str).to_numpy()
    keys = [(c, _map_precinct("2024", c, p)) for c, p in zip(county, gdf["Precinct"])]
    return _shapes_frame(ids, gdf["Precinct"].astype(str).map(_clean).to_numpy(), county, gdf.geometry.values), keys


def _shapes_old(year):
    """An older election's own precinct map, one shape per (county, precinct) key: pieces of one precinct are joined."""
    cfg = SHAPE_YEARS[year]
    gdf = gpd.read_file("zip://%s!%s" % (cfg["zip"], cfg["shp"]))
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf = gdf.to_crs(EQUAL_AREA_CRS)
    gdf["geometry"] = gdf.geometry.make_valid()
    shapes = list(gdf.geometry.values)
    groups, names = {}, {}
    for i, (county, precinct) in enumerate(zip(gdf[cfg["county"]], gdf[cfg["precinct"]])):
        c = _canonical_county(county)
        key = (c, _map_precinct(year, c, precinct))
        if key[1]:
            groups.setdefault(key, []).append(i)
            names.setdefault(key, _clean(precinct))
    keys = list(groups)
    geoms = [shapes[groups[k][0]] if len(groups[k]) == 1 else shapely.make_valid(shapely.union_all([shapes[i] for i in groups[k]]))
             for k in keys]
    ll = gpd.GeoSeries(geoms, crs=EQUAL_AREA_CRS).to_crs("EPSG:4326")
    ids = ["%s %s" % (c, p) for c, p in keys]
    return _shapes_frame(ids, [names[k] for k in keys], [k[0] for k in keys], list(ll.values)), keys


def read_year(year):
    """(shapes lon/lat, votes long frame, candidate frame, reference county totals) of one election."""
    t0 = time.time()
    precincts, cands = _read_official(year)
    reg = Registry()
    cid_of = {}
    for (office, district), lst in sorted(cands.items()):
        contest, dist = OFFICE_CONTEST[office], _district(district)
        for fld, name, party in sorted(lst, key=lambda c: (c[1] == "None of These Candidates", c[2] != "DEM", c[2] != "REP", c[1])):
            cid_of[fld] = (contest, dist, reg.cid(contest, dist, name, party))
    shapes, keys = _shapes_2024() if year == "2024" else _shapes_old(year)
    first = {}
    for i, k in enumerate(keys):
        first.setdefault(k, i)   # a precinct name twice on one map: its votes go to the first shape only
    if len(first) < len(keys):
        say(f"{year}: {len(keys) - len(first)} shapes repeat another shape's precinct name; their votes are counted once")
    ids = shapes["prec_id"].to_numpy()
    rows, ref_rows, lost, placed = [], [], 0.0, 0.0
    for key, votes in precincts.items():
        i = first.get(key)
        for fld, v in votes.items():
            contest, dist, cid = cid_of[fld]
            ref_rows.append((key[0], contest, cid, v))
            if i is None:
                lost += v
            elif v:
                rows.append((ids[i], contest, dist, cid, v))
                placed += v
    votes = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
    votes = votes.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    ref = pd.DataFrame(ref_rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()
    say(f"{year}: {len(precincts):,} results precincts, {len(shapes):,} shapes; {placed:,.0f} votes placed, {lost:,.0f} (all races) "
        f"in results precincts with no shape (provisional and special precincts) in {time.time() - t0:.0f}s")
    return shapes, votes, reg.frame(), ref


# ============================================================================
# Writing
# ============================================================================
def write_shapes(shapes_ll, folder):
    shapes_ll = shapes_ll.copy()
    shapes_ll["geometry"] = [_only_polygons(g) for g in shapes_ll.geometry.values]
    path = os.path.join(folder, "precincts.shp")
    shapes_ll[["prec_id", "prec_name", "county", "countyfp", "totreg", "geometry"]].to_file(path, driver="ESRI Shapefile", encoding="utf-8")
    say(f"  wrote {path} ({len(shapes_ll):,} precincts)")


def load_2024_shapes():
    path = os.path.join(OUT_DIR, "2024", "precincts.shp")
    if not os.path.exists(path):
        raise SystemExit("the 2024 precinct map is not there yet: run `python NevadaData.py 2024` first (older years are allocated onto it)")
    return gpd.read_file(path)


def load_bg_shapes():
    bg = gpd.read_file("zip://" + BG_ZIP_PATH).reset_index(drop=True)
    county = bg["COUNTYFP"].astype(str).str[-3:].map(COUNTIES)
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
    common.fd_clear_old_files(folder, ["precincts", "blockgroups", "precincts_2024map"], counties)
    shapes, native, cands, ref = read_year(year)
    common.fd_contest_totals(native, "reported", ("PRS", "USS", "GOV"))
    totals = native.groupby(["contest", "district", "cid"], as_index=False)["votes"].sum()
    cands = cands.merge(totals, on=["contest", "district", "cid"], how="left").fillna({"votes": 0})
    cands["votes"] = cands["votes"].round().astype(int)
    cands = cands.sort_values(["contest", "district", "cid"]).reset_index(drop=True)
    cands.to_csv(os.path.join(folder, "candidates.csv"), index=False,
                 header=["Contest", "District", "Candidate ID", "Candidate", "Party", "Incumbent", "Votes"])

    write_shapes(shapes, folder)
    county_of = dict(zip(shapes["prec_id"], shapes["county"]))
    layers = {"precincts": common.fd_write_county_csvs(native, "Precinct ID", county_of, cands, folder, "precincts", counties)}

    p24_ll = shapes.reset_index(drop=True) if year == "2024" else load_2024_shapes()
    ids24 = p24_ll["prec_id"].astype(str).to_numpy()
    geoids, bg_county, b_geoms, drop = bg
    shapes_m = shapes.reset_index(drop=True).to_crs(EQUAL_AREA_CRS)
    src_ids = shapes_m["prec_id"].to_numpy()
    votes = native
    if counties:   # only the chosen counties' precincts need moving (the overlay is the slow part)
        pick = shapes_m["county"].isin(counties).to_numpy()
        shapes_m, src_ids = shapes_m[pick], src_ids[pick]
        votes = votes[votes["unit"].isin(set(src_ids))]
    src_geoms = [_only_polygons(g) for g in shapes_m.geometry.make_valid().values]
    if year == "2024":
        m24 = votes   # the 2024 map is the app's precinct layer
    else:
        p24_geoms = list(p24_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values)
        ov = common.fd_overlay_transfer(src_geoms, p24_geoms, f"{year} precincts -> 2024 precincts", points)
        alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
        alloc["unit"] = ids24[alloc["target"].to_numpy()]
        m24 = alloc[VOTE_COLS]
    ov = common.fd_overlay_transfer(src_geoms, b_geoms, f"{year} precincts -> block groups", points)
    keep = ~drop[ov["tid"]]
    ov = {k: v[keep] for k, v in ov.items()}
    alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
    alloc["unit"] = geoids[alloc["target"].to_numpy()]
    b = alloc[VOTE_COLS]
    common.fd_contest_totals(m24, "on 2024 precincts", ("PRS", "USS", "GOV"))
    layers["map2024"] = common.fd_write_county_csvs(m24, "Precinct ID", dict(zip(ids24, p24_ll["county"])), cands, folder, "precincts_2024map", counties)
    common.fd_contest_totals(b, "on block groups", ("PRS", "USS", "GOV"))
    layers["blockgroups"] = common.fd_write_county_csvs(b, "GEOID", dict(zip(geoids, bg_county)), cands, folder, "blockgroups", counties)
    sov = common.fd_reference_from_csv(os.path.join(RAW_DIR, f"county_totals_{year}.csv"))   # official county totals, if you add the file
    common.fd_validate(year, folder, layers, counties, sov if sov is not None else ref, CHECK_CONTESTS)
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
    common.fd_write_report(OUT_DIR, YEARS, "Nevada")
    common.fd_ensure_demographics("NevadaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
