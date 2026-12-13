"""MontanaData: turns Montana's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python MontanaData.py                    every year
    python MontanaData.py 2024               only those years (2026 first if the 2026 map has never been written)
    python MontanaData.py --county=Missoula --county="Lewis and Clark"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Montana/...   2026-General-Election-Precinct-by-Precinct-Report.txt (the Secretary of State's 2026 precinct
                                             results, one tab-separated file), 2026MontanaVotingPrecincts_shp.zip (the state's 2026 precinct
                                             map), mt_2024_gen_prec.zip (the Redistricting Data Hub's 2024 precinct shapes, which also hold
                                             the 2024 votes in their columns, and its README: candidate names and parties)
Writes  Election Info/Formatted Data/Montana/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (0: the maps have no registration)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2026map.csv           the same votes moved onto the 2026 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, ATG, AUD, SOS, SPI (superintendent of public instruction), CNG (U.S. House), SEN (State Senate), HSE (State
House); district is two digits (statewide: none). Candidate ID = contest + party code + number (GOVREP01); only unique together with
contest and district.

Where the votes come from:
  2026        the Secretary of State's precinct file matched to the state's 2026 precinct map by county and precinct (no allocation: that
              is the app's map). Races: U.S. Senate, U.S. House, State Senate, State House (no president, governor or other statewide
              office in 2026). Public Service Commission, judges, ballot issues and local contests are not read.
  2024        the votes in the RDH 2024 precinct file (from the Secretary of State's results), on that file's own map, moved onto the 2026
              precincts. Races: president, U.S. Senate, governor (shown by the governor; the lieutenant governor runs on the ticket),
              attorney general, auditor, secretary of state, superintendent, U.S. House, State Senate, State House. Public Service
              Commission, the Supreme Court and ballot issues are not read.
Moving votes: a precinct that kept its shape is copied; the rest are allocated in proportion to the voting-age population living in
each overlap. Without a county_totals_<year>.csv (County, Candidate ID, Votes) in the raw folder, the check compares the layers with the
whole of each year's results (votes of precincts with no shape included); with one, with those official county totals."""
import os
import re
import struct
import sys
import time
import urllib.request
import zipfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Montana")
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Montana")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Montana")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_30_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_30_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "mt_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()   # no offshore block groups in Montana
ZIP_PATH = os.path.join(RAW_DIR, "mt_2024_gen_prec.zip")   # the RDH 2024 precinct shapes and votes
RDH_SHP = "mt_2024_gen_all_prec/mt_2024_gen_all_prec.shp"
RDH_DBF = "mt_2024_gen_all_prec/mt_2024_gen_all_prec.dbf"
README_NAME = "README.txt"
# The app's precinct map: the state's own 2026 precincts.
BASE_ZIP = os.path.join(RAW_DIR, "2026MontanaVotingPrecincts_shp.zip")
BASE_SHP = "MontanaVotingPrecincts_shp/VotingPrecincts.shp"
RESULTS_2026 = os.path.join(RAW_DIR, "2026-General-Election-Precinct-by-Precinct-Report.txt")
common.FD_LAYER_NAMES["map2026"] = "2026 Map"
BASE_YEAR = "2026"   # the year whose precinct map is the app's map; every other election is carried onto it
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]   # newest first: the order the years are listed in the app
EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2026 precinct by at least this share of their union is the same precinct

CHECK_CONTESTS = ("PRS", "USS", "GOV", "ATG", "AUD", "SOS", "SPI", "CNG", "SEN", "HSE")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "ATG": "ATG", "AUD": "AUD", "SOS": "SOS", "SUP": "SPI", "CON": "CNG",
                  "SEN": "SEN", "HSE": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "IND": "Independent", "OTH": "Other"}
_PARTY_CODES = {"REPUBLICAN": "REP", "REP": "REP", "DEMOCRAT": "DEM", "DEMOCRATIC": "DEM", "DEM": "DEM", "LIBERTARIAN": "LBT", "LIB": "LBT",
                "LBT": "LBT", "GREEN": "GRN", "GRN": "GRN", "INDEPENDENT": "IND", "IND": "IND", "": ""}   # (anything else, such as the
# We The People party "WTP" or a nonpartisan "NON", is "OTHER")
COUNTY_BY_FIPS = {"001": "Beaverhead", "003": "Big Horn", "005": "Blaine", "007": "Broadwater", "009": "Carbon", "011": "Carter",
                  "013": "Cascade", "015": "Chouteau", "017": "Custer", "019": "Daniels", "021": "Dawson", "023": "Deer Lodge",
                  "025": "Fallon", "027": "Fergus", "029": "Flathead", "031": "Gallatin", "033": "Garfield", "035": "Glacier",
                  "037": "Golden Valley", "039": "Granite", "041": "Hill", "043": "Jefferson", "045": "Judith Basin", "047": "Lake",
                  "049": "Lewis and Clark", "051": "Liberty", "053": "Lincoln", "055": "McCone", "057": "Madison", "059": "Meagher",
                  "061": "Mineral", "063": "Missoula", "065": "Musselshell", "067": "Park", "069": "Petroleum", "071": "Phillips",
                  "073": "Pondera", "075": "Powder River", "077": "Powell", "079": "Prairie", "081": "Ravalli", "083": "Richland",
                  "085": "Roosevelt", "087": "Rosebud", "089": "Sanders", "091": "Sheridan", "093": "Silver Bow", "095": "Stillwater",
                  "097": "Sweet Grass", "099": "Teton", "101": "Toole", "103": "Treasure", "105": "Valley", "107": "Wheatland",
                  "109": "Wibaux", "111": "Yellowstone"}
FIPS_OF = {v: k for k, v in COUNTY_BY_FIPS.items()}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTY_BY_FIPS.values()}


def say(msg):
    print(msg, flush=True)


def _clean(s):
    return " ".join(str(s).split())


def _norm_id(text):
    """A precinct id with its spaces tidied and in capitals, so "Prec 3" and "PREC  3" are one precinct."""
    return _clean(text).upper()


def _county_key(name):
    """A county as the maps spell it, in capitals: "Lewis and Clark County" and "LEWIS AND CLARK" are "LEWIS AND CLARK"."""
    n = _clean(name).upper().replace("&", "AND")
    return n[:-7].strip() if n.endswith(" COUNTY") else n


def _canonical_county(name):
    k = _county_key(name)
    return _COUNTY_BY_LOWER.get(k.lower(), k.title())


# The 2026 results and the state's 2026 map name most precincts alike ("PREC 12"), but five counties spell them differently: the results
# say "PREC 01" (Beaverhead), "PCT 01" (Flathead, Powell, Sweet Grass) or "PRECINCT 1" (Lewis and Clark) where the map says "PRECINCT 01 -
# D-CITY", "PRECINCT 1", "PRECINCT #1.80" or "PRECINCT 01". In those counties a precinct is its number. One name is a typo of the map's:
# Carbon's results print "P 8 RED LODGE WARD 1" for the map's "P 8 RED LODGE WARD 2" (the map has no ward 1 in that precinct).
_NUMBERED_COUNTIES = {"BEAVERHEAD", "FLATHEAD", "POWELL", "LEWIS AND CLARK", "SWEET GRASS"}
_PRECINCT_ALIASES = {("CARBON", "P 8 RED LODGE WARD 1"): "P 8 RED LODGE WARD 2"}


def _precinct_key(county, precinct):
    """The key of a 2026 precinct, the same for the results' spelling and the map's."""
    p = _norm_id(precinct)
    if (county, p) in _PRECINCT_ALIASES:
        p = _PRECINCT_ALIASES[(county, p)]
    if county in _NUMBERED_COUNTIES:
        m = re.search(r"\d+", p)
        if m:
            return str(int(m.group()))
    return p


_UPPER_OK = {"II", "III", "IV"}


def _display_name(raw):
    """Names the state prints in capitals ("SAM FORSTAG", "SHANNON O'BRIEN") are put in ordinary case."""
    n = _clean(raw)
    if "," in n:
        last, first = [x.strip() for x in n.split(",", 1)]
        n = first + " " + last
    out = []
    for w in n.split():
        letters = "".join(ch for ch in w if ch.isalpha())
        if len(letters) > 1 and letters.isupper() and letters not in _UPPER_OK:
            w = re.sub(r"[^\W\d_]+", lambda m: m.group(0).capitalize(), w)
            w = re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), w)
        out.append(w)
    return " ".join(out)


def _party(code):
    return _PARTY_CODES.get(_clean(code).upper(), "OTHER")


def _to_num(x):
    try:
        return int(round(float(str(x).replace(",", ""))))
    except ValueError:
        return 0


# ---- 2024: the RDH file (shapes, votes in the columns, candidates in the README) ----------------------------------------------------
# A column is `G<yy><office><party letter><first three letters of the surname>`; congressional columns are GCON<district><party><3>,
# State House GSL<district 3 digits><party><3> and State Senate GSU<district 2 digits><party><3>. The README lists each column's
# candidate: "G24ATGDALK BEN ALKE-:-DEM-:-ATTORNEY GENERAL".
_RDH_OFFICES = ("PRE", "USS", "GOV", "ATG", "AUD", "SOS", "SUP")
_README_LINE = re.compile(r"^(G\d\d[A-Z]{3}[A-Z]\w{3}|GCON\d\d\w{4}|GS[LU]\d+\w{4})\s+(.*?)-:-(\w+)-:-(.*?)\s*$")
_RDH_CANDS = {}


def _rdh_race(col):
    """(office code, district) of an RDH column, or None for a race this app does not show."""
    m = re.match(r"^G\d\d([A-Z]{3})[A-Z]\w{3}$", col)
    if m and m.group(1) in _RDH_OFFICES:
        return m.group(1), ""
    m = re.match(r"^GCON(\d\d)", col)
    if m:
        return "CON", str(int(m.group(1)))
    m = re.match(r"^GSU(\d+)", col)
    if m:
        return "SEN", str(int(m.group(1)))
    m = re.match(r"^GSL(\d+)", col)
    if m:
        return "HSE", str(int(m.group(1)))
    return None


def _rdh_candidates():
    """{column: ((office, district), full name, party code)} from the README of the RDH file."""
    if not _RDH_CANDS:
        with zipfile.ZipFile(ZIP_PATH) as z:
            text = z.read(README_NAME).decode("utf-8", "replace")
        for line in text.split("\n"):
            m = _README_LINE.match(line.rstrip())
            if m and _rdh_race(m.group(1)):
                _RDH_CANDS[m.group(1)] = (_rdh_race(m.group(1)), m.group(2), m.group(3))
    return _RDH_CANDS


def _read_dbf(zip_path, member):
    """[{field: text}] of a .dbf file inside a zip (an attribute table), without geopandas."""
    with zipfile.ZipFile(zip_path) as z:
        b = z.read(member)
    n, header_len, row_len = struct.unpack("<xxxxIHH", b[:12])
    fields, o = [], 32
    while b[o] != 13:
        fields.append((b[o:o + 11].split(b"\0")[0].decode("ascii"), b[o + 16]))
        o += 32
    rows = []
    for i in range(n):
        rec = b[header_len + i * row_len:header_len + (i + 1) * row_len]
        p, d = 1, {}
        for name, length in fields:
            d[name] = rec[p:p + length].decode("utf-8", "replace").strip()
            p += length
        rows.append(d)
    return rows


def _read_rows_2024():
    """[(county, precinct key, office, district, name, party, votes)] of the RDH file's vote columns, names and parties from its README."""
    cands = _rdh_candidates()
    out = []
    for r in _read_dbf(ZIP_PATH, RDH_DBF):
        county, precinct = _county_key(r["County"]), _norm_id(r["Precinct"])
        for col, (race, name, party) in cands.items():
            v = _to_num(r.get(col, 0))
            if v:
                out.append((county, precinct, race[0], race[1], _display_name(name), _party(party), v))
    return out


# ---- 2016-2022: the Secretary of State's precinct-by-precinct workbooks, on the map of the RDH / VEST file of that election ----------------
# The workbook holds every race of the election. Up to 2020 its columns are CountyName, PrecinctName, RaceName, PartyCode, Votes,
# NameOnBallot (then the precinct's House and Senate districts); 2022 has County ID, County, Precinct, Race Name, First Name, Last Name,
# Party, Votes. The races this app shows: the president, U.S. Senate, U.S. House (one at-large seat until 2022, then districts 1-2), governor,
# secretary of state, attorney general, auditor, superintendent of public instruction, State Senate and State House. The Public Service
# Commission, Supreme Court, judges, ballot issues and local races are left out. The precinct maps are the VEST files (mt_2016.zip,
# mt_2018.zip, mt_2020.zip; their SOSPRECINC column is the workbook's precinct name) and the RDH 2022 "no splits" layer (PREC_NAME).
Z22 = os.path.join(RAW_DIR, "mt_gen_2022_prec.zip")
OLD_SRC = {y: {"xlsx": os.path.join(RAW_DIR, name), "layout": "old", "zip": os.path.join(RAW_DIR, "mt_%s.zip" % y), "shp": "mt_%s.shp" % y,
               "county": "COUNTY", "key": "SOSPRECINC", "name": "NAME", "id": None}
           for y, name in (("2016", "2016-General-Results-by-Precinct.xlsx"), ("2018", "2018-GeneralPrecinct-by-Precinct_Votes.xlsx"),
                           ("2020", "2020_General_Precinct-by-Precinct.xlsx"))}
OLD_SRC["2022"] = {"xlsx": os.path.join(RAW_DIR, "2022_General_Precinct_by_Precinct.xlsx"), "layout": "2022", "zip": Z22,
                   "shp": "mt_22_no_splits_prec/mt_22_no_splits_prec.shp", "county": "COUNTYNM", "key": "PREC_NAME", "name": "PREC_NAME",
                   "id": "UNIQUE_ID"}
_OLD_ALIASES = {("MADISON", "JEFF ISLAND"): "JEFFERSON ISLAND"}
_OLD_RACES = ((re.compile(r"^PRESIDENT(?: AND VICE PRESIDENT)?$"), "PRE"), (re.compile(r"^UNITED STATES SENATOR$"), "USS"),
              (re.compile(r"^GOVERNOR(?: AND LT\. GOVERNOR)?$"), "GOV"), (re.compile(r"^SECRETARY OF STATE$"), "SOS"),
              (re.compile(r"^ATTORNEY GENERAL$"), "ATG"), (re.compile(r"^STATE AUDITOR$"), "AUD"),
              (re.compile(r"^STATE SUPERINTENDENT OF PUBLIC INSTRUCTION$"), "SUP"))


def _old_precinct(county, name):
    """A precinct key the workbook and the map agree on: capitals, "_" as a space, no trailing ".", numbers without float noise
    (the map has "39.2" where a workbook has "39.200000000000003")."""
    p = _norm_id(name).replace("_", " ").rstrip(".").strip()
    if re.fullmatch(r"\d+\.\d{8,}", p):
        p = repr(round(float(p), 6))
    return _OLD_ALIASES.get((county, p), p)


def _contest_old(race):
    """(office, district) of a workbook race name, or None for a race this app does not show."""
    t = _clean(race).upper().replace("&", "AND")
    for pat, office in _OLD_RACES:
        if pat.match(t):
            return office, ""
    m = re.match(r"^UNITED STATES REPRESENTATIVE(?: - (\d+)(?:ST|ND|RD|TH) DISTRICT)?$", t)
    if m:
        return "CON", str(int(m.group(1) or 1))
    m = re.match(r"^STATE REPRESENTATIVE DISTRICT (\d+)$", t)
    if m:
        return "HSE", str(int(m.group(1)))
    m = re.match(r"^STATE SENATOR DISTRICT (\d+)$", t)
    if m:
        return "SEN", str(int(m.group(1)))
    return None


def _xlsx_rows(path):
    """[{column letter: text}] of every row of every sheet of an .xlsx workbook, without openpyxl."""
    import html

    with zipfile.ZipFile(path) as z:
        shared = [html.unescape(re.sub(r"<[^>]+>", "", x)) for x in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8"), re.S)]
        for sheet in sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)):
            for row in re.findall(r"<row[^>]*>(.*?)</row>", z.read(sheet).decode("utf-8"), re.S):
                out = {}
                for col, attr, inner in re.findall(r'<c r="([A-Z]+)\d+"([^>]*?)(?:/>|>(.*?)</c>)', row, re.S):
                    v = re.search(r"<v>(.*?)</v>", inner or "")
                    if v:
                        out[col] = shared[int(v.group(1))] if 't="s"' in attr else v.group(1)
                    elif inner:
                        t = re.search(r"<t[^>]*>(.*?)</t>", inner, re.S)
                        if t:
                            out[col] = html.unescape(t.group(1))
                if out:
                    yield out


def _read_rows_old(year):
    """[(county, precinct key, office, district, name, party, votes)] of a 2016-2022 workbook's lines for the races this app shows."""
    cfg, out = OLD_SRC[year], []
    for r in _xlsx_rows(cfg["xlsx"]):
        if cfg["layout"] == "2022":
            county, precinct, race, party, votes = r.get("B"), r.get("C"), r.get("D"), r.get("G"), r.get("H")
            name = "%s %s" % (r.get("E", ""), r.get("F", ""))
        else:
            county, precinct, race, party, votes, name = r.get("A"), r.get("B"), r.get("C"), r.get("D"), r.get("E"), r.get("F")
        if not (county and precinct and race and name and votes and str(votes).strip().isdigit()):
            continue
        contest = _contest_old(race)
        if contest is None:
            continue
        if contest[0] in ("PRE", "GOV"):
            name = re.split(r" AND ", _clean(name).upper().replace("&", "AND"))[0]   # "JOE BIDEN AND KAMALA HARRIS": the top of the ticket
        county = _county_key(county)
        out.append((county, _old_precinct(county, precinct), contest[0], contest[1], _display_name(name), _party(party), int(votes)))
    return out


# ---- 2026: the Secretary of State's precinct file ----------------------------------------------------------------------------------
# Tab-separated: County ID, County, Precinct, Race, District, Candidate Last Name, Party, Votes, Full Name On Ballot. The races this app
# shows have the titles below; the district is in the District column ("1ST CONGRESSIONAL", "HD 055", "SD 28").
_TITLES_2026 = (("USS", re.compile(r"^UNITED STATES SENATOR$"), None),
                ("CON", re.compile(r"^UNITED STATES REPRESENTATIVE$"), re.compile(r"^(\d+)(?:ST|ND|RD|TH) CONGRESSIONAL$")),
                ("HSE", re.compile(r"^STATE REPRESENTATIVE DISTRICT (\d+)$"), None),
                ("SEN", re.compile(r"^STATE SENATOR DISTRICT (\d+)$"), None))


def _contest_2026(title, district):
    t, d = _clean(title).upper(), _clean(district).upper()
    for office, pat, dpat in _TITLES_2026:
        m = pat.match(t)
        if not m:
            continue
        if office == "USS":
            return office, ""
        if dpat is not None:
            m = dpat.match(d)
        return (office, str(int(m.group(1)))) if m else None
    return None


def _read_rows_2026():
    """[(county, precinct key, office, district, name, party, votes)] of the 2026 file's lines for the races this app shows."""
    out = []
    with open(RESULTS_2026, encoding="utf-8-sig", errors="replace", newline="") as fh:
        next(fh)
        for line in fh:
            r = line.rstrip("\r\n").split("\t")
            if len(r) < 9:
                continue
            contest = _contest_2026(r[3], r[4])
            if contest is None:
                continue
            txt = r[7].strip().replace(",", "")
            if not txt.isdigit():
                continue
            county = _county_key(r[1])
            out.append((county, _precinct_key(county, r[2]), contest[0], contest[1], _display_name(r[8] or r[5]), _party(r[6]), int(txt)))
    return out


def _read_official(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) of one election. A field is
    `office|district|name`. The candidates of a race are those with votes."""
    rows = _read_rows_2026() if year == "2026" else _read_rows_old(year) if year in OLD_SRC else _read_rows_2024()
    precincts, cands, parties, totals = {}, {}, {}, {}
    for county, precinct, office, district, name, party, v in rows:
        fld = "%s|%s|%s" % (office, district, name)
        votes = precincts.setdefault((county, precinct), {})
        votes[fld] = votes.get(fld, 0.0) + v
        totals[fld] = totals.get(fld, 0) + v
        parties[fld] = party
        lst = cands.setdefault((office, district), [])
        if fld not in [c[0] for c in lst]:
            lst.append((fld, name, party))
    for lst in cands.values():
        lst[:] = [c for c in lst if totals.get(c[0], 0) > 0]
    return precincts, cands


# ============================================================================
# Standard-format layer
# ============================================================================
def party3(p):
    p = (p or "").upper()
    return "OTH" if p in ("OTHER", "") else p[:3]


class Registry:
    """Hands out the candidate ids (GOVREP01) and keeps the candidate table."""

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
                             "countyfp": ["30" + FIPS_OF[c] if c in FIPS_OF else "" for c in counties], "totreg": 0.0},
                            geometry=list(geoms), crs="EPSG:4326")


def shapes_base():
    """The 2026 precinct map (the app's precinct layer): (frame lon/lat, {(COUNTY, precinct key): row}). A key that appears on several
    shapes gets its votes on the first one."""
    gdf = gpd.read_file("zip://%s!%s" % (BASE_ZIP, BASE_SHP)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_canonical_county(c) for c in gdf["COUNTY"]]
    names = [_clean(p) for p in gdf["SOSPRECINC"]]
    ids = _unique(["%s %s" % (c, n) for c, n in zip(county, names)])
    index = {}
    for i, (c, n) in enumerate(zip(county, names)):
        k = _county_key(c)
        index.setdefault((k, _precinct_key(k, n)), i)
    return _shapes_frame(ids, names, county, gdf.geometry.values), index


def _rdh_shapes():
    """The RDH 2024 precinct map: (frame lon/lat, {(COUNTY, PRECINCT): row})."""
    gdf = gpd.read_file("zip://%s!%s" % (ZIP_PATH, RDH_SHP)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf = gdf[[_clean(c) not in ("", "0") for c in gdf["County"]]].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_canonical_county(c) for c in gdf["County"]]
    names = [_clean(p) for p in gdf["Precinct"]]
    index = {}
    for i, (c, n) in enumerate(zip(county, names)):
        index.setdefault((_county_key(c), _norm_id(n)), i)
    return _shapes_frame(_unique(gdf["UNIQUE_ID"].astype(str)), names, county, gdf.geometry.values), index


def _old_shapes(year):
    """The own precinct map of a 2016-2022 election: (frame lon/lat, {(COUNTY, precinct key): row})."""
    cfg = OLD_SRC[year]
    gdf = gpd.read_file("zip://%s!%s" % (cfg["zip"], cfg["shp"])).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf = gdf[[_clean(c) not in ("", "0") for c in gdf[cfg["county"]]]].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_canonical_county(c) for c in gdf[cfg["county"]]]
    names = [_clean(p) for p in gdf[cfg["name"]]]
    index = {}
    for i, (c, p) in enumerate(zip(county, gdf[cfg["key"]])):
        k = _county_key(c)
        if _clean(p):
            index.setdefault((k, _old_precinct(k, p)), i)
    ids = _unique(gdf[cfg["id"]].astype(str)) if cfg["id"] else _unique(["%s %s" % (c, n) for c, n in zip(county, names)])
    return _shapes_frame(ids, names, county, gdf.geometry.values), index


def read_year(year):
    """(sets, candidate frame, reference county totals) of one election. Each set is {"name", "shapes" (lon/lat), "votes", "direct"}:
    `direct` sets are on the 2026 precincts themselves (their votes are copied to the 2026 map); the others are allocated."""
    t0 = time.time()
    precincts, cands = _read_official(year)
    reg = Registry()
    cid_of = {}
    order = lambda c: (c[2] != "DEM", c[2] != "REP", c[1])
    for (office, district), lst in sorted(cands.items()):
        contest, dist = OFFICE_CONTEST[office], ("%02d" % int(district) if district else "")
        for fld, name, party in sorted(lst, key=order):
            cid_of[fld] = (contest, dist, reg.cid(contest, dist, name, party))
    rows = [(_canonical_county(k[0]), cid_of[f][0], cid_of[f][2], v) for k, vs in precincts.items() for f, v in vs.items() if f in cid_of]
    ref = pd.DataFrame(rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()

    def long(pairs, ids):
        rows = [(ids[i], cid_of[f][0], cid_of[f][1], cid_of[f][2], v) for i, votes in pairs for f, v in votes.items() if v and f in cid_of]
        out = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
        return out.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()

    frame, index = shapes_base() if year == BASE_YEAR else _old_shapes(year) if year in OLD_SRC else _rdh_shapes()
    ids = frame["prec_id"].to_numpy()
    pairs, lost, lost_by = [], 0.0, {}
    for key, votes in precincts.items():
        i = index.get(key)
        if i is None:
            t = sum(votes.values())
            lost += t
            lost_by[key[0]] = lost_by.get(key[0], 0.0) + t
        else:
            pairs.append((i, votes))
    worst = ", ".join("%s %s" % (c, f"{v:,.0f}") for c, v in sorted(lost_by.items(), key=lambda x: -x[1])[:6])
    sets = [{"name": "", "shapes": frame, "votes": long(pairs, ids), "direct": year == BASE_YEAR}]
    placed = sets[0]["votes"]["votes"].sum()
    say(f"{year}: {len(precincts):,} results precincts, {len(frame):,} shapes; {placed:,.0f} votes placed, {lost:,.0f} (all races) "
        f"with no matching shape" + (f" (most in {worst})" if worst else "") + f" in {time.time() - t0:.0f}s")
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
    common.fd_write_report(OUT_DIR, YEARS, "Montana")
    common.fd_ensure_demographics("MontanaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
