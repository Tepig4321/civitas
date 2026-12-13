"""NewMexicoData: turns New Mexico's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python NewMexicoData.py                    every year
    python NewMexicoData.py 2024               only those years (2026 first if the 2026 map has never been written)
    python NewMexicoData.py --county=Bernalillo --county="Santa Fe"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/New Mexico/...   2026/*.xlsx (the Secretary of State's unofficial 2026 precinct results: one workbook per race,
                                                one sheet per county), 2026 Statewide.csv (the same election's statewide results: its only
                                                use here is the party of every candidate, which the workbooks leave out),
                                                2026 Precinct Map.zip (the state's 2026 precinct map), Bernalillo2026.zip and SanJuan2026.zip
                                                (those counties' own 2026 maps), 20xx Results.csv (2016-2022) and
                                                2024/elstats_search_*.csv (the Secretary of State's results, one row per candidate, precinct
                                                and way of voting), nm_2022_gen_prec.zip and nm_2024_gen_prec.zip (the Redistricting Data
                                                Hub's precinct maps) and nm_2016.zip, nm_2018.zip, nm_2020.zip (the VEST precinct maps): only
                                                the shapes of those maps are used
Writes  Election Info/Formatted Data/New Mexico/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (0: the maps have no registration)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2026map.csv           the same votes moved onto the 2026 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, ATG, AUD, SOS, TRS (treasurer), CPL (commissioner of public lands), CNG (U.S. House), SEN (State Senate), HSE
(State House); district is two digits (statewide: none). Candidate ID = contest + party code + number (GOVDEM01); only unique together
with contest and district.

Where the votes come from:
  2026        the workbooks' precinct rows matched to the state's 2026 precinct map by county and precinct number (no allocation: that is
              the app's map). Races: U.S. Senate, governor, secretary of state, attorney general, auditor, treasurer, commissioner of public
              lands, U.S. House 1-3 and State House 1-70 (no president; the State Senate is not on the ballot, apart from one special
              election in district 33 whose precinct results are not in the raw files). The results have 27 precincts created after the state
              map was drawn: Bernalillo 688-698 and San Juan 91-94, 98 and 111-115 come with those counties' own 2026 maps (Bernalillo2026.zip,
              SanJuan2026.zip), which replace the state map's precincts in those two counties; Santa Fe 180-185 have no map, so their votes are
              added to the precinct each was divided from (SPLIT_PARENT). Judges, the Public Education Commission, ballot questions and local
              contests are not read.
  2016-2024   the Secretary of State's results files (2016 Results.csv ... 2024/elstats_search_*.csv: the ways of voting added up; counts
              under 5 are withheld, "*", and count as zero; each county's "Voter Privacy" precinct has no shape and is left out), on that
              election's own precinct map, moved onto the 2026 precincts. Maps: the Redistricting Data Hub's for 2022 (the state's October
              2021 voting districts) and 2024, the VEST files for 2016, 2018 and 2020. Races: the president (2016, 2020, 2024), U.S. Senate
              (2018, 2020, 2024), governor, attorney general, secretary of state, auditor, treasurer and commissioner of public lands (each
              in the years it was on the ballot: 2018, 2022 and 2026; the secretary of state also in 2016), U.S. House, State Senate (2016,
              2020, 2024) and State House (every year). Four write-in candidates (see _WRITE_INS) are "Other". Judges,
              ballot questions and local races are not read.
Moving votes: a precinct that kept its shape is copied; the rest are allocated in proportion to the voting-age population living in
each overlap. Without a county_totals_<year>.csv (County, Candidate ID, Votes) in the raw folder, the check compares the layers with the
whole of each year's results (votes of precincts with no shape included); with one, with those official county totals."""
import csv
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "New Mexico")
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "New Mexico")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "New Mexico")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_35_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_35_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "nm_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()   # no offshore block groups in New Mexico
# The election's own precinct maps (only their shapes are used; their votes are not read): the Redistricting Data Hub's files of 2022 and
# 2024, and the VEST files of 2016, 2018 and 2020. "county" and "key" are the columns that name a shape's county and its precinct (the
# results file names a precinct by its number, which is read from the text); "name" is what the precinct is called.
SHAPE_SRC = {y: {"zip": os.path.join(RAW_DIR, "nm_%s_gen_prec.zip" % y), "shp": "nm_%s_gen_all_prec/nm_%s_gen_all_prec.shp" % (y, y),
                 "county": "County", "key": "Precinct", "name": "Precinct", "id": "UNIQUE_ID"} for y in ("2022", "2024")}
SHAPE_SRC.update({y: {"zip": os.path.join(RAW_DIR, "nm_%s.zip" % y), "shp": "nm_%s.shp" % y, "county": "COUNTYNAME", "key": "VTDST",
                      "name": "NAME", "id": None} for y in ("2016", "2018", "2020")})
# The votes of every year but 2026: the Secretary of State's results, one row per candidate, precinct and way of voting (election day,
# early, absentee, voter privacy).
RESULTS_CSV = {"2024": os.path.join(RAW_DIR, "2024", "elstats_search_a0a11e3d7e41b599.csv")}
RESULTS_CSV.update({y: os.path.join(RAW_DIR, "%s Results.csv" % y) for y in ("2022", "2020", "2018", "2016")})
# The app's precinct map: the state's own 2026 precincts.
BASE_ZIP = os.path.join(RAW_DIR, "2026 Precinct Map.zip")
BASE_SHP = "New_Mexico_Voting_Precinct_20260717_FGDC/NM_Voting_Precinct_VTD_20260717.shp"
# Precincts created after the state's map was drawn (July 17, 2026). Bernalillo (688-698) and San Juan (91-94, 98, 111-115) publish their own
# 2026 precinct maps: these replace those two counties' precincts on the state map (they also cut the old precincts the new ones were
# divided from; the state map still has them whole). Each county file: (zip, shapefile inside, precinct number column).
COUNTY_MAPS = {"Bernalillo": (os.path.join(RAW_DIR, "Bernalillo2026.zip"), "VotingPrecincts.shp", "VotingPrec"),
               "San Juan": (os.path.join(RAW_DIR, "SanJuan2026.zip"), "Precincts_2021.shp", "PctTxt")}
# Santa Fe County has no map of its 2026 precincts, only the list of splits (2026_Voting_Precincts.pdf: "Precinct 56 is divided to create
# Precinct 180", effective January 1, 2026). The new precinct's votes are added to the precinct it was divided from, whose shape on the
# state map is still the whole of both. (county key, new precinct) -> the precinct it was divided from.
SPLIT_PARENT = {("SANTA FE", "180"): "56", ("SANTA FE", "181"): "76", ("SANTA FE", "182"): "82", ("SANTA FE", "183"): "147",
                ("SANTA FE", "184"): "151", ("SANTA FE", "185"): "153"}
RESULTS_2026_DIR = os.path.join(RAW_DIR, "2026")
PARTIES_2026 = os.path.join(RAW_DIR, "2026 Statewide.csv")
common.FD_LAYER_NAMES["map2026"] = "2026 Map"
BASE_YEAR = "2026"   # the year whose precinct map is the app's map; every other election is carried onto it
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]   # newest first: the order the years are listed in the app
EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2026 precinct by at least this share of their union is the same precinct

CHECK_CONTESTS = ("PRS", "USS", "GOV", "ATG", "AUD", "SOS", "TRS", "CPL", "CNG", "SEN", "HSE")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "ATG": "ATG", "AUD": "AUD", "SOS": "SOS", "TRS": "TRS", "CPL": "CPL",
                  "CON": "CNG", "SEN": "SEN", "HSE": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "IND": "Independent", "OTH": "Other"}
_PARTY_CODES = {"REPUBLICAN": "REP", "REP": "REP", "DEMOCRAT": "DEM", "DEMOCRATIC": "DEM", "DEM": "DEM", "LIBERTARIAN": "LBT", "LIB": "LBT",
                "LBT": "LBT", "GREEN": "GRN", "GRN": "GRN", "INDEPENDENT": "IND", "IND": "IND", "": ""}   # (anything else, such as the
# Party for Socialism and Liberation or the Liberal Party USA, is "OTHER")
COUNTY_BY_FIPS = {"001": "Bernalillo", "003": "Catron", "005": "Chaves", "006": "Cibola", "007": "Colfax", "009": "Curry",
                  "011": "De Baca", "013": "Dona Ana", "015": "Eddy", "017": "Grant", "019": "Guadalupe", "021": "Harding",
                  "023": "Hidalgo", "025": "Lea", "027": "Lincoln", "028": "Los Alamos", "029": "Luna", "031": "McKinley",
                  "033": "Mora", "035": "Otero", "037": "Quay", "039": "Rio Arriba", "041": "Roosevelt", "043": "Sandoval",
                  "045": "San Juan", "047": "San Miguel", "049": "Santa Fe", "051": "Sierra", "053": "Socorro", "055": "Taos",
                  "057": "Torrance", "059": "Union", "061": "Valencia"}
FIPS_OF = {v: k for k, v in COUNTY_BY_FIPS.items()}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTY_BY_FIPS.values()}


def say(msg):
    print(msg, flush=True)


def _clean(s):
    return " ".join(str(s).split())


def _norm_id(text):
    """A precinct id with its spaces tidied and in capitals."""
    return _clean(text).upper()


def _county_key(name):
    """A county as the files spell it, in capitals, without accents or a "County" ending: "Doña Ana County" and "DONA ANA" are "DONA ANA"."""
    n = _clean(name).upper().replace("Ñ", "N")
    return n[:-7].strip() if n.endswith(" COUNTY") else n


def _canonical_county(name):
    k = _county_key(name)
    return _COUNTY_BY_LOWER.get(k.lower(), k.title())


def _precinct_number(label):
    """The precinct number in a 2026 results label ("PCT 001", "PRECINCT 19", "PRECINCT 1 - LORDSBURG/WEST", "12"), without zeros, or None."""
    m = re.search(r"\d+", label)
    return str(int(m.group())) if m else None


_UPPER_OK = {"II", "III", "IV"}


def _display_name(raw):
    """Names the state prints in capitals ("DEB HAALAND", "AMANDA LÓPEZ ASKIN") are put in ordinary case; others are left as they are."""
    out = []
    for w in _clean(raw).split():
        letters = "".join(ch for ch in w if ch.isalpha())
        if len(letters) > 1 and letters.isupper() and letters not in _UPPER_OK:
            w = re.sub(r"[^\W\d_]+", lambda m: m.group(0).capitalize(), w)
            w = re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), w)
        out.append(w)
    return " ".join(out)


def _top_of_ticket(name):
    """"JOE BIDEN AND KAMALA HARRIS" is "JOE BIDEN": the president and the governor are shown by the top of the ticket."""
    return re.split(r" and ", _clean(name), flags=re.I)[0]


def _party(code):
    return _PARTY_CODES.get(_clean(code).upper(), "OTHER")


def _to_num(x):
    try:
        return int(round(float(str(x).replace(",", ""))))
    except ValueError:
        return 0


# ---- 2022 and 2024: the Secretary of State's results file ---------------------------------------------------------------------------
# One row per candidate, precinct and way of voting (columns office_name, district_name, candidate_name, candidate_party_name,
# vote_channel, votes, and hierarchy_division_name_1 / _2 for the county and the precinct). A precinct's votes are the sum over its ways of
# voting. A count of fewer than 5 is withheld ("*") and counts as zero; the withheld votes are in no precinct, so they are not placed.
# The "Voter Privacy" precinct of each county holds what could not be tied to a precinct: it has no shape and is left out (reported).
_CSV_OFFICES = {"President of the United States": "PRE", "United States Senator": "USS", "Governor": "GOV", "Attorney General": "ATG",
                "Secretary of State": "SOS", "State Auditor": "AUD", "State Treasurer": "TRS", "Commissioner of Public Lands": "CPL",
                "United States Representative": "CON", "State Representative": "HSE", "State Senate": "SEN"}
_DISTRICT_OFFICES = ("CON", "HSE", "SEN")
# Write-in candidates the results file lists under a party like any other (the first three are named so in the Redistricting Data Hub's
# 2022 README; Jack A. McGrann, 9 votes in 2016's District 2, is a Republican on paper): shown as Other. Others are not marked.
_WRITE_INS = {("2022", "CON", "1"): ("Victoria L. Gonzales",), ("2022", "CON", "2"): ("Eliseo Luna",), ("2022", "CPL", ""): ("Larry E. Marker",),
              ("2016", "CON", "2"): ("Jack A. McGrann",)}


def _read_rows_csv(year):
    """[(county, precinct key, office, district, name, party, votes)] of the results file's lines for the races this app shows, one per
    candidate and precinct (the ways of voting added up)."""
    sums, party_of, lost = {}, {}, 0
    with open(RESULTS_CSV[year], encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            office = _CSV_OFFICES.get(r["office_name"])
            name = r["candidate_name"]
            if office is None or name.startswith("Total") or name in ("Yes", "No"):
                continue
            v = _to_num(r["votes"])   # "*" is 0
            number = _precinct_number(r["hierarchy_division_name_2"])
            county = _county_key(r["hierarchy_division_name_1"])
            if number is None or not county:
                lost += v
                continue
            district = str(int(re.search(r"\d+", r["district_name"]).group())) if office in _DISTRICT_OFFICES else ""
            name = _display_name(_top_of_ticket(name) if office in ("PRE", "GOV") else name)
            party = _party(r["candidate_party_name"])
            if name in _WRITE_INS.get((year, office, district), ()):
                name, party = name + " (write in)", "OTHER"
            key = (county, number, office, district, name)
            sums[key] = sums.get(key, 0) + v
            party_of[key] = party
    if lost:
        say(f"  {year}: {lost:,} votes (all races) are in the results file's Voter Privacy precincts or have no county, and are not placed")
    return [(k[0], k[1], k[2], k[3], k[4], party_of[k], v) for k, v in sums.items() if v]


# ---- 2026: the Secretary of State's workbooks -------------------------------------------------------------------------------------
# One workbook per race (the statewide offices and each U.S. House district have one workbook; each State House district its own, named
# "LGX Results Precinct (n).xlsx"), one sheet per county. A sheet has four title lines, then a header row (the race title, "Precinct", one
# column per candidate, in capitals) and a row per precinct ("PCT 001", "PRECINCT 019", ...) ending with a TOTALS row. The workbooks have
# no parties: they come from 2026 Statewide.csv (RaceName, PartyCode, AreaNum, CandidateName).
_TITLES_2026 = (("USS", re.compile(r"^UNITED STATES SENATOR$"), False), ("GOV", re.compile(r"^GOVERNOR AND LIEUTENANT GOVERNOR$"), False),
                ("SOS", re.compile(r"^SECRETARY OF STATE$"), False), ("ATG", re.compile(r"^ATTORNEY GENERAL$"), False),
                ("AUD", re.compile(r"^STATE AUDITOR$"), False), ("TRS", re.compile(r"^STATE TREASURER$"), False),
                ("CPL", re.compile(r"^COMMISSIONER OF PUBLIC LANDS$"), False),
                ("CON", re.compile(r"^UNITED STATES REPRESENTATIVE DISTRICT (\d+)$"), True),
                ("HSE", re.compile(r"^STATE REPRESENTATIVE DISTRICT (\d+)$"), True),
                ("SEN", re.compile(r"^STATE SENATOR DISTRICT (\d+)$"), True))


def _contest_2026(title):
    """(office, district) of a workbook's race title, or None for a race this app does not show."""
    t = _clean(title).upper()
    for office, pat, has_district in _TITLES_2026:
        m = pat.match(t)
        if m:
            return office, str(int(m.group(1))) if has_district else ""
    return None


def _xlsx_sheets(path):
    """Yields (sheet name, [{column letter: text}]) for every sheet of an .xlsx workbook, without openpyxl (the namespace prefix is
    ignored: these workbooks write `x:row` where Excel writes `row`)."""
    local = lambda tag: tag.rsplit("}", 1)[-1]
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")):
                shared.append("".join(t.text or "" for t in si.iter() if local(t.tag) == "t"))
        rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
        for sh in ET.fromstring(z.read("xl/workbook.xml")).iter():
            if local(sh.tag) != "sheet":
                continue
            rid = next(v for k, v in sh.attrib.items() if k.endswith("}id"))
            target = rels[rid].lstrip("/")
            rows = []
            for row in ET.fromstring(z.read(target if target.startswith("xl/") else "xl/" + target)).iter():
                if local(row.tag) != "row":
                    continue
                cells = {}
                for c in row:
                    value = None
                    for ch in c:
                        if local(ch.tag) == "v":
                            value = ch.text
                        elif local(ch.tag) == "is":
                            value = "".join(t.text or "" for t in ch.iter() if local(t.tag) == "t")
                    if value is None:
                        continue
                    if c.get("t") == "s":
                        value = shared[int(value)]
                    cells[re.match(r"[A-Z]+", c.get("r")).group()] = value
                if cells:
                    rows.append(cells)
            yield sh.get("name"), rows


def _col_order(col):
    return (len(col), col)


def _name_key(name):
    return _clean(name).upper()


def _parties_2026():
    """({(office, district, name): party code}, {(office, district, surname): [party code]}) from 2026 Statewide.csv."""
    exact, by_surname = {}, {}
    with open(PARTIES_2026, encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            race = _contest_2026("%s %s" % (r["RaceName"], r["AreaNum"]))
            if race is None:
                continue
            party = _party(r["PartyCode"])
            exact[race + (_name_key(r["CandidateName"]),)] = party
            by_surname.setdefault(race + (_name_key(r["CandidateName"]).split()[-1],), []).append(party)
    return exact, by_surname


def _read_rows_2026():
    """[(county, precinct key, office, district, name, party, votes)] of the 2026 workbooks' rows for the races this app shows."""
    exact, by_surname = _parties_2026()
    out, unknown, seen = [], set(), {}
    for fname in sorted(os.listdir(RESULTS_2026_DIR)):
        if not fname.lower().endswith(".xlsx") or fname.startswith("~$"):
            continue
        for sheet, rows in _xlsx_sheets(os.path.join(RESULTS_2026_DIR, fname)):
            county, contest, cands = _county_key(sheet), None, []
            for r in rows:
                if r.get("B") == "Precinct":   # the header row: race title, then the candidates
                    contest = _contest_2026(r.get("A", ""))
                    cands = [(col, v) for col, v in sorted(r.items(), key=lambda kv: _col_order(kv[0])) if col not in ("A", "B") and v.strip()]
                    if contest is not None:
                        seen.setdefault(contest, set()).add(fname)
                    continue
                label = _clean(r.get("B", ""))
                if contest is None or not label or label.upper() == "TOTALS":
                    continue
                number = _precinct_number(label)
                if number is None:
                    continue
                number = SPLIT_PARENT.get((county, number), number)   # a precinct with no shape is counted in the one it was divided from
                for col, name in cands:
                    votes = _to_num(r.get(col, 0))
                    if not votes:
                        continue
                    party = exact.get(contest + (_name_key(name),))
                    if party is None:
                        options = set(by_surname.get(contest + (_name_key(name).split()[-1],), []))
                        party = options.pop() if len(options) == 1 else None
                    if party is None:
                        unknown.add(contest + (name,))
                        party = "OTHER"
                    shown = _top_of_ticket(name) if contest[0] == "GOV" else name
                    out.append((county, number, contest[0], contest[1], _display_name(shown), party, votes))
    twice = sorted(k for k, v in seen.items() if len(v) > 1)
    if twice:
        say(f"  WARNING: these 2026 races are in more than one workbook (their votes are counted twice): {twice}")
    if unknown:
        say(f"  WARNING: no party in 2026 Statewide.csv for {len(unknown)} candidate(s), shown as Other: {sorted(unknown)[:8]}")
    return out


def _read_official(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) of one election. A field is
    `office|district|name`. The candidates of a race are those with votes."""
    rows = _read_rows_2026() if year == "2026" else _read_rows_csv(year)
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
    """Hands out the candidate ids (GOVDEM01) and keeps the candidate table."""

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
                             "countyfp": ["35" + FIPS_OF[c] if c in FIPS_OF else "" for c in counties], "totreg": 0.0},
                            geometry=list(geoms), crs="EPSG:4326")


def shapes_base():
    """The 2026 precinct map (the app's precinct layer): (frame lon/lat, {(COUNTY, precinct number): row}). A key that appears on several
    shapes gets its votes on the first one."""
    gdf = gpd.read_file("zip://%s!%s" % (BASE_ZIP, BASE_SHP)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    gdf = gdf[~gdf["COUNTY_NAM"].map(_canonical_county).isin(COUNTY_MAPS)]   # these counties come from their own maps below
    county = [_canonical_county(c) for c in gdf["COUNTY_NAM"]]
    names = [_precinct_number(str(p)) or _clean(p) for p in gdf["VTD_NUM"]]
    geoms = list(gdf.geometry.values)
    for cname, (zpath, shp, col) in COUNTY_MAPS.items():
        cg = gpd.read_file("zip://%s!%s" % (zpath, shp))
        cg = cg[cg.geometry.notna() & ~cg.geometry.is_empty].copy()
        cg["geometry"] = cg.geometry.make_valid()
        cg["n"] = [str(int(float(v))) for v in cg[col]]
        cg = cg.dissolve(by="n").to_crs("EPSG:4326")   # a precinct in several pieces (San Juan) becomes one shape
        county += [cname] * len(cg)
        names += list(cg.index)
        geoms += list(cg.geometry.values)
    ids = _unique(["%s %s" % (c, n) for c, n in zip(county, names)])
    index = {}
    for i, (c, n) in enumerate(zip(county, names)):
        index.setdefault((_county_key(c), n), i)
    return _shapes_frame(ids, names, county, geoms), index


def _old_shapes(year):
    """The own precinct map of an election before 2026: (frame lon/lat, {(COUNTY, precinct number): row})."""
    cfg = SHAPE_SRC[year]
    gdf = gpd.read_file("zip://%s!%s" % (cfg["zip"], cfg["shp"])).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf = gdf[[_clean(c) not in ("", "0") for c in gdf[cfg["county"]]]].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_canonical_county(c) for c in gdf[cfg["county"]]]
    names = [_clean(p) for p in gdf[cfg["name"]]]
    index = {}
    for i, (c, k) in enumerate(zip(county, gdf[cfg["key"]])):
        index.setdefault((_county_key(c), _precinct_number(str(k)) or _norm_id(k)), i)   # by number: the results file names a precinct by its number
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

    frame, index = shapes_base() if year == BASE_YEAR else _old_shapes(year)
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
    common.fd_write_report(OUT_DIR, YEARS, "New Mexico")
    common.fd_ensure_demographics("NewMexicoMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
