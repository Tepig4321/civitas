"""SouthDakotaData: turns South Dakota's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by
itself whenever the raw files change (it is not part of the build):

    python SouthDakotaData.py                    every year
    python SouthDakotaData.py 2026 2024          only those years
    python SouthDakotaData.py --county=Minnehaha --county="Oglala Lakota"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/South Dakota/<year>/...   the Secretary of State's county workbooks (<County> Results.xlsx) and candidate
                                             list (<year>GeneralCandidateList.csv) of 2016-2024, the Redistricting Data Hub's 2026 results file
                                             (sd_2026_gen_prec_csv.zip), the RDH 2024 precinct shapes (2024/sd_2024_gen_prec.zip, the base
                                             map) and VEST's 2016-2020 precinct maps (<year>/sd_<year>.zip)
Writes  Election Info/Formatted Data/South Dakota/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (0: the maps have no registration)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2024map.csv           the same votes moved onto the 2024 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, SOS, ATG, TRS (treasurer), AUD, SPL (school and public lands), PUC (public utilities), CNG (the one at-large U.S.
House seat; no district), SEN (State Senate), HSE (State House: two members elected at large in every district but 26 and 28, so a
district's candidates are all listed together), HSA and HSB (the State House's subdistricts A and B of districts 26 and 28, one member
each; the district is 26 or 28); district is two digits. Candidate ID = contest + party code + number (GOVREP01); only unique together
with contest and district.

Where the votes come from (the same sources the old south_dakota.py used):
  2026, 2024, 2022  the workbooks (2026: the RDH file) placed on the RDH 2024 shapes by county and precinct name. Counties that renamed or
                    re-drew precincts have their rows re-grouped (_ROW_GROUPS, estimates); absentee and vote-center rows are spread over
                    their county's precincts (_spread_pools). These years are on the 2024 map directly (no allocation).
  2016-2020         the workbooks matched to VEST's precinct map of that year (_crosswalk, _spread_pools), then moved onto the 2024
                    precincts: a precinct that kept its shape is copied, the rest are allocated in proportion to the voting-age
                    population living in each overlap.
The check compares the layers with the whole of each year's workbooks (votes of rows that match no shape included)."""
import csv
import datetime
import io
import json
import math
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
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "South Dakota")
ELECTION_DIR = RAW_DIR   # (the pasted-in code below calls it that)
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "South Dakota")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "South Dakota")
PRESETS_DIR = os.path.join(CIVITAS_DIR, "Presets", "South Dakota")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_46_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_46_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "sd_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()
ZIP_PATH = os.path.join(RAW_DIR, "2024", "sd_2024_gen_prec.zip")   # the RDH 2024 precinct shapes and README
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]
PRESETS = [   # (id, file, label); a preset's id starts with the chamber ("senate", "statehouse"), which groups them in the menu
    ("senate-2023", os.path.join(PRESETS_DIR, "State Senate 2023-.zip"), "State Senate (2023-)"),
    ("senate-2013", os.path.join(PRESETS_DIR, "State Senate 2013-2022.zip"), "State Senate (2013-2022)"),
    ("senate-2007", os.path.join(PRESETS_DIR, "State Senate 2007-2012.zip"), "State Senate (2007-2012)"),
    ("senate-2003", os.path.join(PRESETS_DIR, "State Senate 2003-2006.zip"), "State Senate (2003-2006)"),
    ("statehouse-2023", os.path.join(PRESETS_DIR, "State House 2023-.zip"), "State House (2023-)"),
    ("statehouse-2013", os.path.join(PRESETS_DIR, "State House 2013-2022.zip"), "State House (2013-2022)"),
    ("statehouse-2007", os.path.join(PRESETS_DIR, "State House 2007-2012.zip"), "State House (2007-2012)"),
    ("statehouse-2003", os.path.join(PRESETS_DIR, "State House 2003-2006.zip"), "State House (2003-2006)"),
]


def say(msg):
    print(msg, flush=True)


# ---- code carried over from the old south_dakota.py: workbook readers, row grouping, spreading, VEST matching ----
NAMES_DIR = os.path.join(ELECTION_DIR, "2024")
YEAR_DIRS = {"2026": os.path.join(ELECTION_DIR, "2026"), "2024": NAMES_DIR, "2022": os.path.join(ELECTION_DIR, "2022"), "2020": os.path.join(ELECTION_DIR, "2020"), "2018": os.path.join(ELECTION_DIR, "2018"),
             "2016": os.path.join(ELECTION_DIR, "2016")}   # each election's county workbooks and candidate list
# 2026 is the Redistricting Data Hub's precinct-level results file of the Secretary of State's official results (one CSV, one row per
# precinct, one column per candidate named like G26USSRROU; the README in the zip names each column's contest, candidate and party),
# instead of county workbooks and a candidate list. Its rows are read like the workbooks' (read_workbooks) and placed on the 2024 shapes by
# county and precinct name the same way.
RDH_CSV = {"2026": (os.path.join(ELECTION_DIR, "2026", "sd_2026_gen_prec_csv.zip"), "sd_2026_gen_prec.csv", "README.txt")}   # (zip, results, README)
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _shp_uri(folder):
    return "zip://%s!%s/%s.shp" % (ZIP_PATH, folder, folder)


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


def _votes(text):
    try:
        return float(str(text).replace(",", ""))
    except ValueError:
        return 0.0


def _contest(title):
    """(office code, district) of a county workbook's contest title ("State Representative District 26A"), or None for the
    judges, amendments, county offices and the rest. The districts are "" for a statewide race, "11" or (State House) "26A"."""
    t = _clean(title).lower()
    if t.startswith("presidential electors"):
        return "PRE", ""
    if t.startswith("governor"):   # "Governor and Lieutenant Governor"
        return "GOV", ""
    if t.startswith("attorney general"):
        return "ATG", ""
    if t.startswith("secretary of state"):
        return "SOS", ""
    if t.startswith("state treasurer"):
        return "TRE", ""
    if t.startswith("state auditor"):
        return "AUD", ""
    if t.startswith("commissioner of school and public lands"):
        return "SPL", ""
    if t.startswith("united states senator"):
        return "USS", ""
    if t.startswith("united states representative"):
        return "HAL", ""
    if t.startswith("public utilities commissioner"):
        return "PUC", ""
    m = re.fullmatch(r"(state senator|state representative) district (\d+)([ab]?)", t)
    if m:
        return ("SEN" if m.group(1) == "state senator" else "HSE"), str(int(m.group(2))) + m.group(3).upper()
    return None


def _abbrev(full_name):
    """The three letters the precinct file's columns use for a candidate: the first three letters of the last word of the surname
    ("Uhre-Balk" is UHR, "Kennedy, Jr." is KEN)."""
    return re.sub(r"[^A-Z]", "", _surname(full_name.split(" and ")[0]).upper())[:3]


def _rdh_fields(year):
    """{column: ((office, district), candidate name, party)} of an RDH precinct file's candidate columns (RDH_CSV), from the README's list
    of fields ("GSL001RFOS  State Representative - District 01-:-Nick Fosness-:-Republican"). Contests Civitas does not map (the
    constitutional amendments) are left out; a governor's running mate is dropped, as in the workbooks. Read once."""
    if ("rdh", year) in _WB:
        return _WB[("rdh", year)]
    out = {}
    zpath, _csv_name, readme = RDH_CSV[year]
    with zipfile.ZipFile(zpath) as z:
        text = z.read(readme).decode("utf-8-sig", "replace")
    for line in text.splitlines():
        m = re.match(r"^(G\w{3,12})\s+(.+?)-:-(.+?)-:-(.+?)\s*$", line)
        if not m:
            continue
        col, title, name, party = m.groups()
        race = _contest(re.sub(r"\s+-\s+District", " District", _clean(title)))
        if race is None:
            continue
        name = _clean(name)
        if race[0] in ("PRE", "GOV"):
            name = name.split(" and ")[0]
        out[col] = (race, name, _LIST_PARTIES.get(party.strip()[:3].upper(), "OTHER"))
    _WB[("rdh", year)] = out
    return out


def _read_rdh(year):
    """{(county, precinct): {(office, district, candidate name): votes}} of an RDH precinct file (RDH_CSV), like read_workbooks. The
    precinct's name is kept as the file spells it (the 2024 shapes are matched by it). The counties of _SKIP_COUNTIES[year] are left out."""
    fields = _rdh_fields(year)
    skip = set(_SKIP_COUNTIES.get(year, ()))
    zpath, csv_name, _readme = RDH_CSV[year]
    out = {}
    with zipfile.ZipFile(zpath) as z, z.open(csv_name) as f:
        for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline="")):
            county = _clean(row["County"])
            if county in skip:
                continue
            cell = out.setdefault((county, row["Precinct"].strip()), {})
            for col, (race, name, _party) in fields.items():
                key = (race[0], race[1], name)
                cell[key] = cell.get(key, 0.0) + _votes(row.get(col, ""))
    return out


def read_workbooks(year="2024"):
    """{(county, precinct): {(office, district, candidate name): votes}} of one election's contests in the Secretary of State's county
    workbooks (<County> Results.xlsx: one sheet per contest, one row per precinct, one column per candidate). A running
    mate is dropped ("Kamala D. Harris and Tim Walz" is "Kamala D. Harris"). Some counties report their absentee ballots or their
    vote centers as rows of their own ("Absentee Precinct", "Brown County Vote Center"): they are in here too, and _spread_pools
    gives their votes to the county's precincts."""
    out = {}
    if year in RDH_CSV:   # an RDH precinct file instead of workbooks
        return _read_rdh(year) if os.path.exists(RDH_CSV[year][0]) else out
    folder = YEAR_DIRS[year]
    if not os.path.isdir(folder):
        return out
    for fname in sorted(os.listdir(folder)):
        if not fname.endswith(" Results.xlsx"):
            continue
        county = fname[:-len(" Results.xlsx")]
        with zipfile.ZipFile(os.path.join(folder, fname)) as z:
            for _sheet, shared, part in _sheets(z):
                rows = _rows(z, shared, part)
                head = next((rn for rn in sorted(rows) if _clean(rows[rn].get(2, "")) == "Precinct"), None)
                if head is None:
                    continue
                race = _contest(rows[head].get(1, ""))
                if race is None:
                    continue
                cols = {c: _clean(t).split(" and ")[0] if race[0] in ("PRE", "GOV") else _clean(t) for c, t in rows[head].items() if c >= 3 and _clean(t)}
                for rn in sorted(rows):
                    precinct = _clean(rows[rn].get(2, ""))   # column 1 holds only the contest title, in the heading row
                    if rn <= head or not precinct or precinct.upper().startswith("TOTAL"):
                        continue
                    cell = out.setdefault((county, precinct), {})
                    for c, name in cols.items():
                        key = (race[0], race[1], name)
                        cell[key] = cell.get(key, 0.0) + _votes(rows[rn].get(c, ""))
    return out


CANDIDATE_LISTS = {y: os.path.join(folder, "%sGeneralCandidateList.csv" % y) for y, folder in YEAR_DIRS.items()}   # the Secretary of State's lists of each general election's candidates
_LIST_PARTIES = {"DEM": "DEM", "REP": "REP", "LIB": "LBT", "IND": "IND", "NPA": "IND", "CON": "CON"}   # anything else (NON) is "OTHER"


def read_candidate_parties(year="2024"):
    """{(office, district): {candidate name: party}} from the Secretary of State's candidate list (Contest, Name, Party, District/County
    columns). The workbooks give votes but not parties. A president's running mate ("Kamala D. Harris & Tim Walz") is dropped, and a
    candidate marked "(Withdrawn ...)" is left out (they have no votes). Contests Civitas does not map (county offices, judges) are
    skipped."""
    out = {}
    if year in RDH_CSV:   # the party of each candidate is in the RDH file's README
        if os.path.exists(RDH_CSV[year][0]):
            for race, name, party in _rdh_fields(year).values():
                out.setdefault(race, {})[name] = party
        return out
    if not os.path.exists(CANDIDATE_LISTS[year]):
        return out
    with open(CANDIDATE_LISTS[year], newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            name = _clean(row["Name"])
            race = _contest("%s %s" % (row["Contest"], row["District/County"]) if row["District/County"].strip() else row["Contest"])
            if race is None or "(withdrawn" in name.lower():
                continue
            out.setdefault(race, {})[_clean(name.split(" & ")[0])] = _LIST_PARTIES.get(row["Party"].strip().upper(), "OTHER")
    return out


def _name_key(name):
    """A name without spacing, case or punctuation, so the workbooks' and the list's spellings of it compare equal."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _precinct_file():
    import pyogrio
    return pyogrio.read_dataframe(_shp_uri(ALL_FOLDER), read_geometry=False)


def _shape_keys():
    """[(county, precinct name)] of the 2024 precinct shapes, the map every result is placed on."""
    return [(r["County"], str(r["Precinct"]).strip()) for r in _precinct_file().to_dict("records")]


def _apportion(total, weights):
    """`total` votes (a whole number) split into whole numbers in proportion to `weights` (largest remainders), adding up exactly."""
    n = int(round(total))
    s = float(sum(weights))
    raw = [n * w / s for w in weights]
    base = [int(x) for x in raw]
    for i in sorted(range(len(raw)), key=lambda i: raw[i] - base[i], reverse=True)[:n - sum(base)]:
        base[i] += 1
    return base


def _race_of(field):
    office, district, _name = field.split("|", 2)
    return office, district


def _spread_pools(out, pools, shapes, districts=None, fallback=None, candidate_weights=None):
    """Gives the votes of the workbook rows that are not precincts of the map to the county's precincts. A county reports some of its
    votes as one row for its absentee ballots or its vote centers ("Absentee Precinct", "Brown County Vote Center"), which no shape
    matches. Each candidate's votes in such a row go to the same county's precincts in proportion to that candidate's own votes in
    them (only precincts with votes in that race, so a legislative race stays in its district), as VEST does for absentee ballots. A
    county whose precincts have no votes of their own (the eight vote-center counties) gives a legislative race to the precincts that
    lie in its district (`districts`: {shape: {"SEN"/"HSE": {district}}}), in proportion to `fallback` (a weight per shape, the
    president's votes on the VEST map), and any other race to all of the county's precincts the same way. With neither, everything goes
    to the shapes that have no row at all (the 2024 map's one "Countywide (Vote Centers)" shape per such county). Votes add up
    exactly; the shares are estimates. `candidate_weights` ({field: {shape: votes}}, the map's own votes for a candidate) are the
    weights of a county none of whose precincts has votes of its own, before `fallback`."""
    by_county = {}
    for key in shapes:
        by_county.setdefault(key[0], []).append(key)
    base = {key: dict(votes) for key, votes in out.items()}   # the precincts' own votes: the weights
    race_tot = {}
    for key, votes in base.items():
        tot = race_tot[key] = {}
        for fld, v in votes.items():
            tot[_race_of(fld)] = tot.get(_race_of(fld), 0.0) + v
    placed = lost = 0.0
    for (county, _name), pool in sorted(pools.items()):
        peers = by_county.get(county, [])
        empty = [k for k in peers if k not in base]
        for fld, votes in sorted(pool.items()):
            if not round(votes):
                continue
            race = _race_of(fld)
            legislative = race[0] in ("SEN", "HSE")
            eligible = [k for k in peers if race_tot.get(k, {}).get(race, 0.0) > 0]
            if not eligible and districts and legislative:   # no precinct of the county has a row for this race: the district's own
                eligible = [k for k in peers if race[1] in districts.get(k, {}).get(race[0], ())]
            if not eligible and fallback and not legislative:
                eligible = list(peers)
            weights = [base.get(k, {}).get(fld, 0.0) for k in eligible]
            if eligible and sum(weights) <= 0 and candidate_weights and fld in candidate_weights:   # the map's own votes for the candidate
                weights = [candidate_weights[fld].get(k, 0.0) for k in eligible]
            if eligible and sum(weights) <= 0:   # nobody in the county voted for this candidate outside the pool: follow the race
                weights = [race_tot.get(k, {}).get(race, 0.0) for k in eligible]
            if eligible and sum(weights) <= 0 and fallback:
                weights = [fallback.get(k, 0.0) for k in eligible]
            if eligible and sum(weights) <= 0:
                weights = [1.0] * len(eligible)
            if not eligible:
                eligible, weights = empty, [1.0] * len(empty)
                if fallback and sum(fallback.get(k, 0.0) for k in empty) > 0:   # (a county with no row of its own: the map's own weights)
                    weights = [fallback.get(k, 0.0) for k in empty]
            if not eligible:
                lost += votes
                continue
            for k, share in zip(eligible, _apportion(votes, weights)):
                if share:
                    out.setdefault(k, {})
                    out[k][fld] = out[k].get(fld, 0.0) + share
            placed += votes
    print(f"workbooks: {len(pools)} rows that are not precincts of the map (absentee ballots and vote centers) spread over their counties' "
          f"precincts ({placed:,.0f} candidate votes placed, {lost:,.0f} with nowhere to go)")


_WB = {}
def _read_candidates(year):
    """(workbook rows, {(office, district): [(field, name, party)]}, {field: votes in the whole state}) of one election: the county
    workbooks' votes, and each candidate's party from the candidate list (read_candidate_parties). A field is `office|district|name`. A
    candidate with no votes is not listed. The workbooks are read once."""
    if year not in _WB:
        _WB[year] = read_workbooks(year)
    wb = _WB[year]
    totals = {}
    for cell in wb.values():
        for key, v in cell.items():
            totals[key] = totals.get(key, 0.0) + v
    listed_names = read_candidate_parties(year)
    listed = {race: {_name_key(n): party for n, party in names.items()} for race, names in listed_names.items()}
    cands = {}
    unlisted = []
    for race in sorted({(o, d) for o, d, _n in totals}):
        for name in sorted(n for o, d, n in totals if (o, d) == race):
            if totals[(race[0], race[1], name)] <= 0:
                continue
            party = listed.get(race, {}).get(_name_key(name))
            if party is None:   # spelled differently in the list: the same race's listed candidate with the same first three letters
                like = [p for n, p in listed_names.get(race, {}).items() if _abbrev(n) == _abbrev(name)]
                party = like[0] if len(like) == 1 else "OTHER"
                unlisted.append((race, name))
            cands.setdefault(race, []).append(("%s|%s|%s" % (race[0], race[1], name), name, party))
    if unlisted:
        print(f"{year}: candidates not found by name in the candidate list: " + ", ".join("%s %s %s" % (r[0], r[1], n) for r, n in unlisted))
    return wb, cands, {"%s|%s|%s" % k: v for k, v in totals.items()}


# 2022 is placed straight on the 2024 shapes by county and precinct name, like 2024 (its workbooks use the same precinct names in
# nearly every county). Where a county's names changed, _ROW_GROUPS says which workbook rows are which shapes: the rows' votes are added
# up and, when they go to more than one shape, shared among the shapes in proportion to their 2024 presidential votes (estimates).
# Counties whose precincts were re-drawn too much to match by name are left out (_SKIP_COUNTIES) and listed in the races' descriptions.
# 2026 (Walworth, like Douglas, uses polling centers open to all voters, so its rows match no precinct and are spread by _spread_pools): the counties whose 2026 rows do not match the 2024 shapes (precincts merged, renamed or turned into vote centers, or absentee
# ballots counted as a row of their own in a county whose precincts also changed), left out until they can be matched.
_SKIP_COUNTIES = {"2022": (),   # counties of that year left out because nothing could be done with their precincts (none now)
                  "2026": ()}
# Davison's precincts are combined differently in the 2022 and the 2024 workbooks. The county's 2022 redistricting ordinance (precincts 1-20,
# 1-5 rural and 6-20 in Mitchell) shows which base precincts each combined one holds, so a row only goes to the shapes it overlaps.
_DAVISON_P, _DAVISON_Q = "Precinct-03 (Precinct-04, Precinct-05)", "Precinct-15 (Precinct-16, Precinct-18)"
_DAVISON_R, _DAVISON_S = "Precinct-19 (Precinct-20)", "Precinct-12 (Precinct-13, Precinct-14)"
_DAVISON_X, _DAVISON_Y = "Precinct-06 (Precinct-07, Precinct-08)", "Precinct-09 (Precinct-10, Precinct-11)"
_DAVISON_GROUPS = [
    (["Precinct-03", "Precinct-04", "Precinct-05 (Precinct-18, Precinct-19)", "Precinct-12 (Precinct-13)",
      "Precinct-14 (Precinct-15, Precinct-16)", "Precinct-20"], [_DAVISON_P, _DAVISON_Q, _DAVISON_R, _DAVISON_S],
     {"Precinct-03": [_DAVISON_P], "Precinct-04": [_DAVISON_P], "Precinct-05 (Precinct-18, Precinct-19)": [_DAVISON_P, _DAVISON_Q, _DAVISON_R],
      "Precinct-12 (Precinct-13)": [_DAVISON_S], "Precinct-14 (Precinct-15, Precinct-16)": [_DAVISON_S, _DAVISON_Q],
      "Precinct-20": [_DAVISON_R]}),
    (["Precinct-06 (Precinct-07)", "Precinct-08 (Precinct-09)", "Precinct-10 (Precinct-11)"], [_DAVISON_X, _DAVISON_Y],
     {"Precinct-06 (Precinct-07)": [_DAVISON_X], "Precinct-08 (Precinct-09)": [_DAVISON_X, _DAVISON_Y], "Precinct-10 (Precinct-11)": [_DAVISON_Y]}),
]
# Minnehaha: which 2022 precincts the 2024 shapes were made from, found by laying VEST's 2020 precinct polygons over the 2024 shapes (where
# a 2020 polygon lies in more than one 2024 shape, or a 2024 shape that has no 2022 row of its own lies in a 2020 polygon) and, for the
# shapes new since 2022, by which 2022 precinct each borders (0418, 0516). Codes: 0513 is "Precinct-0513", VP12 "Precinct-VP12".
# Each entry is ({2022 rows and the shapes each one overlaps}, ...): [(rows, shapes, {row: shapes})], as for Davison above.
def _mn(*groups):
    out = []
    for touches in groups:
        names = lambda codes: ["Precinct-" + c for c in codes]
        shapes = sorted({s for ss in touches.values() for s in ss})
        out.append((names(touches), names(shapes), {"Precinct-" + r: names(ss) for r, ss in touches.items()}))
    return out


_MINNEHAHA_GROUPS = _mn(
    {"0512": ["0512"], "0513": ["0512"]},   # 0513 is part of 0512 in 2024
    {"0517": ["0519"], "0519": ["0519"]},
    {"VP11": ["VP11"], "VP12": ["VP11"]},
    {"0514": ["0501", "0521"]},   # 0514 was split between 0501 and 0521 (their own rows are matched by name)
    {"0214": ["0214", "0217", "0218"]},
    {"0314": ["0314", "0318", "0320"], "0305": ["0305", "0320"], "VP04": ["VP04", "0320"], "VP16": ["VP16", "0320"], "VP06": ["VP06", "0318"]},
    {"0316": ["0316", "0319"], "0317": ["0317", "0319"]},
    {"0407": ["0407", "0419"], "0408": ["0408", "0419"]},
    {"0411": ["0411", "0417"], "VP02": ["VP02", "0417"]},
    {"0405": ["0405", "0416"]},
    {"0415": ["0415", "0418"]},
    {"0515": ["0515", "0516"]},
)
_ROW_GROUPS = {"2022": {
    "Minnehaha": _MINNEHAHA_GROUPS,
    "Davison": _DAVISON_GROUPS,
    "Lincoln": [(["02-Norway & Fairview, Fairview, Inc", "21-Hudson & Eden"], ["02-21"]),
                (["06-Highland & Canton"], ["06"]), (["08-Lincoln & Delaware"], ["08"]), (["12-Dayton"], ["12"]),
                (["15-Springdale"], ["15"]), (["16-Delapre"], ["16"]), (["20-Canton 1, 2, 3"], ["20"]), (["25-Lennox"], ["25"]),
                (["26-Brooklyn & Pleasant, Beresford"], ["26"]), (["27-Harrisburg 1"], ["27"]), (["29-Harrisburg 2"], ["29"]),
                (["30-Canton 4 & 5"], ["30"]),
                (["24-Tea"], ["24-01", "24-02", "24-03"]),
                (["11-Grant", "13-LaValley", "14-Perry", "23-Worthing & Lynn"], ["11-14", "13-14", "23-13"])],
    "Ziebach": [(["Precinct-6 Redelm (Precinct-5 North Dupree, Precinct-8 South Dupree)"],
                 ["Precinct-5 North Dupree (Precinct-6 Redelm, Precinct-8 South Dupree)"])],
}}
# Davison, 2026: the county's commissioners combined its precincts into seven for 2026 (1; 2; 3-5; 6-9; 10-13; 14-16; 18-20), where the 2024 shapes
# are 1; 2; 3-5; 6-8; 9-11; 12-14; 15-18; 19-20. Precincts 1, 2 and 3-5 are the same on both and match by name. A 2026 row of 6-9, 10-13, 14-16 or
# 18-20 overlaps the two 2024 shapes it touches (e.g. 6-9 covers all of 6-8 and precinct 9, which is in 9-11), so each row's votes go to those
# shapes, in the shares that make the shapes' totals follow their 2024 presidential votes (as for 2022, see _place_groups). Estimates.
_ROW_GROUPS["2026"] = {"Davison": [
    (["Precinct-06 (Precinct-07, Precinct-08, Precinct-09)", "Precinct-10 (Precinct-11, Precinct-12, Precinct-13)",
      "Precinct-14 (Precinct-15, Precinct-16)", "Precinct-18 (Precinct-19, Precinct-20)"],
     [_DAVISON_X, _DAVISON_Y, _DAVISON_S, _DAVISON_Q, _DAVISON_R],
     {"Precinct-06 (Precinct-07, Precinct-08, Precinct-09)": [_DAVISON_X, _DAVISON_Y],
      "Precinct-10 (Precinct-11, Precinct-12, Precinct-13)": [_DAVISON_Y, _DAVISON_S],
      "Precinct-14 (Precinct-15, Precinct-16)": [_DAVISON_S, _DAVISON_Q],
      "Precinct-18 (Precinct-19, Precinct-20)": [_DAVISON_Q, _DAVISON_R]})],
    # Charles Mix, 2026: the 2024 shapes are the county's 13 precincts. The county's "2026 Charles Mix County Voting Precincts and Polling Places"
    # map (Precincts-2026.pdf) puts them at nine polling places: Wagner Armory 1 and 3, Dante 2, Marty 4, Lake Andes 5 and 6, Pickstown 7,
    # Geddes 8 and 12, Platte 9 and 11, Academy 10, Ravinia 13. The 2026 results have a row for seven polling places, none for Marty
    # or Ravinia, so those two precincts' votes are in other rows. They are put with Wagner, the nearest polling place (an assumption: the
    # ratio of 2026 to 2024 votes is the most even that way). A row's votes are shared among its precincts in proportion to their 2024 presidential votes.
    # Lincoln, 2026: the county commission (Oct. 7, 2025, Lennox Independent) changed the boundaries of Sioux Falls precincts 2-11, 2-12 and 2-16 and
    # added a new one, 2-19 (polling places: 2-11 Faith Baptist, 2-12 Linwood Wesleyan, 2-16 Spirit of Peace on Cliff Ave, 2-19 Harvest Church
    # on Bahnson Ave; the county's Lincoln-County-Precincts-2026 table). The new boundaries are not on the 2024 map and the 29 other rows match
    # their shapes by name. On the 2024 map only 2-11 and 2-12 touch each other; 2-16 touches only 2-13. So two pools, each of rows whose shapes
    # touch: 2-11 and 2-12 (their rows' votes are 76% of their 2024 presidential votes, as everywhere in the county, so votes only moved
    # between them) are shared between the two shapes by their 2024 presidential votes; 2-19 is added to 2-16 (the two rows together are 82% of
    # 2-16's 2024 votes, which new houses in the southeast explain).
    "Lincoln": [(["Sioux Falls 2-11", "Sioux Falls 2-12"], ["Sioux Falls 2-11", "Sioux Falls 2-12"]),
                (["Sioux Falls 2-16", "Sioux Falls 2-19"], ["Sioux Falls 2-16"])],
    # Clay, 2026: two rows name two precincts each, one for the pair of 2024 shapes (C1 and C2, E1 and E2); the other seven rows match by name. A row's
    # votes are shared between its two shapes (both in the same legislative district) by their 2024 presidential votes.
    "Clay": [(["Precinct-C1 (Precinct-C2)"], ["Precinct-C1", "Precinct-C2"]),
             (["Precinct-E1 (Precinct-E2)"], ["Precinct-E1", "Precinct-E2"])],
    # Codington, 2026: four townships' names lost the commas the shapes have (the row is the same one shape), and three rows are two shapes each
    # (each pair is in one legislative district): shared by the shapes' 2024 presidential votes. The other 13 rows match by name.
    "Codington": [(["EDEN PHIPPS WALLACE"], ["EDEN, PHIPPS, WALLACE"]),
                  (["GRACELAND HENRY HENRY"], ["GRACELAND, HENRY, HENRY"]),
                  (["KRANZBURG KRANZBURG"], ["KRANZBURG, KRANZBURG"]),
                  (["LEOLA SOUTH SHORE"], ["LEOLA, SOUTH SHORE"]),
                  (["DEXTER (FULLER FLORENCE)"], ["DEXTER", "FULLER, FLORENCE"]),
                  (["Precinct-B2 (Precinct-B3, Precinct-C1)"], ["Precinct-B2", "Precinct-B3 (Precinct-C1)"]),
                  (["Precinct-C2 (ELMIRA, Precinct-D2, Precinct-D4)"], ["Precinct-C2 (ELMIRA, Precinct-D4)", "Precinct-D2"])],
    "Charles Mix": [
        (["Academy Fire Hall"], ["Precinct-10"]),
        (["Dante Church"], ["Precinct-02"]),
        (["Pickstown Rainbow Room"], ["Precinct-07"]),
        (["Lake Andes 4-H Center"], ["Precinct-05", "Precinct-06"]),
        (["Geddes Multi Purpose Center"], ["Precinct-08", "Precinct-12"]),
        (["Platte Community Bldg"], ["Precinct-09", "Precinct-11"]),
        (["Wagner Armory"], ["Precinct-01", "Precinct-03", "Precinct-04", "Precinct-13"])]}


def _place_groups(year, wb, out):
    """Puts the workbook rows of _ROW_GROUPS on their shapes (see above), into `out`."""
    if year not in _ROW_GROUPS:   # (also keeps the base year from asking for itself while it is being read)
        return
    base = _year_data(BASE_YEAR)[0]
    for county, groups in _ROW_GROUPS[year].items():
        for group in groups:
            rows, names = group[0], group[1]
            touches = group[2] if len(group) > 2 else {}   # {row: the shapes it overlaps} (all of them when not given)
            if len(names) == 1:
                votes = {}
                for row in rows:
                    for k, v in wb.get((county, row), {}).items():
                        votes["%s|%s|%s" % k] = votes.get("%s|%s|%s" % k, 0.0) + v
                out[(county, names[0])] = votes
                continue
            # several shapes: each row's votes go to the shapes it overlaps, in the shares that make the shapes' totals follow their
            # 2024 presidential votes (iterative proportional fitting of the rows' totals to the shapes' targets)
            row_votes = {row: {"%s|%s|%s" % k: v for k, v in wb.get((county, row), {}).items()} for row in rows}
            row_tot = {row: sum(v.values()) for row, v in row_votes.items()}
            w = [sum(v for f, v in base.get((county, n), {}).items() if f.startswith("PRE|")) or 1.0 for n in names]
            target = [x * sum(row_tot.values()) / sum(w) for x in w]
            allowed = {row: [i for i, n in enumerate(names) if n in touches.get(row, names)] for row in rows}
            x = {row: [w[i] if i in allowed[row] else 0.0 for i in range(len(names))] for row in rows}
            for _ in range(200):
                for row in rows:
                    s = sum(x[row])
                    x[row] = [v * row_tot[row] / s if s > 0 else 0.0 for v in x[row]]
                for i in range(len(names)):
                    c = sum(x[row][i] for row in rows)
                    if c > 0:
                        for row in rows:
                            x[row][i] *= target[i] / c
            for row in rows:
                shares = x[row] if sum(x[row]) > 0 else [1.0 if i in allowed[row] else 0.0 for i in range(len(names))]
                for fld, v in row_votes[row].items():
                    for n, share in zip(names, _apportion(v, shares)):
                        if share:
                            cell = out.setdefault((county, n), {})
                            cell[fld] = cell.get(fld, 0.0) + float(share)


def read_results(year="2024"):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) of one general election on the 2024
    precinct shapes (2024 and 2022): the votes from the county workbooks, placed on the shapes by county and precinct name
    (_ROW_GROUPS places the renamed ones, _spread_pools the rest)."""
    wb, cands, _totals = _read_candidates(year)
    shapes = _shape_keys()
    shape_set = set(shapes)
    skip = _SKIP_COUNTIES.get(year, ())
    grouped = {(c, r) for c, groups in _ROW_GROUPS.get(year, {}).items() for rows in (g[0] for g in groups) for r in rows}
    out, pools = {}, {}
    for key, cell in wb.items():
        if key[0] in skip or key in grouped:
            continue
        votes = {"%s|%s|%s" % k: v for k, v in cell.items()}
        if key in shape_set:
            out[key] = votes
        else:
            pools[key] = votes
    _place_groups(year, wb, out)
    fallback = None
    if year in RDH_CSV:   # 2026: a county whose rows match no shape (Douglas voted at two polling centers open to all) is spread by the shapes' 2024 presidential votes
        fallback = {k: sum(v for f, v in cell.items() if f.startswith("PRE|")) for k, cell in _year_data(BASE_YEAR)[0].items()}
    _spread_pools(out, pools, shapes, fallback=fallback)
    return out, cands


# ---- 2020: the workbooks on VEST's 2020 precinct map -----------------------------------------------------------------------------
# The workbooks' precinct names are not the map's ("Precinct-1" and "Precinct 01", "Precinct-08 (Precinct-13, Precinct-14)" and
# "Precinct 08/13/14", a vote center and "Precinct 09"), so a county's rows are matched to its shapes in three passes, each only
# using pairs that are the only candidate on both sides: the same name, the same precinct numbers, and the same votes in the year's top
# race (the VEST map carries them for every precinct, and they are the workbooks' own). What does not match (a county's
# absentee ballots, vote centers) is spread over the county's precincts by _spread_pools.
# The map's columns of the top race's three candidates, and which race that is: the president's votes in 2020 (Trump, Biden, Jorgensen),
# the governor's in 2018 (Noem, Sutton, Evans), the president's again in 2016 (Trump, Clinton, Johnson). They are the same numbers as the workbooks' and tell the precincts apart.
VEST_BENCHMARK = {"2020": ("PRE", ("G20PRERTRU", "G20PREDBID", "G20PRELJOR")), "2018": ("GOV", ("G18GOVRNOE", "G18GOVDSUT", "G18GOVLEVA")),
                  "2016": ("PRE", ("G16PRERTRU", "G16PREDCLI", "G16PRELJOH"))}


def _vest_rows(year):
    """[{"county", "name", "pres"}] of the VEST map's precincts, in the map's order (pres: the votes of the three candidates of the
    year's top race, see VEST_BENCHMARK)."""
    import pyogrio
    df = pyogrio.read_dataframe("zip://" + SHAPE_YEARS[year]["zip"], read_geometry=False)
    rd = _precinct_file()
    county_of = {str(a)[-3:]: b for a, b in zip(rd["COUNTYFP"], rd["County"])}
    cols = VEST_BENCHMARK[year][1]
    return [{"county": county_of[str(r["COUNTYFP"])[-3:]], "name": str(r["NAME"]).strip(), "pres": tuple(float(r[c] or 0) for c in cols)}
            for r in df.to_dict("records")]


def _vest_candidate_weights(year, rows, cands):
    """{field: {(county, shape index): votes}} of the candidates that have a column on the VEST map (the statewide races: G16PRERTRU is the
    president, R, surname TRU...), matched to the workbooks' candidates by office and the first three letters of the surname."""
    import pyogrio
    df = pyogrio.read_dataframe("zip://" + SHAPE_YEARS[year]["zip"], read_geometry=False)
    by_abbrev = {}
    for (office, district), lst in cands.items():
        if district == "":
            for field, name, _party in lst:
                by_abbrev.setdefault((office, _abbrev(name)), []).append(field)
    out = {}
    for col in df.columns:
        m = re.fullmatch(r"G\d\d([A-Z]{3})[A-Z]([A-Z]{3})", col)
        if m and len(by_abbrev.get((m.group(1), m.group(2)), ())) == 1:
            out[by_abbrev[(m.group(1), m.group(2))][0]] = {(rows[i]["county"], i): float(v or 0) for i, v in enumerate(df[col])}
    return out


def _precinct_key(name):
    """A precinct's name as its words and numbers ("Precinct-08 (Precinct-13)" is (8, 13); "Allen Precinct" is ("allen",))."""
    return tuple(str(int(t)) if t.isdigit() else t for t in re.findall(r"[a-z]+|\d+", name.lower()) if t != "precinct") or None


def _number_key(name):
    nums = tuple(str(int(t)) for t in re.findall(r"\d+", name))
    return nums or None


def _first_number_key(name):
    """The first number of a name that starts with "Precinct" ("Precinct 01 Spearfish 1" is "1"). A vote center's name ("1-1 Brookings
    Activity Center") is not a precinct number and gets no key."""
    m = re.search(r"\d+", name)
    return str(int(m.group())) if m and re.match(r"\s*precinct", name, re.I) else None


def _digits_key(name):
    """All of a name's digits run together ("Precinct-0207" and "Precinct 02-07" are both "207")."""
    return (re.sub(r"\D", "", name).lstrip("0") or None) if re.match(r"\s*precinct", name, re.I) else None


def _pres_triple(cell, year):
    """A workbook row's votes for the candidates of the year's top race, in the order of VEST_BENCHMARK (matched by the first three
    letters of the surname)."""
    office, columns = VEST_BENCHMARK[year]
    letters = [c[-3:] for c in columns]
    top = office
    out = [0.0] * len(letters)
    for (office, _d, name), v in cell.items():
        if office == top and _abbrev(name) in letters:
            out[letters.index(_abbrev(name))] += v
    return tuple(out)


def _crosswalk(county, rows, shapes, year):
    """{workbook row name: shape index} for one county. rows: [(name, cell)]; shapes: [(index, name, president's votes)]."""
    matched, taken = {}, set()

    def one_pass(row_key, shape_key):
        by_row, by_shape = {}, {}
        for name, cell in rows:
            if name not in matched and row_key(name, cell) is not None:
                by_row.setdefault(row_key(name, cell), []).append(name)
        for i, name, pres in shapes:
            if i not in taken and shape_key(name, pres) is not None:
                by_shape.setdefault(shape_key(name, pres), []).append(i)
        for key, names in by_row.items():
            if len(names) == 1 and len(by_shape.get(key, ())) == 1:
                matched[names[0]] = by_shape[key][0]
                taken.add(by_shape[key][0])
    one_pass(lambda n, c: _precinct_key(n), lambda n, p: _precinct_key(n))
    one_pass(lambda n, c: _number_key(n), lambda n, p: _number_key(n))
    one_pass(lambda n, c: _first_number_key(n), lambda n, p: _first_number_key(n))
    one_pass(lambda n, c: _digits_key(n), lambda n, p: _digits_key(n))
    one_pass(lambda n, c: _pres_triple(c, year) if sum(_pres_triple(c, year)) > 0 else None, lambda n, p: p if sum(p) > 0 else None)
    # last: presidential votes that are nearly the same (VEST moved a vote or two), again only when each side has just one candidate
    def near(a, b):
        return sum(a) > 0 and sum(b) > 0 and sum(abs(x - y) for x, y in zip(a, b)) <= max(3.0, 0.02 * sum(a))
    left_rows = [(n, _pres_triple(c, year)) for n, c in rows if n not in matched]
    left_shapes = [(i, p) for i, _n, p in shapes if i not in taken]
    for n, a in left_rows:
        hits = [i for i, b in left_shapes if near(a, b)]
        if len(hits) == 1 and sum(1 for _n2, a2 in left_rows if near(a2, dict(left_shapes)[hits[0]])) == 1:
            matched[n] = hits[0]
            taken.add(hits[0])
    return matched


def _shape_districts(year):
    """{(county, shape index): {"SEN": {districts}, "HSE": {districts}}}: the State Senate and State House districts (the 2013-2022
    maps, which are the ones the 2020 election was held in) each VEST precinct lies in: those holding at least a tenth of it, or the
    one holding most of it. The House districts are "5" or, for the subdistricts, "26A"."""
    import pyogrio   # noqa: F401  (geopandas reads the shapefiles)
    rows = _vest_rows(year)
    gdf = gpd.read_file("zip://" + SHAPE_YEARS[year]["zip"]).to_crs(EQUAL_AREA_CRS)
    geoms = [shapely.make_valid(g) if g is not None and not g.is_empty else None for g in gdf.geometry.values]
    presets = {pid: path for pid, path, _label in PRESETS}
    out = {}
    for office, pid in (("SEN", "senate-2013"), ("HSE", "statehouse-2013")):
        dg = gpd.read_file("zip://" + presets[pid]).to_crs(EQUAL_AREA_CRS)
        col = next(c for c in dg.columns if c.upper() in ("SLDUST", "SLDLST"))
        labels = []
        for v in dg[col]:
            m = re.match(r"0*(\d+)([AB]?)", str(v).strip().upper())
            labels.append(m.group(1) + m.group(2))
        dgeoms = [shapely.make_valid(g) for g in dg.geometry.values]
        tree = shapely.STRtree(dgeoms)
        for i, g in enumerate(geoms):
            if g is None:
                continue
            hits = [(g.intersection(dgeoms[j]).area, labels[j]) for j in tree.query(g, predicate="intersects")]
            if not hits:
                continue
            top = max(hits)[0]
            for area, label in hits:
                if area >= 0.1 * g.area or area == top:
                    out.setdefault((rows[i]["county"], i), {}).setdefault(office, set()).add(label)
    return out


_PLACED = {}


def _place_votes(year):
    """{(county, shape index): {field: votes}} of one election on its VEST precinct map: the workbooks' rows matched to the map's
    precincts (_crosswalk), the rest spread over the counties' precincts (_spread_pools). Read once."""
    if year in _PLACED:
        return _PLACED[year]
    wb = _read_candidates(year)[0]
    rows = _vest_rows(year)
    shapes_of, rows_of = {}, {}
    for i, r in enumerate(rows):
        shapes_of.setdefault(r["county"], []).append((i, r["name"], r["pres"]))
    for (county, precinct), cell in wb.items():
        rows_of.setdefault(county, []).append((precinct, cell))
    out, pools = {}, {}
    n_matched = 0
    for county, rs in sorted(rows_of.items()):
        matched = _crosswalk(county, rs, shapes_of.get(county, []), year)
        for precinct, cell in rs:
            votes = {"%s|%s|%s" % k: v for k, v in cell.items()}
            if precinct in matched:
                out[(county, matched[precinct])] = votes
                n_matched += 1
            else:
                pools[(county, precinct)] = votes
    shapes = [(r["county"], i) for i, r in enumerate(rows)]
    print(f"{year}: {n_matched} of {len(wb)} workbook rows matched to the {len(rows)} shapes of the {year} map; "
          f"{len(pools)} rows left to spread")
    fallback = {(r["county"], i): sum(r["pres"]) for i, r in enumerate(rows)}
    _spread_pools(out, pools, shapes, _shape_districts(year), fallback, _vest_candidate_weights(year, rows, _read_candidates(year)[1]))
    top = VEST_BENCHMARK[year][0]
    placed = sum(v for cell in out.values() for f, v in cell.items() if f.startswith(top + "|"))
    print(f"{year}: {top} {placed:,.0f} votes on the map, {sum(sum(r['pres']) for r in rows):,.0f} in the VEST columns' three candidates")
    _PLACED[year] = out
    return out


# ---- Races -------------------------------------------------------------------------------------------------------------
# One election so far, 2024, on the Redistricting Data Hub's 2024 precinct shapes (the base map). Every race's votes are read from the
# county workbooks by read_results and placed on those shapes by county and precinct name.
ELECTION_DATES = {"2026": "Nov. 3, 2026", "2024": "Nov. 5, 2024", "2022": "Nov. 8, 2022", "2020": "Nov. 3, 2020", "2018": "Nov. 6, 2018", "2016": "Nov. 8, 2016"}   # newest first: the order the years are listed in the app
BASE_YEAR = "2024"
# 2020, 2018 and 2016 are the Voting and Election Science Team's (VEST) precinct maps of those years, with that year's county workbooks and
# candidate list placed on it (see _place_votes). Its votes are allocated onto the 2024 precincts and the block groups by overlapping area and population, like
# the older years of the other states.
SHAPE_YEARS = {"2020": {"zip": os.path.join(ELECTION_DIR, "2020", "sd_2020.zip"), "set": "sd2020"},
               "2018": {"zip": os.path.join(ELECTION_DIR, "2018", "sd_2018.zip"), "set": "sd2018"},
               "2016": {"zip": os.path.join(ELECTION_DIR, "2016", "sd_2016.zip"), "set": "sd2016"}}
ALL_FOLDER = "sd_2024_gen_all_prec"   # the 2024 shapes inside the RDH zip
_PARTY_NAMES = {"DEM": "Democratic", "REP": "Republican", "CON": "Constitution", "LBT": "Libertarian", "IND": "Independent",
                "OTHER": "other"}
_PARTY_LETTERS = {"DEM": "D", "REP": "R", "CON": "C", "LBT": "L", "IND": "I", "OTHER": "O"}
_SOS = {}


def _year_data(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}, {field: votes in the whole state}) of one
    election, read once. 2020 has no precinct votes here: they are placed on its own map when the sources are loaded."""
    if year in _SOS:
        return _SOS[year]
    if year in SHAPE_YEARS:
        _wb, cands, totals = _read_candidates(year)
        _SOS[year] = ({}, cands, totals)
        return _SOS[year]
    precincts, cands = read_results(year)
    totals = {}
    for votes in precincts.values():
        for fld, v in votes.items():
            totals[fld] = totals.get(fld, 0.0) + v
    _SOS[year] = (precincts, cands, totals)
    return _SOS[year]


EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2024 precinct by at least this share of their union is the same precinct


_NAME_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V", "ESQ", "MD", "PHD"}


_TWO_WORD_SURNAMES = {"Remi W. Bald Eagle": "Bald Eagle", "Kehala Two Bulls": "Two Bulls"}   # surnames of more than one word


def _surname(full_name):
    if full_name in _TWO_WORD_SURNAMES:
        return _TWO_WORD_SURNAMES[full_name]
    words = full_name.replace(",", " ").split()
    while len(words) > 1 and words[-1].strip(".").upper() in _NAME_SUFFIXES:
        words.pop()
    return words[-1]



# ============================================================================
# Standard-format layer
# ============================================================================
CHECK_CONTESTS = ("PRS", "USS", "GOV", "SOS", "ATG", "TRS", "AUD", "SPL", "PUC", "CNG", "SEN", "HSE", "HSA", "HSB")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "SOS": "SOS", "ATG": "ATG", "TRE": "TRS", "AUD": "AUD", "SPL": "SPL",
                  "PUC": "PUC", "HAL": "CNG", "SEN": "SEN", "HSE": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "CON": "Constitution", "LBT": "Libertarian", "IND": "Independent", "OTH": "Other"}


def contest_district(office, district):
    """(standard contest, two-digit district) of a (office code, district) of the old code: State House subdistricts 26A and 28B are
    the contests HSA and HSB of districts 26 and 28."""
    if office == "HSE" and district and district[-1] in "AB":
        return "HS" + district[-1], "%02d" % int(district[:-1])
    return OFFICE_CONTEST[office], ("%02d" % int(district) if district else "")


def party3(p):
    p = (p or "").upper()
    return "OTH" if p in ("OTHER", "") else p[:3]


class Registry:
    """Hands out the candidate ids (GOVREP01) and keeps the candidate table."""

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


_COUNTY_MAPS = {}


def county_maps():
    """({FIPS (3 digits): county name}, {county name: FIPS}) from the RDH 2024 file."""
    if not _COUNTY_MAPS:
        rd = _precinct_file()
        by_fips = {str(a)[-3:]: b for a, b in zip(rd["COUNTYFP"], rd["County"])}
        _COUNTY_MAPS["f"], _COUNTY_MAPS["n"] = by_fips, {v: k for k, v in by_fips.items()}
    return _COUNTY_MAPS["f"], _COUNTY_MAPS["n"]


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


def _union(parts):
    return parts[0] if len(parts) == 1 else shapely.make_valid(shapely.union_all(parts))


def _shapes_frame(ids, names, counties, geoms):
    fips_of = county_maps()[1]
    return gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": counties,
                             "countyfp": ["46" + fips_of[c] if c in fips_of else "" for c in counties], "totreg": 0.0},
                            geometry=list(geoms), crs="EPSG:4326")


def shapes_2024():
    """The RDH 2024 precinct map (the app's precinct layer): (frame lon/lat, {(county, precinct name): row}). A key on several shapes gets
    its votes on the first one."""
    gdf = gpd.read_file(_shp_uri(ALL_FOLDER)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [str(c) for c in gdf["County"]]
    names = [str(p).strip() for p in gdf["Precinct"]]
    index = {}
    for i, k in enumerate(zip(county, names)):
        index.setdefault(k, i)
    return _shapes_frame(_unique([str(u) for u in gdf["UNIQUE_ID"]]), names, county, gdf.geometry.values), index


def _vest_frame(year):
    """VEST's precinct map of 2016, 2018 or 2020 (one shape per row of the file): (frame lon/lat, {file row: frame row})."""
    gdf = gpd.read_file("zip://" + SHAPE_YEARS[year]["zip"]).reset_index(drop=True)
    rows = _vest_rows(year)
    keep = [i for i, g in enumerate(gdf.geometry.values) if g is not None and not g.is_empty]
    gdf = gdf.to_crs("EPSG:4326")
    geoms = [shapely.make_valid(gdf.geometry.values[i]) for i in keep]
    names = [rows[i]["name"] for i in keep]
    counties = [rows[i]["county"] for i in keep]
    ids = _unique(["%s %s" % (c, n) for c, n in zip(counties, names)])
    return _shapes_frame(ids, names, counties, geoms), {i: k for k, i in enumerate(keep)}


def read_year(year):
    """(sets, candidate frame, reference county totals) of one election. Each set is {"name", "shapes" (lon/lat), "votes", "direct"}:
    `direct` sets are on the 2024 precincts themselves (their votes are copied to the 2024 map); the others are allocated."""
    t0 = time.time()
    wb, cands, _ = _read_candidates(year)
    reg = Registry()
    cid_of = {}
    order = lambda c: (c[1].lower().startswith("write"), c[2] != "DEM", c[2] != "REP", c[1])
    for (office, district), lst in sorted(cands.items()):
        contest, dist = contest_district(office, district)
        for fld, name, party in sorted(lst, key=order):
            cid_of[fld] = (contest, dist, reg.cid(contest, dist, name, party))
    cand_frame = reg.frame()
    sums = {}
    for (county, _p), cell in wb.items():
        for k, v in cell.items():
            f = "%s|%s|%s" % k
            if f in cid_of:
                key = (county, cid_of[f][0], cid_of[f][2])
                sums[key] = sums.get(key, 0.0) + v
    ref = pd.DataFrame([(c, ct, cid, v) for (c, ct, cid), v in sums.items()], columns=["county", "contest", "cid", "votes"])

    def long(pairs, ids):
        rows = [(ids[i], cid_of[f][0], cid_of[f][1], cid_of[f][2], v) for i, votes in pairs for f, v in votes.items() if v and f in cid_of]
        out = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
        return out.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()

    if year in SHAPE_YEARS:
        frame, row_of = _vest_frame(year)
        ids = frame["prec_id"].to_numpy()
        pairs = [(row_of[i], votes) for (_county, i), votes in _place_votes(year).items() if i in row_of]
        direct = False
    else:
        frame, index = shapes_2024()
        ids = frame["prec_id"].to_numpy()
        pairs = []
        for key, votes in _year_data(year)[0].items():
            i = index.get(key)
            if i is not None:
                pairs.append((i, votes))
        direct = True
    votes_long = long(pairs, ids)
    say(f"{year}: {len(wb):,} workbook rows, {len(frame):,} shapes; {votes_long['votes'].sum():,.0f} votes placed in {time.time() - t0:.0f}s")
    return [{"name": "", "shapes": frame, "votes": votes_long, "direct": direct}], cand_frame, ref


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
    county = bg["COUNTYFP"].astype(str).str[-3:].map(county_maps()[0])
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

    p24_ll = shapes_2024()[0]
    ids24 = p24_ll["prec_id"].astype(str).to_numpy()
    p24_geoms = [_only_polygons(g) for g in p24_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values]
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
        src_geoms = [_only_polygons(g) for g in shapes_m.geometry.make_valid().values]
        label = f"{year} {s['name'] or 'statewide'}"
        if s["direct"]:
            map24.append(votes)   # already on the 2024 precincts
        else:
            ov = common.fd_overlay_transfer(src_geoms, p24_geoms, f"{label} precincts -> 2024 precincts", points)
            same = _same_shape_rows(ov, src_geoms, p24_geoms)
            copied = np.zeros(len(src_geoms), dtype=bool)
            copied[ov["pid"][same]] = True
            say(f"  {int(copied.sum()):,} of {len(src_geoms):,} precincts have the same shape as a 2024 precinct and are copied; "
                f"the other {len(src_geoms) - int(copied.sum()):,} are allocated by overlap")
            keep = same | ~copied[ov["pid"]]
            ov = {k: v[keep] for k, v in ov.items()}
            alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
            alloc["unit"] = ids24[alloc["target"].to_numpy()]
            map24.append(alloc[VOTE_COLS])
        ov = common.fd_overlay_transfer(src_geoms, b_geoms, f"{label} precincts -> block groups", points)
        keep = ~drop[ov["tid"]]
        ov = {k: v[keep] for k, v in ov.items()}
        alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
        alloc["unit"] = geoids[alloc["target"].to_numpy()]
        bgs.append(alloc[VOTE_COLS])
    m24 = pd.concat(map24, ignore_index=True).groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    common.fd_contest_totals(m24, "on 2024 precincts", ("PRS", "USS", "GOV"))
    layers["map2024"] = common.fd_write_county_csvs(m24, "Precinct ID", dict(zip(ids24, p24_ll["county"])), cands, folder, "precincts_2024map", counties)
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
                if name.strip().lower() not in {c.lower() for c in county_maps()[1]}:
                    raise SystemExit(f"unknown county {name!r}; choose from {sorted(county_maps()[1])}")
                counties.append(next(c for c in county_maps()[1] if c.lower() == name.strip().lower()))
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
    common.fd_write_report(OUT_DIR, YEARS, "South Dakota")
    common.fd_ensure_demographics("SouthDakotaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
