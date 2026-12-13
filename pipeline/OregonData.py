"""OregonData: turns Oregon's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python OregonData.py                     every year
    python OregonData.py 2024 2022           only those years (2024 first if the 2024 map has never been written)
    python OregonData.py --county=Lane --county="Hood River"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Oregon/... (or Election Info/Oregon/... until the files are moved there)
Writes  Election Info/Formatted Data/Oregon/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's statewide-race precinct map, lon/lat (EPSG:4326): prec_id, prec_name,
                                                     county, countyfp, totreg. 2024 also has precincts_cong / _sldu / _sldl.shp: the
                                                     separate maps the Redistricting Data Hub publishes for the district races
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts (and _precincts_cong/_sldu/_sldl.csv)
            <County>_precincts_2024map.csv           the same votes moved onto the 2024 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, ATG, SOS, TRS (treasurer), CNG (U.S. House), SEN (State Senate), HSE (State House); district is two digits.
Candidate ID = contest + party code + number (CNGDEM01); only unique together with contest and district.

Where the votes come from (the same sources the old oregon.py used):
  2024        Redistricting Data Hub zip: four precinct shapefiles (statewide races, congressional, State Senate, State House).
  2016-2020   VEST precinct shapes with the statewide races (candidates named by matching totals to OpenElections); the U.S. House and
              legislative races come from the cleaned OpenElections precinct file, matched to the VEST shapes by their statewide votes.
  2022        no statewide map exists: OpenElections results are placed on the 2024 precinct shapes by precinct ID (Multnomah and
              Clackamas use their own 2022 maps).
The cleaned OpenElections files are made from the raw ones by oregon_openelections_clean.py (run that first if they change).
Votes are moved between maps the way the app always did: in proportion to the voting-age population living in each overlap."""
import csv
import glob
import json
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

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
_RAW_CANDIDATES = [os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Oregon"), os.path.join(CIVITAS_DIR, "Election Info", "Oregon")]
RAW_DIR = next((p for p in _RAW_CANDIDATES if os.path.exists(os.path.join(p, "or_2024_gen_prec.zip"))), _RAW_CANDIDATES[0])
ELECTION_DIR = RAW_DIR   # (the pasted-in code below calls it that)
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Oregon")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Oregon")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_41_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_41_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "or_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block (made by the first build)
DROP_BGS = ("410199900000", "410119901010", "410079900000")   # offshore water-only block groups
ZIP_PATH = os.path.join(RAW_DIR, "or_2024_gen_prec.zip")
YEARS = ["2024", "2022", "2020", "2018", "2016"]
ALL_FOLDER = "or_2024_gen_all_prec"
RDH_SETS = {   # the district-race shapefiles of the 2024 zip
    "cong": {"folder": "or_2024_gen_cong_prec", "dist_col": "CONG_DIST", "prefix": "GCON", "contest": "CNG"},
    "sldu": {"folder": "or_2024_gen_sldu_prec", "dist_col": "SLDU_DIST", "prefix": "GSU", "contest": "SEN"},
    "sldl": {"folder": "or_2024_gen_sldl_prec", "dist_col": "SLDL_DIST", "prefix": "GSL", "contest": "HSE"},
}
COUNTIES = {
    "001": "Baker", "003": "Benton", "005": "Clackamas", "007": "Clatsop", "009": "Columbia", "011": "Coos", "013": "Crook",
    "015": "Curry", "017": "Deschutes", "019": "Douglas", "021": "Gilliam", "023": "Grant", "025": "Harney", "027": "Hood River",
    "029": "Jackson", "031": "Jefferson", "033": "Josephine", "035": "Klamath", "037": "Lake", "039": "Lane", "041": "Lincoln",
    "043": "Linn", "045": "Malheur", "047": "Marion", "049": "Morrow", "051": "Multnomah", "053": "Polk", "055": "Sherman",
    "057": "Tillamook", "059": "Umatilla", "061": "Union", "063": "Wallowa", "065": "Wasco", "067": "Washington", "069": "Wheeler",
    "071": "Yamhill",
}
CODE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "ATG": "ATG", "SOS": "SOS", "TRE": "TRS"}   # RDH/VEST office code -> contest
OFFICE_CONTEST = {"President": "PRS", "U.S. Senate": "USS", "Governor": "GOV", "Attorney General": "ATG", "Secretary of State": "SOS",
                  "State Treasurer": "TRS", "U.S. House": "CNG", "State Senate": "SEN", "State House": "HSE"}   # OpenElections office -> contest
CHECK_CONTESTS = ("PRS", "USS", "GOV", "ATG", "SOS", "TRS")
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "CON": "Constitution", "PGP": "Pacific Green", "LBT": "Libertarian",
              "PRO": "Progressive", "WTP": "We the People", "IND": "Independent", "WFP": "Working Families", "GRN": "Green",
              "NAV": "Nonaffiliated", "IPO": "Independent Party", "OTH": "Other"}


def say(msg):
    print(msg, flush=True)


def party3(p):
    return "OTH" if p == "OTHER" or p not in PARTY_FULL else p


# ---- code carried over from the old oregon.py: the party tables, the VEST/OpenElections readers and the 2022 precinct matching ----

_PARTY_NAMES = {"DEM": "Democratic", "REP": "Republican", "CON": "Constitution", "PGP": "Pacific Green", "LBT": "Libertarian",
                "PRO": "Progressive", "WTP": "We the People", "IND": "Independent", "WFP": "Working Families",
                "GRN": "Green", "NAV": "Nonaffiliated", "IPO": "Independent Party", "OTHER": "other"}
_PARTY_LETTERS = {"DEM": "D", "REP": "R", "CON": "C", "PGP": "G", "LBT": "L", "PRO": "P", "WTP": "W", "IND": "I", "WFP": "F",
                  "GRN": "G", "NAV": "N", "IPO": "I", "OTHER": "O"}

_VEST_OFFICES = {   # office code -> (race key, label, "more" group, blurb title, OpenElections office name)
    "PRE": ("president", "President", None, "President of the United States", "President"),
    "USS": ("senate", "U.S. Senate", None, "U.S. Senate, Oregon", "U.S. Senate"),
    "GOV": ("governor", "Governor", None, "Governor of Oregon", "Governor"),
    "ATG": ("attorney-general", "Attorney General", "statewide", "Oregon Attorney General", "Attorney General"),
    "SOS": ("secretary-of-state", "Secretary of State", "statewide", "Oregon Secretary of State", "Secretary of State"),
    "TRE": ("treasurer", "Treasurer", "statewide", "Oregon Treasurer", "State Treasurer"),
}

# 2022 has no precinct map of its own. Provisional: its results are placed on the 2024 precinct shapes, county by county, for the
# counties whose 2022 precinct IDs and precinct count match the 2024 map exactly (checked by hand). Add a county to OE22_COUNTIES
# once its IDs have been checked against the 2024 shapes; every other county is left blank on the 2022 map.
OE22_COUNTIES = ("Baker", "Benton", "Clackamas", "Clatsop", "Columbia", "Coos", "Crook", "Curry", "Deschutes", "Douglas", "Gilliam", "Grant", "Harney",
                 "Hood River", "Jackson", "Jefferson", "Josephine", "Klamath", "Lake", "Lane", "Lincoln", "Linn", "Malheur", "Marion",
                 "Morrow", "Multnomah", "Polk", "Sherman", "Tillamook", "Umatilla", "Union", "Wallowa", "Wasco", "Washington", "Wheeler",
                 "Yamhill")   # all 36 counties (Clackamas, whose precincts were renumbered or redrawn after 2022, uses its own 2022 map)
# A 2022 precinct that is not on the 2024 map, counted with the 2024 precinct that now covers its area:
# Washington County's precinct 323 (19 votes, a sliver precinct of about 1.5 acres) lies entirely inside precinct 395.
OE22_KEY_ALIASES = {("Washington", "323"): "395",
                    ("Morrow", "PRECINCT5"): "HEPPNERHARDMAN"}   # Morrow's "Precinct 5" is the Heppner/Hardman precinct
# 2024 precincts that were split out of a 2022 precinct since: the 2024 shape is joined to the one it came from, so the 2022
# precinct's votes cover the whole of its old area. Linn's precinct 85 lies entirely inside the old precinct 63.
OE22_SHAPE_MERGES = {("Linn", "85"): "63",
                     # Clackamas's 2022 map has Tualatin precinct 252 (1.9 km2) next to a sliver 251 (0.08 km2); the results list only 251
                     # (1,737 votes, about what 2024 shows over both areas), so 251's votes cover both
                     ("Clackamas", "252"): "251"}
# Counties that published their own 2022 precinct map: that map is used for the county's 2022 results instead of the 2024 shapes.
# county -> (zip in Election Info/Oregon, shapefile inside it, column holding the precinct ID; split pieces share one ID and are merged).
OE22_COUNTY_SHAPES = {
    "Multnomah": ("Precinct Shape Files - Multnomah County.zip", "Multnomah_Elections_Precinct_Split_2022.shp", "Precinct"),
    "Clackamas": ("re2022precinctmap.zip", "VoterPrecincts2022.shp", "PREC"),   # the county's 2022 voter precincts (copy the zip into Election Info/Oregon)
}

VEST_YEARS = {
    "2022": {"prefix": "G22", "date": "Nov. 8, 2022", "columns": [], "provisional": True, "counties": OE22_COUNTIES},
    "2020": {"prefix": "G20", "date": "Nov. 3, 2020", "columns": [
        "G20PREDBID", "G20PRERTRU", "G20PRELJOR", "G20PREGHAW", "G20PREPHUN", "G20PREOWRI",
        "G20USSDMER", "G20USSRPER", "G20USSLDYE", "G20USSGTAH", "G20USSOWRI",
        "G20ATGDROS", "G20ATGRCRO", "G20ATGLHED", "G20ATGOWRI",
        "G20SOSDFAG", "G20SOSRTHA", "G20SOSLMAR", "G20SOSGPAR", "G20SOSOWRI",
        "G20TREDREA", "G20TRERGUD", "G20TREIHEN", "G20TRECMAR", "G20TREOWRI"]},
    "2018": {"prefix": "G18", "date": "Nov. 6, 2018", "columns": [
        "G18GOVDBRO", "G18GOVRBUE", "G18GOVISTA", "G18GOVLCHE", "G18GOVCAUE", "G18GOVPHEN", "G18GOVOWRI"]},
    "2016": {"prefix": "G16", "date": "Nov. 8, 2016", "columns": [
        "G16PREDCLI", "G16PRERTRU", "G16PRELJOH", "G16PREGSTE", "G16PREOWRI",
        "G16USSDWYD", "G16USSRCAL", "G16USSLLIN", "G16USSGNAV", "G16USSWLEW", "G16USSIREY", "G16USSOWRI",
        "G16GOVDBRO", "G16GOVRPIE", "G16GOVLFOS", "G16GOVCAUE", "G16GOVITHO", "G16GOVOWRI",
        "G16ATGDROS", "G16ATGRCRO", "G16ATGLHED", "G16ATGOWRI",
        "G16SOSDAVA", "G16SOSRRIC", "G16SOSLDUR", "G16SOSGZUN", "G16SOSCMAR", "G16SOSIWEL", "G16SOSOWRI",
        "G16TREDREA", "G16TRERDUG", "G16TREPHEN", "G16TREITEL", "G16TREOWRI"]},
}
for _y, _cfg in VEST_YEARS.items():
    _cfg["zip"] = os.path.join(ELECTION_DIR, "or_%s.zip" % _y)
    _cfg["shp"] = "or_%s.shp" % _y
    _cfg["oe_csv"] = os.path.join(ELECTION_DIR, "OpenElections", "or_%s_gen_prec_clean.csv" % _y)
    _cfg["set"] = "or" + _y
VEST_YEARS["2022"]["zip"] = ZIP_PATH   # the 2024 shapes
_VEST_PARTY_LETTER = {"D": "DEM", "R": "REP", "L": "LBT", "G": "PGP", "P": "PRO", "C": "CON", "I": "IND", "W": "WFP", "O": "OTHER"}
_OE_SPECIAL = {"Over Votes", "Under Votes"}
_VEST = {}   # year -> {"rows", "cands", "colmap"}, filled by _vest_prepare

def _oe_party(p):
    return p if p in _PARTY_LETTERS and p != "OTHER" else "OTHER"


def _vest_state(year):
    """The OpenElections rows, the district-race candidates and the VEST column -> candidate map of one year (cached).
    Empty if its files are missing."""
    if year in _VEST:
        return _VEST[year]
    cfg = VEST_YEARS[year]
    st = {"rows": [], "cands": {}, "colmap": {}}
    _VEST[year] = st
    if not (os.path.exists(cfg["zip"]) and os.path.exists(cfg["oe_csv"])):
        return st
    with open(cfg["oe_csv"], encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if cfg.get("counties") and r["county"] not in cfg["counties"]:
                continue
            if r["candidate"] not in _OE_SPECIAL and r["candidate"] != "Total":   # (a few 2016 races carry a "Total" row)
                st["rows"].append((r["county"], r["precinct"], r["office"], r["district"], r["party"], r["candidate"], int(r["votes"])))
    totals, parties = {}, {}   # (office, district, candidate) -> votes / {party: votes}
    for county, precinct, office, district, party, cand, v in st["rows"]:
        k = (office, district, cand)
        totals[k] = totals.get(k, 0) + v
        parties.setdefault(k, {}).setdefault(party, 0)
        parties[k][party] += v
    for (office, district, cand), by_party in sorted(parties.items()):
        if office in ("U.S. House", "State House", "State Senate"):
            party = max(by_party, key=by_party.get)
            st["cands"].setdefault((office, district), []).append(("%s|%s|%s" % (office, district, cand), cand, _oe_party(party)))
    if cfg.get("provisional"):   # no VEST file: the statewide candidates come from the OpenElections rows too
        for (office, district, cand), by_party in sorted(parties.items()):
            code = {"Governor": "GOV", "U.S. Senate": "USS"}.get(office)
            if code and district == "":
                party = _oe_party(max(by_party, key=by_party.get))
                st["colmap"]["%s||%s" % (office, cand)] = (code, cand, party)
        return st
    # the VEST columns hold the statewide candidates by a code only: match each to an OpenElections candidate by its state total
    try:
        try:
            attrs = gpd.read_file("zip://%s!%s" % (cfg["zip"], cfg["shp"]), ignore_geometry=True)
        except TypeError:
            attrs = gpd.read_file("zip://%s!%s" % (cfg["zip"], cfg["shp"]))
    except Exception as err:
        print(f"oregon {year}: could not read the VEST file ({err!r})")
        return st
    for col in cfg["columns"]:
        code, letter = col[3:6], col[6]
        office = _VEST_OFFICES[code][4]
        party = _VEST_PARTY_LETTER.get(letter, "OTHER")
        if col.endswith("OWRI"):
            st["colmap"][col] = (code, "Write-ins", "OTHER")
            continue
        total = float(attrs[col].astype(float).sum())
        pool = [(c, t) for (o, d, c), t in totals.items() if o == office and d == ""]
        same = [c for c, t in pool if t == total]
        pre = [c for c, t in pool if c.split()[-1].upper().startswith(col[7:10]) or col[7:10] in c.upper()]
        near = sorted(pool, key=lambda ct: abs(ct[1] - total))
        if len(same) == 1:
            name = same[0]
        elif same and [c for c in same if c in pre]:
            name = [c for c in same if c in pre][0]
        elif pre and abs(dict(pool)[pre[0]] - total) <= 0.02 * max(total, 1):
            name = pre[0]
        elif near and abs(near[0][1] - total) <= 0.005 * max(total, 1):
            name = near[0][0]
        else:
            name = col[7:10].title()
            print(f"oregon {year}: could not match {col} (total {total:,.0f}) to an OpenElections candidate")
        if letter not in ("D", "R"):
            by = parties.get((office, "", name))
            party = _oe_party(max(by, key=by.get)) if by else party
        st["colmap"][col] = (code, name, party)
    return st


def _norm_precinct(s):
    return re.sub(r"\W+", "", str(s)).lstrip("0").upper()


def _match_vest(year, gdf, vals):
    """Match the OpenElections precincts of one year to the VEST shapes by their statewide vote counts. Returns
    (resolve, report): resolve(county, oe_precinct) -> shape index or None."""
    st = _vest_state(year)
    keycols = [c for c in VEST_YEARS[year]["columns"] if not c.endswith("OWRI")]
    # each OpenElections precinct's statewide votes, in the order of keycols
    # a precinct split by district is listed as "581 - 1", "581 - 2" while the shape is the whole precinct "581": add the parts up
    names_by_county = {}
    for county, precinct, *_ in st["rows"]:
        names_by_county.setdefault(county, set()).add(precinct)
    canon = {}
    for county, ps in names_by_county.items():
        groups = {}
        for p in ps:
            groups.setdefault(re.sub(r"\s*-\s*\d+$", "", p), []).append(p)
        for base, parts in groups.items():
            if len(parts) > 1 and base not in ps:
                for p in parts:
                    canon[(county, p)] = base
    by_prec = {}
    for county, precinct, office, district, party, cand, v in st["rows"]:
        if district == "":
            precinct = canon.get((county, precinct), precinct)
            by_prec.setdefault((county, precinct), {})[(office, cand)] = by_prec.get((county, precinct), {}).get((office, cand), 0) + v
    want = []
    for c in keycols:
        code, name, _ = st["colmap"][c]
        want.append((_VEST_OFFICES[code][4], name))
    oe_key = {}
    for (county, precinct), d in by_prec.items():
        if any(k[0] in {w[0] for w in want} for k in d):
            oe_key.setdefault((county, tuple(int(d.get(w, 0)) for w in want)), []).append(precinct)
    shape_key = {}
    counties = gdf["COUNTY"].astype(str).str.title().to_numpy()
    mat = np.column_stack([vals[c] for c in keycols]).astype(int)
    for i in range(len(gdf)):
        shape_key.setdefault((counties[i], tuple(mat[i])), []).append(i)
    names = [(_norm_precinct(a), _norm_precinct(b)) for a, b in zip(gdf["PRECINCT"], gdf["NAME"])]
    match, ambiguous, shapes_left, oe_left = {}, 0, [], []
    for k in set(shape_key) | set(oe_key):
        sh, oe = list(shape_key.get(k, [])), sorted(oe_key.get(k, []))
        if len(sh) > 1 and len(oe) > 1:
            ambiguous += 1
        for p in list(oe):   # a precinct whose name equals a shape's number or name goes to that shape
            hit = [i for i in sh if _norm_precinct(p) in names[i]]
            if hit:
                match[(k[0], p)] = hit[0]
                sh.remove(hit[0])
                oe.remove(p)
        for p, i in zip(oe, sorted(sh)):
            match[(k[0], p)] = i
        sh, oe = sorted(sh)[len(oe):] if len(sh) > len(oe) else [], oe[len(sh):] if len(oe) > len(sh) else []
        shapes_left += sh
        oe_left += [(k[0], p) for p in oe]
    oe_names = {}
    for (county, precinct) in by_prec:
        oe_names.setdefault(county, set()).add(precinct)
    norm = {}
    for county, ps in oe_names.items():
        for p in ps:
            norm.setdefault((county, _norm_precinct(p)), []).append(p)

    def resolve(county, precinct):
        precinct = canon.get((county, precinct), precinct)
        if (county, precinct) in match:
            return match[(county, precinct)]
        # a district office may spell the precinct differently ("Union 0001" for "Union 0001 La Grande")
        alias = [p for p in oe_names.get(county, ()) if p.startswith(precinct + " ")]
        if len(alias) == 1 and (county, alias[0]) in match:
            return match[(county, alias[0])]
        alt = norm.get((county, _norm_precinct(precinct)), [])
        if len(alt) == 1 and (county, alt[0]) in match:
            return match[(county, alt[0])]
        return None
    return resolve, {"matched": len(match), "shapes": len(gdf), "oe_precincts": len(by_prec), "ambiguous_groups": ambiguous,
                     "shapes_left": shapes_left, "oe_left": oe_left}


OE22_TRAILING_NUMBER = ("Baker",)   # counties whose precinct names end with the precinct number in both years


# Counties whose precincts are matched by their full names, not by a number: the names are the same in both years but the
# number rule would merge them (Harney "Pct. 21/25/26", Klamath "29A"/"41A", Tillamook "TILLAMOOK #1" to "#6", Malheur's four
# "Ontario" precincts) or the two years write the names differently (Lake "Christmas Valley" / "CHRISTMAS VALLEY P-13",
# Morrow "Precinct 1 - Boardman" / "BOARDMAN", Malheur "1 - Ontario 1" / "Ontario 1").
OE22_NAME_COUNTIES = ("Harney", "Klamath", "Lake", "Malheur", "Morrow", "Tillamook")


def _oe22_name_key(s):
    s = str(s).strip().upper()
    s = re.sub(r"^(?:PRECINCT|PCT\.?)?\s*\d+\s*-\s*", "", s)   # "Precinct 1 - Boardman", "10- City of Adrian"
    s = re.sub(r"\s+P-\d+$", "", s)                             # Lake's "... P-13"
    return re.sub(r"[^A-Z0-9]", "", s)


def _oe22_key(s, county=None):
    """A precinct ID reduced to what the 2022 results and the 2024 shapes share: the number ("Precinct 413", "0413" and
    "413 - 2" are all 413), or the letters of a name."""
    if county in OE22_NAME_COUNTIES:
        return _oe22_name_key(s)
    s = str(s).strip().upper()
    s = re.sub(r"\s*-\s*\d+$", "", s)
    s = re.sub(r"\bP-?\d+$", "", s).strip()
    m = re.match(r"^(?:PRECINCT|PCT)?\s*[A-Z]{0,3}\s*0*(\d+)\b", s)
    if m:
        return m.group(1)
    tail = re.search(r"(\d+)$", s)   # a name that ends with its precinct number ("Baker 1", "Durkee 14")
    if tail and county in OE22_TRAILING_NUMBER:
        return tail.group(1).lstrip("0") or "0"
    return re.sub(r"[^A-Z]", "", re.sub(r"^\d+\s*-?\s*|\s+\d+$|^PRECINCT\s*\d+\s*-?\s*", "", s))


_PARTY_LETTERS["PCG"] = "G"   # 2016's OpenElections files write Pacific Green as PCG


# ============================================================================
# Candidates: ids of the form contest + party + number
# ============================================================================
class Registry:
    """Hands out the candidate ids (CNGDEM01) and keeps the candidate table."""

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


def _unique(ids, extra):
    """Make a list of unit ids unique: a repeated id gets its district (`extra`) appended, then a counter."""
    ids = pd.Series(list(ids), dtype=str).reset_index(drop=True)
    dup = ids.duplicated(keep=False)
    if dup.any():
        ids = ids.where(~dup, ids + "-" + pd.Series(list(extra), dtype=str).reset_index(drop=True))
    n = ids.groupby(ids).cumcount()
    return ids.where(n == 0, ids + "#" + n.astype(str)).to_numpy()


def _district(d):
    d = str(d).strip()
    return "%02d" % int(d) if d.isdigit() else d


def _countyfp(name):
    code = next((k for k, v in COUNTIES.items() if v == name), "")
    return "41" + code if code else ""


def _shapes_frame(ids, names, counties, geoms):
    return gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": counties, "countyfp": [_countyfp(c) for c in counties],
                             "totreg": 0.0}, geometry=geoms, crs="EPSG:4326")


def _clean_geoms(gdf):
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    return gdf


# ============================================================================
# 2024: the Redistricting Data Hub file
# ============================================================================
def _shp_uri(folder):
    return "zip://%s!%s/%s.shp" % (ZIP_PATH, folder, folder)


def readme_fields():
    """[(field, candidate name, party)] for every vote column, from the README table in the RDH zip
    (a line looks like `GCON01DBON  U.S. House-1-:-Suzanne Bonamici-:-DEM`)."""
    with zipfile.ZipFile(ZIP_PATH) as z:
        text = z.read("README.txt").decode("utf-8", "replace")
    out = []
    for line in text.splitlines():
        m = re.match(r"^(G\w+)\s+(.+?)-:-(.+?)-:-(\w+)\s*$", line)
        if m:
            out.append((m.group(1), m.group(3).strip(), m.group(4)))
    return out


def _vote_frame(units, cols, X):
    """X: units x cols matrix of votes -> long frame of unit, contest, district, cid, votes (zeros left out)."""
    r, c = np.nonzero(X)
    out = pd.DataFrame({"unit": units[r], "contest": [cols[i][1] for i in c], "district": [cols[i][2] for i in c],
                        "cid": [cols[i][4] for i in c], "votes": X[r, c]})
    return out.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()


def read_2024():
    """The four 2024 precinct files. Returns (sets, candidates): each set is {"name", "shapes" (lon/lat), "votes"}; the first set
    (name "") is the statewide-race file, the app's precinct map."""
    t0 = time.time()
    fields = readme_fields()
    reg = Registry()
    sets = []
    specs = [("", ALL_FOLDER, None, None, None)] + [(k, c["folder"], c["dist_col"], c["prefix"], c["contest"]) for k, c in RDH_SETS.items()]
    for name, folder, dist_col, prefix, contest in specs:
        gdf = _clean_geoms(gpd.read_file(_shp_uri(folder)).to_crs("EPSG:4326"))
        cols = []   # (field, contest, district, candidate name, party)
        for field, cname, party in sorted(fields):
            if field not in gdf.columns:
                continue
            if not name and field.startswith("G24") and field[3:6] in CODE_CONTEST:
                cols.append([field, CODE_CONTEST[field[3:6]], "", cname, party])
            elif prefix:
                m = re.match(r"^%s(\d\d)" % prefix, field)
                if m:
                    cols.append([field, contest, m.group(1), cname, party])
        for col in cols:
            col.append(reg.cid(col[1], col[2], col[3], col[4]))   # -> col[4] is replaced below by the id
            col[4] = col.pop()
        fp = gdf["COUNTYFP"].astype(str).str[-3:]
        county = fp.map(COUNTIES).fillna(gdf["County"].astype(str)).to_numpy()
        ids = _unique(gdf["UNIQUE_ID"].astype(str), gdf[dist_col].astype(str) if dist_col else [""] * len(gdf))
        X = np.zeros((len(gdf), len(cols)))
        for j, (field, _, district, _, _) in enumerate(cols):
            arr = pd.to_numeric(gdf[field], errors="coerce").fillna(0.0).to_numpy(dtype=float)
            if district:
                arr = arr * (gdf[dist_col].astype(str).str.strip().to_numpy() == district)
            X[:, j] = arr
        votes = _vote_frame(ids, cols, X)
        shapes = _shapes_frame(ids, gdf["Precinct"].astype(str).to_numpy(), county, gdf.geometry.values)
        sets.append({"name": name, "shapes": shapes, "votes": votes})
        say(f"2024 {name or 'statewide'}: {len(gdf):,} precincts, {len(cols)} candidate columns, {votes['votes'].sum():,.0f} votes")
    say(f"2024 read in {time.time() - t0:.0f}s")
    return sets, reg.frame()


# ============================================================================
# 2016-2020: VEST precinct shapes + OpenElections district races
# ============================================================================
def _accumulate(pieces, ids):
    v = pd.concat(pieces, ignore_index=True)
    v = v.groupby(["row", "contest", "district", "cid"], as_index=False)["votes"].sum()
    v["unit"] = ids[v["row"].to_numpy()]
    return v[["unit", "contest", "district", "cid", "votes"]]


def read_vest(year):
    cfg = VEST_YEARS[year]
    st = _vest_state(year)
    if not st["rows"] or not st["colmap"]:
        raise SystemExit(f"{year}: the VEST file {cfg['zip']} or the cleaned OpenElections file {cfg['oe_csv']} is missing")
    gdf = gpd.read_file("zip://%s!%s" % (cfg["zip"], cfg["shp"]))
    gdf = _clean_geoms(gdf)
    vals = {c: pd.to_numeric(gdf[c], errors="coerce").fillna(0.0).to_numpy(dtype=float) for c in cfg["columns"]}
    resolve, rep = _match_vest(year, gdf, vals)
    say(f"{year}: {rep['matched']} of {rep['oe_precincts']} OpenElections precincts matched to {rep['shapes']} shapes "
        f"({len(rep['shapes_left'])} shapes and {len(rep['oe_left'])} OpenElections precincts left over, "
        f"{rep['ambiguous_groups']} groups of identical precincts paired by name or order)")
    reg = Registry()
    pieces = []
    for col in cfg["columns"]:
        code, name, party = st["colmap"][col]
        cid = reg.cid(CODE_CONTEST[code], "", name, party)
        nz = np.nonzero(vals[col])[0]
        pieces.append(pd.DataFrame({"row": nz, "contest": CODE_CONTEST[code], "district": "", "cid": cid, "votes": vals[col][nz]}))
    dparty = {(o, d, c): p for (o, d), lst in st["cands"].items() for _, c, p in lst}
    placed, lost = {}, {}
    rows = []
    for county, precinct, office, district, party, cand, v in st["rows"]:
        if office not in ("U.S. House", "State House", "State Senate"):
            continue
        i = resolve(county, precinct)
        bucket = lost if i is None else placed
        bucket[office] = bucket.get(office, 0) + v
        if i is not None:
            contest = OFFICE_CONTEST[office]
            d = _district(district)
            rows.append((i, contest, d, reg.cid(contest, d, cand, dparty.get((office, district, cand), "OTHER")), v))
    if rows:
        pieces.append(pd.DataFrame(rows, columns=["row", "contest", "district", "cid", "votes"]))
    for office in sorted(set(placed) | set(lost)):
        say(f"  {office}: {placed.get(office, 0):,} votes placed on shapes, {lost.get(office, 0):,} with no matching shape")
    for k in rep["shapes_left"][:10]:
        say(f"  no OpenElections precinct for shape {gdf['COUNTY'][k]} {gdf['PRECINCT'][k]} {gdf['NAME'][k]}")
    county = gdf["COUNTY"].astype(str).str.title().to_numpy()
    ids = _unique([f"{c} {p}" for c, p in zip(county, gdf["PRECINCT"].astype(str))], gdf["NAME"].astype(str))
    shapes = _shapes_frame(ids, gdf["NAME"].astype(str).to_numpy(), county, gdf.to_crs("EPSG:4326").geometry.values)
    return [{"name": "", "shapes": shapes, "votes": _accumulate(pieces, ids)}], reg.frame()


# ============================================================================
# 2022: OpenElections results placed on the 2024 precinct shapes by precinct ID
# ============================================================================
def read_oe22(year):
    cfg = VEST_YEARS[year]
    st = _vest_state(year)
    if not st["rows"]:
        raise SystemExit(f"{year}: the cleaned OpenElections file {cfg['oe_csv']} is missing")
    gdf = gpd.read_file(_shp_uri(ALL_FOLDER))
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty & gdf["County"].isin(cfg["counties"])
              & ~gdf["County"].isin(OE22_COUNTY_SHAPES)].reset_index(drop=True).to_crs(EQUAL_AREA_CRS)
    gdf["geometry"] = gdf.geometry.make_valid().buffer(0)
    gdf["k"] = [_oe22_key(p, c) for p, c in zip(gdf["Precinct"], gdf["County"])]
    gdf["k"] = [OE22_SHAPE_MERGES.get((c, k), k) for c, k in zip(gdf["County"], gdf["k"])]
    parts = [gdf[["County", "k", "geometry"]]]
    for county, (zname, shp, idcol) in OE22_COUNTY_SHAPES.items():   # the counties' own 2022 maps
        if county not in cfg["counties"]:
            continue
        cg = gpd.read_file("zip://%s!%s" % (os.path.join(ELECTION_DIR, zname), shp))
        cg = cg[cg.geometry.notna() & ~cg.geometry.is_empty].reset_index(drop=True).to_crs(EQUAL_AREA_CRS)
        cg["geometry"] = cg.geometry.make_valid().buffer(0)
        cg["County"] = county
        cg["k"] = [_oe22_key(re.sub(r"^\s*[Pp]\s*", "", str(p)), county) for p in cg[idcol]]   # (the county labels precincts "p3101")
        cg["k"] = [OE22_SHAPE_MERGES.get((county, k), k) for k in cg["k"]]
        parts.append(cg[["County", "k", "geometry"]])
        say(f"{year}: {county} uses its own 2022 precinct map ({cg['k'].nunique()} precincts from {len(cg)} pieces)")
    shapes = gpd.GeoDataFrame(pd.concat(parts, ignore_index=True), geometry="geometry", crs=EQUAL_AREA_CRS) \
        .dissolve(by=["County", "k"]).reset_index()
    index = {(c, k): i for i, (c, k) in enumerate(zip(shapes["County"], shapes["k"]))}
    reg = Registry()
    sparty = {key.split("||")[0] + "||" + v[1]: v[2] for key, v in st["colmap"].items()}
    dparty = {(o, d, c): p for (o, d), lst in st["cands"].items() for _, c, p in lst}
    acc, placed, total = {}, 0, 0
    for county, precinct, office, district, party, cand, v in st["rows"]:
        contest = OFFICE_CONTEST.get(office)
        if contest is None:
            continue
        total += v
        k = _oe22_key(precinct, county)
        i = index.get((county, OE22_KEY_ALIASES.get((county, k), k)))
        if i is None:
            continue
        placed += v
        d = _district(district)
        p = sparty.get(f"{office}||{cand}") if district == "" else dparty.get((office, district, cand))
        key = (i, contest, d, reg.cid(contest, d, cand, p or _oe_party(party)))
        acc[key] = acc.get(key, 0) + v
    say(f"{year}: {len(index)} precinct shapes in {len(cfg['counties'])} counties; {placed:,} of {total:,} votes placed "
        f"({total - placed:,} with no matching precinct ID)")
    ids = _unique([f"{c} {k}" for c, k in zip(shapes["County"], shapes["k"])], [""] * len(shapes))
    votes = pd.DataFrame([(ids[i], c, d, cid, v) for (i, c, d, cid), v in acc.items()], columns=["unit", "contest", "district", "cid", "votes"])
    ll = shapes.to_crs("EPSG:4326")
    out = _shapes_frame(ids, shapes["k"].astype(str).to_numpy(), shapes["County"].astype(str).to_numpy(), ll.geometry.values)
    return [{"name": "", "shapes": out, "votes": votes}], reg.frame()


def read_year(year):
    if year == "2024":
        return read_2024()
    return read_oe22(year) if VEST_YEARS[year].get("provisional") else read_vest(year)


# ============================================================================
# Writing
# ============================================================================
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


def write_shapes(shapes_ll, folder, name=""):
    shapes_ll = shapes_ll.copy()
    shapes_ll["geometry"] = [_only_polygons(g) for g in shapes_ll.geometry.values]
    path =os.path.join(folder, "precincts%s.shp" % ("_" + name if name else ""))
    shapes_ll[["prec_id", "prec_name", "county", "countyfp", "totreg", "geometry"]].to_file(path, driver="ESRI Shapefile", encoding="utf-8")
    say(f"  wrote {path} ({len(shapes_ll):,} precincts)")


def load_2024_shapes():
    path = os.path.join(OUT_DIR, "2024", "precincts.shp")
    if not os.path.exists(path):
        raise SystemExit("the 2024 precinct map is not there yet: run `python OregonData.py 2024` first (older years are allocated onto it)")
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
    common.fd_clear_old_files(folder, ["precincts", "blockgroups", "precincts_2024map"] + ["precincts_" + k for k in RDH_SETS], counties)
    sets, cands = read_year(year)
    native = pd.concat([s["votes"] for s in sets], ignore_index=True)
    common.fd_contest_totals(native, "reported", ("PRS", "USS", "GOV", "ATG"))
    totals = native.groupby(["contest", "district", "cid"], as_index=False)["votes"].sum()
    cands = cands.merge(totals, on=["contest", "district", "cid"], how="left").fillna({"votes": 0})
    cands["votes"] = cands["votes"].round().astype(int)
    cands = cands.sort_values(["contest", "district", "cid"]).reset_index(drop=True)
    cands.to_csv(os.path.join(folder, "candidates.csv"), index=False,
                 header=["Contest", "District", "Candidate ID", "Candidate", "Party", "Incumbent", "Votes"])

    native_layer = []
    for s in sets:
        write_shapes(s["shapes"].reset_index(drop=True), folder, s["name"])
        suffix = "precincts" + ("_" + s["name"] if s["name"] else "")
        county_of = dict(zip(s["shapes"]["prec_id"], s["shapes"]["county"]))
        native_layer.append(common.fd_write_county_csvs(s["votes"], "Precinct ID", county_of, cands, folder, suffix, counties))

    p24_ll = sets[0]["shapes"].reset_index(drop=True) if year == "2024" else load_2024_shapes()
    p24_geoms = list(p24_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values)
    ids24 = p24_ll["prec_id"].astype(str).to_numpy()
    geoids, bg_county, b_geoms, drop = bg
    map24, bgs = [], []
    for s in sets:
        shapes_m = s["shapes"].reset_index(drop=True).to_crs(EQUAL_AREA_CRS)
        src_ids = shapes_m["prec_id"].to_numpy()
        votes = s["votes"]
        if counties:   # only the chosen counties' precincts need moving (the overlay is the slow part)
            pick = shapes_m["county"].isin(counties).to_numpy()
            shapes_m, src_ids = shapes_m[pick], src_ids[pick]
            votes = votes[votes["unit"].isin(set(src_ids))]
        src_geoms = list(shapes_m.geometry.make_valid().values)
        label = f"{year} {s['name'] or 'statewide'}"
        if year == "2024" and not s["name"]:
            map24.append(votes)   # the statewide file is the 2024 map itself
        else:
            ov = common.fd_overlay_transfer(src_geoms, p24_geoms, f"{label} precincts -> 2024 precincts", points)
            alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
            alloc["unit"] = ids24[alloc["target"].to_numpy()]
            map24.append(alloc[VOTE_COLS])
        ov = common.fd_overlay_transfer(src_geoms, b_geoms, f"{label} precincts -> block groups", points)
        keep = ~drop[ov["tid"]]
        ov = {k: v[keep] for k, v in ov.items()}   # offshore/water block groups take no votes (the weights are renormalized)
        alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
        alloc["unit"] = geoids[alloc["target"].to_numpy()]
        bgs.append(alloc[VOTE_COLS])
    layers = {"precincts": pd.concat(native_layer, ignore_index=True)}
    m24 = pd.concat(map24, ignore_index=True)
    common.fd_contest_totals(m24, "on 2024 precincts", ("PRS", "USS", "GOV", "ATG"))
    layers["map2024"] = common.fd_write_county_csvs(m24, "Precinct ID", dict(zip(ids24, p24_ll["county"])), cands, folder, "precincts_2024map", counties)
    b = pd.concat(bgs, ignore_index=True)
    common.fd_contest_totals(b, "on block groups", ("PRS", "USS", "GOV", "ATG"))
    layers["blockgroups"] = common.fd_write_county_csvs(b, "GEOID", dict(zip(geoids, bg_county)), cands, folder, "blockgroups", counties)
    ref = common.fd_reference_from_csv(os.path.join(RAW_DIR, f"county_totals_{year}.csv"))   # official county totals, if you add the file
    common.fd_validate(year, folder, layers, counties, ref, CHECK_CONTESTS)
    say(f"{year} done in {time.time() - t0:.0f}s")


def main(argv):
    by_lower = {name.lower(): name for name in COUNTIES.values()}
    counties = []
    for a in argv:
        if a.startswith("--county="):
            for name in a.split("=", 1)[1].split(","):
                if name.strip().lower() not in by_lower:
                    raise SystemExit(f"unknown county {name!r}; choose from {sorted(by_lower.values())}")
                counties.append(by_lower[name.strip().lower()])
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
    common.fd_write_report(OUT_DIR, YEARS, "Oregon")
    common.fd_ensure_demographics("OregonMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
