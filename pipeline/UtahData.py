"""UtahData: turns Utah's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python UtahData.py                    every year
    python UtahData.py 2026 2024          only those years
    python UtahData.py --county="Salt Lake" --county=Cache   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Utah/...   2024/ and 2026/ : one precinct-results CSV per county (the 2026 ones were read from the
                                             counties' PDF reports by OCR); ut_2024_gen_prec.zip (the Redistricting Data Hub's 2024
                                             precinct shapes); VistaBallotAreas_*.zip (the state's 2026 ballot areas); ut_2016/2018/2020.zip
                                             (VEST's precinct files, statewide races only); Candidate Lists/ (the statewide canvass
                                             spreadsheets that name VEST's candidates)
Writes  Election Info/Formatted Data/Utah/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (0: the maps have no registration)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2024map.csv           the same votes moved onto the 2024 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, ATG, AUD, TRS, CNG (U.S. House), SEN (State Senate), HSE (State House); district is two digits (statewide: none).
Candidate ID = contest + party code + number (GOVREP01); only unique together with contest and district.

Where the votes come from (the same sources the old utah.py used):
  2024        the county CSVs matched to the RDH 2024 shapes by county and upper-cased precinct name (no allocation).
  2026        the county CSVs matched to the state's Vista ballot areas by per-county naming rules (a precinct drawn in pieces is one
              shape), then moved onto the 2024 precincts: a precinct that kept its shape is copied, the rest are allocated.
              (There is no statewide race in 2026.)
  2016-2020   VEST's precinct files (statewide races) matched by county and precinct code, then moved the same way.
Votes are moved between maps in proportion to the voting-age population living in each overlap. The check compares the layers with
the whole of each year's results (votes of precincts with no shape included)."""
import csv
import glob
import os
import re
import struct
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
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Utah")
ELECTION_DIR = RAW_DIR   # (the pasted-in code below calls it that)
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Utah")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Utah")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_49_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_49_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "ut_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()
ZIP_PATH = os.path.join(RAW_DIR, "ut_2024_gen_prec.zip")   # the RDH 2024 precinct shapes
RESULT_DIRS = {"2024": os.path.join(RAW_DIR, "2024"), "2026": os.path.join(RAW_DIR, "2026")}
VISTA_ZIP = os.path.join(RAW_DIR, "VistaBallotAreas_8140521108018455441.zip")
BASE_YEAR = "2024"
YEARS = ["2026", "2024", "2020", "2018", "2016"]
ALL_FOLDER = "ut_2024_gen_all_prec"   # the 2024 shapes inside the RDH zip
EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2024 precinct by at least this share of their union is the same precinct


def say(msg):
    print(msg, flush=True)


# ---- code carried over from the old utah.py: results readers, VEST/canvass readers, Vista matching ----
_PARTY_CODES = {"REPUBLICAN": "REP", "REP": "REP", "DEMOCRATIC": "DEM", "DEM": "DEM", "LIBERTARIAN": "LBT", "LIB": "LBT",
                "CONSTITUTION": "CON", "CON": "CON", "GREEN": "GRN", "GRN": "GRN", "INDEPENDENT AMERICAN": "IAP", "IAP": "IAP", "UNITED UTAH": "UUP",
                "UTAH FORWARD": "FWD", "FWD": "FWD", "UNAFFILIATED": "UNA", "UNA": "UNA", "NONPARTISAN": "UNA", "": ""}
_PARTY_NAMES = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "CON": "Constitution", "GRN": "Green",
                "IAP": "Independent American", "UUP": "United Utah", "FWD": "Utah Forward", "UNA": "Unaffiliated", "OTHER": "other"}
_PARTY_LETTERS = {"DEM": "D", "REP": "R", "LBT": "L", "CON": "C", "GRN": "G", "IAP": "IAP", "UUP": "UUP", "FWD": "UF", "UNA": "U",
                  "OTHER": "O"}
_YEAR_DATA = {}
# A governor's ticket is one candidate line in the 2024 results ("SPENCER J. COX DEIDRE M. HENDERSON"); it is shown by the governor.
_TICKETS = {"SPENCER J. COX DEIDRE M. HENDERSON": "Spencer J. Cox", "BRIAN SMITH KING REBEKAH CUMMINGS": "Brian Smith King",
            "PHIL LYMAN NATALIE CLAWSON": "Phil Lyman", "J. ROBERT LATHAM BARRY EVAN SHORT": "J. Robert Latham",
            "TOMMY WILLIAMS ARCHIE A. WILLIAMS III": "Tommy Williams", "TOM TOMENY WILLIAM LANSING TAYLOR": "Tom Tomeny",
            "CHARLIE TAUTUAA SYLVIA MIERA FISK": "Charlie Tautuaa"}
# Candidates whose 2026 report prints no party (Weber's report prints none at all; Unaffiliated candidates elsewhere print "UNA" or
# nothing). Lesser, Wilcox, Sawyer, Wessman and Belmont are taken from their 2024 results; Alvey, Mittendorf and Choberka are not
# in the 2024 files: each is the only other candidate in a race against a major-party candidate, so they are read as the other major
# party (to be confirmed against the Lieutenant Governor's 2026 candidate list).
_PARTY_FIXES = {("HSE", "10", "Rosemary T Lesser"): "DEM", ("HSE", "10", "Jim Alvey"): "REP",
                ("HSE", "7", "Ryan D. Wilcox"): "REP", ("HSE", "7", "Bianca Mittendorf"): "DEM",
                ("HSE", "9", "Jake Sawyer"): "REP", ("HSE", "9", "Angela Choberka"): "DEM",
                ("HSE", "64", "Alan Wessman"): "UUP",
                # Unaffiliated (the reports print "UNA" or nothing for them)
                ("CON", "1", "Elias Henry Montgomery"): "UNA", ("CON", "2", "Robert M. Moesinger"): "UNA",
                ("CON", "3", "Adonis Hooslyn"): "UNA", ("CON", "3", "Ayden Scott"): "UNA", ("CON", "4", "Steven Burt"): "UNA",
                ("HSE", "38", "Sergio Sotelo"): "UNA", ("HSE", "3", "Patrick Belmont"): "UNA"}
WRITE_IN_SHARE = 0.02   # a named write-in candidate with less than this share of a race's votes is counted in "Write-in"
_WRITE_IN = re.compile(r"write.?in|scatter|invalid", re.I)
# Utah's counties in alphabetical order: the county number of the state's ballot-area file (CountyID) is the position in this list.
COUNTY_NAMES = ["BEAVER", "BOX ELDER", "CACHE", "CARBON", "DAGGETT", "DAVIS", "DUCHESNE", "EMERY", "GARFIELD", "GRAND", "IRON", "JUAB",
                "KANE", "MILLARD", "MORGAN", "PIUTE", "RICH", "SALT LAKE", "SAN JUAN", "SANPETE", "SEVIER", "SUMMIT", "TOOELE", "UINTAH",
                "UTAH", "WASATCH", "WASHINGTON", "WAYNE", "WEBER"]



def _clean(s):
    return " ".join(str(s).split())


def _norm_id(text):
    """A precinct id with its spaces tidied and in capitals, so "Beaver 1" and "BEAVER  1" are one precinct."""
    return _clean(text).upper()


def _county_key(name):
    """A county as the map spells it: "Box Elder County" and "BOX ELDER" are "BOX ELDER"."""
    n = _clean(name).upper()
    return n[:-7].strip() if n.endswith(" COUNTY") else n


def _map_precinct(year, county, precinct):
    """The precinct id of an official results line. 2024's is matched to the RDH map by its upper-cased name. 2026's is kept as the
    county printed it (_vista_shapes finds its shapes); the Kane report's "13OR" is read as "130R" by the OCR."""
    p = _clean(precinct)
    if year == "2026":
        return "13OR" if (county, p) == ("KANE", "130R") else p
    return _norm_id(p)


_STATEWIDE_TITLES = {"uspresident": "PRE", "ussenate": "USS", "governor": "GOV", "attorneygeneral": "ATG", "stateauditor": "AUD",
                     "statetreasurer": "TRE"}   # keyed by the title's letters only
# the scanned reports lose some spaces ("U.S.House District 3"), so the spaces are optional
_DISTRICT_TITLES = (("CON", re.compile(r"^U\.?\s*S\.?\s*House(?:\s*of\s*Representatives)?\s*(?:District)?\s*#?\s*(\d+)\s*$", re.I)),
                    ("SEN", re.compile(r"^(?:Utah\s*)?State\s*Senate\s*(?:District)?\s*#?\s*(\d+)\s*(?:\(.*\))?\s*$", re.I)),
                    ("HSE", re.compile(r"^(?:Utah\s*)?State\s*House\s*(?:District)?\s*#?\s*(\d+)\s*(?:\(.*\))?\s*$", re.I)))


def _contest(title):
    """(office code, district) of a contest title, or None for a contest this app does not show (judges, school boards, ballot
    questions, county and local races)."""
    t = _clean(title)
    letters = re.sub(r"[^a-z]", "", t.lower())
    if letters in _STATEWIDE_TITLES:
        return _STATEWIDE_TITLES[letters], ""
    for office, pattern in _DISTRICT_TITLES:
        m = pattern.match(t)
        if m:
            return office, str(int(m.group(1)))
    return None


_UPPER_OK = {"II", "III", "IV"}


def _display_name(raw):
    """"Last, First" as "First Last"; names the state prints in capitals ("SPENCER J. COX") are put in ordinary case."""
    n = _clean(raw)
    if "," in n:
        last, first = [x.strip() for x in n.split(",", 1)]
        n = first + " " + last
    out = []
    for w in n.split():
        letters = re.sub(r"[^A-Za-z]", "", w)
        if len(letters) > 1 and letters.isupper() and letters not in _UPPER_OK:
            w = re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), w)
            w = re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), w)
        out.append(w)
    return " ".join(out)


def _letters(s):
    return re.sub(r"[^A-Z]", "", s.upper())


_PARTY_PREFIXES = ("REP", "DEM", "LIB", "CON", "UNA", "FWD", "GRN")


def _canonical_name(known, raw):
    """A candidate's name as the other counties spell it. The scanned 2026 reports lose spaces and sometimes glue the party code in
    front ("CONCASSIEEASLEY"); `known` maps a name's letters to its spelling with spaces."""
    n = _clean(raw)
    L = _letters(n)
    if L in known:
        return known[L]
    for pre in _PARTY_PREFIXES:
        if L.startswith(pre) and L[len(pre):] in known:
            return known[L[len(pre):]]
    for kl, kn in known.items():
        if len(kl) >= 6 and len(L) >= len(kl) and (L.endswith(kl) or L.startswith(kl)):
            return kn
    return n


def _candidate_name(office, raw):
    n = _clean(raw)
    if _WRITE_IN.search(n):
        return "Write-in"
    if n.upper() in _TICKETS:
        return _TICKETS[n.upper()]
    if office == "PRE" and " / " in n:
        n = n.split(" / ")[0]
    return _display_name(n)


def _read_rows(year):
    """[(county, precinct, office, district, name, party, is_write_in, votes)] of one election's candidate lines for the races this
    app shows. A party is "" when the line does not say."""
    if year in VEST_YEARS:
        return _read_rows_vest(year)
    out = []
    for path in sorted(glob.glob(os.path.join(RESULT_DIRS[year], "*_precinct_results.csv"))):
        with open(path, encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                if r.get("kind", "cand") != "cand":
                    continue
                contest = _contest(r["contest"])
                if contest is None:
                    continue
                precinct = _clean(r["precinct"])
                if re.search(r"\btotal\b|cumulative", precinct, re.I):
                    continue   # the Salt Lake workbook's total rows
                county = _county_key(r["county"])
                txt = str(r["votes"]).strip().replace(",", "")
                if not txt.isdigit():
                    continue
                option = _clean(r["option"])
                if re.search(r"over\s*votes|under\s*votes|vervotes|not assigned|^total\b", option, re.I):
                    continue
                party = _PARTY_CODES.get(_clean(r["party"]).upper().replace(" PARTY", ""), "")
                m = re.match(r"^(REP|DEM|LIB|CON|UNA|FWD|IAP|GRN)\s+(\S.*)$", option)   # a party code glued on by the scanner
                if m:
                    option = m.group(2)
                    party = party or _PARTY_CODES[m.group(1)]
                out.append((county, _map_precinct(year, county, precinct), contest[0], contest[1], option, party,
                            str(r.get("is_write_in", "")).lower() == "true", int(txt)))
    return out


# ---- 2016, 2018 and 2020: the VEST precinct files (statewide races only) ---------------------------------------------------------
# The statewide races come from VEST's (Voting and Election Science Team) precinct files, ut_2016.zip, ut_2018.zip and ut_2020.zip in
# Election Info/Utah: each is that election's own precinct map with the statewide races' votes (columns like G16PRERTRU: the election,
# the office, the party letter and the first three letters of the candidate's surname). They have no U.S. House or legislative races,
# so this app has none for these years. The candidates' full names and parties come from the Lieutenant Governor's statewide canvass spreadsheets in
# Election Info/Utah/Candidate Lists (VEST has only the surname's first letters).
VEST_YEARS = ("2016", "2018", "2020")
VEST_ZIPS = {y: os.path.join(ELECTION_DIR, "ut_%s.zip" % y) for y in VEST_YEARS}
CANVASS_FILES = {"2016": "2016-GE-Canvass-2.xlsx", "2018": "2018-General-Election-Canvass.xlsx",
                 "2020": "2020-General-Election-Statewide-Canvass.xlsx"}
_VEST_OFFICES = ("PRE", "USS", "GOV", "ATG", "AUD", "TRE")
_VEST_PARTY_LETTERS = {"R": "REP", "D": "DEM", "L": "LIB", "C": "CON", "A": "IAP", "G": "GRN"}   # I (independent) and U can be several
_CAND_PARTY = re.compile(r"^(.*?)\s*\(\s*([A-Za-z\-]+)\s*\)\s*$", re.S)
def _col_num(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def _xlsx_sheets(path):
    """[(sheet name, [{column letters: text}])] of an .xlsx file, read with the standard library only (empty cells are left out)."""
    main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rid = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    sheets = []
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(main + "si"):
                shared.append("".join(t.text or "" for t in si.iter(main + "t")))
        rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
        for s in ET.fromstring(z.read("xl/workbook.xml")).find(main + "sheets"):
            target = rels[s.get(rid)]
            member = target.lstrip("/") if target.startswith("/") else "xl/" + target
            rows = []
            for row in ET.fromstring(z.read(member)).iter(main + "row"):
                cells = {}
                for c in row.findall(main + "c"):
                    col = re.match(r"[A-Z]+", c.get("r")).group(0)
                    v = c.find(main + "v")
                    if c.get("t") == "inlineStr":
                        cells[col] = "".join(t.text or "" for t in c.iter(main + "t"))
                    elif v is not None and v.text is not None:
                        cells[col] = shared[int(v.text)] if c.get("t") == "s" else v.text
                rows.append(cells)
            sheets.append((s.get("name"), rows))
    return sheets


def _read_dbf(zip_path, member):
    """[{field: text}] of a .dbf file inside a zip (VEST's attribute table), without geopandas."""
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
            d[name] = rec[p:p + length].decode("latin-1").strip()
            p += length
        rows.append(d)
    return rows


def _num(x):
    try:
        return int(round(float(str(x).replace(",", ""))))
    except ValueError:
        return 0


def _split_party(header):
    """(name, party code) of a candidate's heading: "CHRIS STEWART (REP)", or a party code glued in front ("CON DANIEL CUMMINGS");
    the party is "" when the heading has none."""
    t = _clean(header)
    m = _CAND_PARTY.match(t)
    if m:
        return m.group(1).strip(), m.group(2).upper()
    m = re.match(r"^(REP|DEM|LIB|CON|UNA|FWD|IAP|GRN|UUP)\s+(\S.*)$", t)
    return (m.group(2), m.group(1)) if m else (t, "")


def _canvass_tables(year):
    """[([candidate heading, state total], ...)] of every results table in the year's statewide canvass spreadsheet (a table starts
    at a row whose first cell is "County"; the totals are added up from the county rows below it)."""
    out = []
    for _, rows in _xlsx_sheets(os.path.join(ELECTION_DIR, "Candidate Lists", CANVASS_FILES[year])):
        for i, r in enumerate(rows):
            if r.get("A", "").strip() != "County":
                continue
            cols = [c for c in sorted(r, key=lambda c: _col_num(c)) if c != "A" and r[c].strip()]
            totals = dict.fromkeys(cols, 0.0)
            for rr in rows[i + 1:]:
                a = rr.get("A", "").strip()
                if not a or "total" in a.lower():
                    break
                for c in cols:
                    totals[c] += _num(rr.get(c, 0))
            out.append([(_clean(r[c]), totals[c]) for c in cols])
    return out


_CANVASS_CACHE = {}


def _canvass(year):
    """({a name's letters: its spelling}, {a name's letters: party code}, [(name, party, state total)] of the candidates with a party)
    from the statewide canvass spreadsheet. A president's or governor's ticket is the first name; write-ins have the party WRITE-IN."""
    if year not in _CANVASS_CACHE:
        names, parties, cands = {}, {}, []
        for table in _canvass_tables(year):
            for head, total in table:
                name, party = _split_party(head)
                if not party:
                    continue
                full = name
                name = name.split(",")[0].replace('"', "").strip()   # a ticket is shown by its first name
                names[_letters(name)] = name
                parties[_letters(name)] = party
                cands.append((name, party, total, full))
        _CANVASS_CACHE[year] = (names, parties, cands)
    return _CANVASS_CACHE[year]


def _vest_candidates(year, columns, rows):
    """{VEST column: (office, name, party code)} for the statewide races of a VEST file. A column is matched to the canvass candidate
    whose name has a word starting with the column's three surname letters and whose state total is closest to the column's sum."""
    _, _, cands = _canvass(year)
    sums = {c: sum(_num(r.get(c, 0)) for r in rows) for c in columns}
    out, used = {}, set()
    parsed = []
    for col in columns:
        m = re.match(r"^G\d\d([A-Z]{3})([A-Z])([A-Z]*)$", col)
        if m and m.group(1) in _VEST_OFFICES:
            parsed.append((col, m.group(1), m.group(2), m.group(3)))

    def closeness(c, col):
        return abs(c[2] - sums[col]) / max(sums[col], 1)

    def party_ok(c, letter):
        want = _VEST_PARTY_LETTERS.get(letter)
        return c[1] == want if want else c[1] not in ("REP", "DEM", "LIB", "CON", "IAP", "GRN")

    # first pass: the surname's letters and the party agree and the totals are within 2%
    for col, office, letter, sur in sorted(parsed, key=lambda p: -sums[p[0]]):
        words = lambda c: [_letters(w) for w in c[0].split()]
        pool = [c for c in cands if id(c) not in used and party_ok(c, letter) and any(w.startswith(sur) for w in words(c))
                and closeness(c, col) < 0.02]
        if pool:
            c = min(pool, key=lambda c: closeness(c, col))
            used.add(id(c))
            out[col] = (office, c[0], c[1])
    # second pass: the totals alone (a surname VEST shortened, such as "de la Fuente" as "DEL")
    for col, office, letter, sur in parsed:
        if col in out:
            continue
        pool = [c for c in cands if id(c) not in used and party_ok(c, letter) and closeness(c, col) < 0.01]
        if pool:
            c = min(pool, key=lambda c: closeness(c, col))
            used.add(id(c))
            out[col] = (office, c[0], c[1])
        else:
            print(f"{year}: VEST column {col} matches no canvass candidate (shown by its surname letters)")
            out[col] = (office, sur.title(), _VEST_PARTY_LETTERS.get(letter, "UNA"))
    return out


def _vest_precinct_rows(year):
    """The VEST attribute table: [{field: text}] of the year's precincts."""
    return _read_dbf(VEST_ZIPS[year], "ut_%s.dbf" % year)


def _read_rows_vest(year):
    """The VEST years' candidate lines in the shape _read_rows gives the others: [(county, precinct, office, district, name, party,
    is_write_in, votes)]. Only the statewide races: VEST's columns."""
    out = []
    vest = _vest_precinct_rows(year)
    columns = [c for c in vest[0] if re.match(r"^G\d\d[A-Z]{3}[A-Z]", c)]
    names = _vest_candidates(year, columns, vest)
    for r in vest:
        county, precinct = _county_key(r["COUNTY"]), _norm_id(r["PRECINCT"])
        for col, (office, name, party) in names.items():
            v = _num(r.get(col, 0))
            if v:
                out.append((county, precinct, office, "", name, _PARTY_CODES.get(party, ""), False, v))   # the canvass's LIB is this app's LBT
    return out


def _read_official(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) of one election's official CSVs. A field is
    `office|district|name`."""
    rows = _read_rows(year)
    known = {}   # (office, district) -> {letters: spelling}; the most common spelling that has spaces
    spelled = {}
    for county, precinct, office, district, raw, party, wi, v in rows:
        n = _clean(raw)
        if " " in n and not _WRITE_IN.search(n):
            spelled.setdefault((office, district), {}).setdefault(_letters(n), {}).setdefault(n, 0)
            spelled[(office, district)][_letters(n)][n] += 1
    for k, d in spelled.items():
        # a spelling that is another one with something glued on its front or back ("DEMKENTS.UDELL" and "KENTSUDELL") is that one
        roots = [L for L in d if not any(o != L and len(o) >= 6 and (L.endswith(o) or L.startswith(o)) for o in d)]
        known[k] = {L: max(d[L], key=d[L].get) for L in roots}
    named = []
    for county, precinct, office, district, raw, party, wi, v in rows:
        if year == "2026" and not _WRITE_IN.search(raw):
            raw = _canonical_name(known.get((office, district), {}), raw)
        named.append((county, precinct, office, district, _candidate_name(office, raw), party, wi, v))
    totals, race_totals, parties, flagged = {}, {}, {}, set()
    for county, precinct, office, district, name, party, wi, v in named:
        fld = "%s|%s|%s" % (office, district, name)
        totals[fld] = totals.get(fld, 0) + v
        race_totals[(office, district)] = race_totals.get((office, district), 0) + v
        if wi:
            flagged.add(fld)
        if party and party != "UNA":
            parties.setdefault(fld, {}).setdefault(party, 0)
            parties[fld][party] += v + 1
    precincts, cands = {}, {}
    for county, precinct, office, district, name, party, wi, v in named:
        fld = "%s|%s|%s" % (office, district, name)
        if name != "Write-in" and fld in flagged and totals[fld] < WRITE_IN_SHARE * race_totals[(office, district)]:
            name = "Write-in"
            fld = "%s|%s|Write-in" % (office, district)
        votes = precincts.setdefault((county, precinct), {})
        votes[fld] = votes.get(fld, 0.0) + v
        lst = cands.setdefault((office, district), [])
        if fld not in [c[0] for c in lst]:
            p = "OTHER" if name == "Write-in" else _PARTY_FIXES.get((office, district, name)) or (
                max(parties[fld], key=parties[fld].get) if fld in parties else "UNA")
            lst.append((fld, name, p))
    for lst in cands.values():
        # a name the scanner garbled that got one vote or none is dropped (the real candidates have hundreds); write-ins stay
        lst[:] = [c for c in lst if c[1] == "Write-in" or totals.get(c[0], 0) > 1]
        lst.sort(key=lambda c: c[1] == "Write-in")   # write-ins last
    nameless = sorted(f for lst in cands.values() for f, n, p in lst if p == "UNA" and f not in flagged and f not in parties and tuple(f.split("|")) not in _PARTY_FIXES)
    if nameless and year == "2026":
        print(f"{year}: {len(nameless)} candidates have no party in the reports (shown as unaffiliated), e.g. " + "; ".join(nameless[:6]))
    return precincts, cands


def _shp_uri(folder):
    return "zip://%s!%s/%s.shp" % (ZIP_PATH, folder, folder)


def _year_data(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}, {field: votes in the whole state}) of one
    election, read once."""
    if year in _YEAR_DATA:
        return _YEAR_DATA[year]
    precincts, cands = _read_official(year)
    totals = {}
    for votes in precincts.values():
        for fld, v in votes.items():
            totals[fld] = totals.get(fld, 0.0) + v
    _YEAR_DATA[year] = (precincts, cands, totals)
    return _YEAR_DATA[year]


# ---- Matching the 2026 reports' precincts to the VistaBallotAreas map -----------------------------------------------------------
# A Vista id is the county number, the precinct's code and, for a precinct drawn in pieces, ":" and the piece ("01BV04:1", "3SMI7:I",
# "26-100", "2101:2"). A report names its precincts in the county's own way: often the same code ("11 CC 12" is "11CC12"), sometimes
# a number and a name ("0402 Scofield" is "0402", "2101 Annabella" is "2101:1" and "2101:2"), sometimes only a name. _vista_target
# turns a report's precinct into how the map spells it (without the county number); _vista_shapes finds its shapes: an exact match
# first (a piece), otherwise the pieces of that precinct no other precinct has claimed. Precincts the report never names (federal-only
# and provisional precincts have no shape) stay out.

_SANPETE_CODES = {"FAIRVIEW": "FRV", "FOUNTAIN": "FTG", "STERLING": "STR"}
_PIUTE = {"MARYSVALE": "1", "CIRCLEVILE": "2", "CIRCLEVILLE": "2", "JUNCTION": "3", "KINGSTON": "4", "GREENWICH": "5"}


def _nk(s):
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def _fk(s):
    """A Vista id's letters, digits and ":" in capitals (the ":" tells a precinct's piece from its code)."""
    return re.sub(r"[^A-Z0-9:]", "", s.upper())


def _strip_county(s, number):
    for pre in ("%02d" % number, str(number)):
        if s.startswith(pre) and len(s) > len(pre):
            return s[len(pre):].lstrip(" -")
    return s


def _vista_target(county, precinct):
    """(mode, value): "exact" (a Vista id without its county number; its piece is part of it unless it has none), "letters" (the
    precinct's Vista code starts with these letters), or "numbered" ((first letter, number): the code is letters and that number)."""
    number = COUNTY_NAMES.index(county) + 1
    p = precinct
    first = p.split()[0] if p.split() else p
    if county in ("CARBON", "SEVIER", "WASATCH", "DAGGETT"):
        return "exact", _strip_county(first, number)
    if county == "RICH":   # "17-1B" is the map's "17-1:B"
        m = re.match(r"^\d+-(\d+)([A-Z])$", p)
        if m:
            return "exact", m.group(1) + ":" + m.group(2)
    if county == "EMERY":
        return "exact", str(int(first[2:])) if first[2:].isdigit() else first
    if county == "PIUTE":
        return "exact", _PIUTE.get(_nk(p), p)
    if county == "WAYNE":
        return "letters", _nk(_strip_county(p, number))[:2]
    if county in ("UINTAH", "MILLARD", "GARFIELD"):
        name = _strip_county(p, number)
        m = re.match(r"^(\S).*?(\d+)$", name)
        return ("numbered", (m.group(1).upper(), int(m.group(2)))) if m else ("exact", name)
    if county == "JUAB":   # "Eureka #3" is EU3, "Rocky Ridge #1:U1" is RR1:U1
        m = re.match(r"^(.+?)\s*#(\d+)(?::(\w+))?$", p)
        if m:
            words = m.group(1).split()
            code = "".join(w[0] for w in words).upper() if len(words) > 1 else _nk(words[0])[:2]
            return "exact", code + m.group(2) + (":" + m.group(3) if m.group(3) else "")
    if county == "SANPETE":
        name = _strip_county(p, number).split(",")[0]   # "Spring City U, Wales U" is its first part
        if name.upper().startswith("SOUTH SANPETE"):
            return "exact", "SS:U"
        words = name.split()
        if len(words) > 1 and len(words[0]) <= 2:
            words = [words[0] + words[1]] + words[2:]
        head = _SANPETE_CODES.get(_nk(words[0]), _nk(words[0])[:3]) if words else ""
        digits = "".join(w for w in words[1:] if w.isdigit())
        tail = "".join("M" if w.upper() in ("CITY", "TOWN") else w.upper() for w in words[1:] if not w.isdigit())
        return "exact", head + ":" + digits + tail
    return "exact", _strip_county(p, number)


def _vista_shapes(county, precincts, vista_ids):
    """{precinct: [indexes into vista_ids]} for the precincts of one county's 2026 report. vista_ids are the county's Vista ids."""
    number = COUNTY_NAMES.index(county) + 1
    stripped = [_strip_county(v, number) for v in vista_ids]
    full = {}
    base = {}
    for i, s in enumerate(stripped):
        full.setdefault(_fk(s), []).append(i)
        base.setdefault(_nk(s.split(":")[0]), []).append(i)
    claimed, out = set(), {}
    targets = {p: _vista_target(county, p) for p in precincts}
    for p, (mode, val) in targets.items():   # exact matches first
        if mode == "exact" and _fk(val) in full:
            hit = [i for i in full[_fk(val)] if i not in claimed]
            if hit:
                out[p] = hit
                claimed.update(hit)
    for p, (mode, val) in targets.items():
        if p in out:
            continue
        if mode == "exact":
            cand = base.get(_nk(val.split(":")[0]), [])
        elif mode == "letters":
            cand = [i for k, idx in base.items() if k.startswith(val) for i in idx]
        else:
            letter, num = val
            cand = []
            for k, idx in base.items():
                m = re.match(r"^([A-Z]+)(\d+)$", k)
                if m and m.group(1)[0] == letter and int(m.group(2)) == num:
                    cand.extend(idx)
        if not cand and county == "IRON" and mode == "exact":   # Iron's "CC 1" and "CC 2" are the map's CC11 and CC21
            cand = base.get(_nk(val) + "1", [])
        cand = [i for i in cand if i not in claimed]
        if cand:
            out[p] = cand
            claimed.update(cand)
    return out


# ============================================================================
# Standard-format layer
# ============================================================================
CHECK_CONTESTS = ("PRS", "USS", "GOV", "ATG", "AUD", "TRS", "CNG", "SEN", "HSE")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "ATG": "ATG", "AUD": "AUD", "TRE": "TRS", "CON": "CNG", "SEN": "SEN", "HSE": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "CON": "Constitution", "GRN": "Green",
              "IAP": "Independent American", "UUP": "United Utah", "FWD": "Utah Forward", "UNA": "Unaffiliated", "OTH": "Other"}
COUNTY_BY_FIPS = {"%03d" % (2 * i + 1): n.title() for i, n in enumerate(COUNTY_NAMES)}
FIPS_OF = {v: k for k, v in COUNTY_BY_FIPS.items()}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTY_BY_FIPS.values()}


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
    return gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": counties,
                             "countyfp": ["49" + FIPS_OF[c] if c in FIPS_OF else "" for c in counties], "totreg": 0.0},
                            geometry=list(geoms), crs="EPSG:4326")


def shapes_2024():
    """The RDH 2024 precinct map (the app's precinct layer): (frame lon/lat, {(COUNTY, PRECINCT): row}). A key that appears on several
    shapes gets its votes on the first one."""
    gdf = gpd.read_file("zip://%s!%s/%s.shp" % (ZIP_PATH, ALL_FOLDER, ALL_FOLDER)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf = gdf[[_clean(c) not in ("", "0") for c in gdf["COUNTY"]]].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_county_key(c).title() for c in gdf["COUNTY"]]
    names = [_clean(p) for p in gdf["PRECINCT"]]
    ids = _unique([str(u) for u in gdf["UNIQUE_ID"]])
    index = {}
    for i, k in enumerate(zip([c.upper() for c in county], [_norm_id(p) for p in names])):
        index.setdefault(k, i)
    return _shapes_frame(ids, names, county, gdf.geometry.values), index


def _vest_shapes(year):
    """VEST's precinct map of 2016, 2018 or 2020, one shape per (county, precinct) (pieces joined): (frame, {(COUNTY, PRECINCT): row})."""
    gdf = gpd.read_file("zip://%s!ut_%s.shp" % (os.path.join(RAW_DIR, "ut_%s.zip" % year), year)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    groups, label = {}, {}
    for county, precinct, geom in zip(gdf["COUNTY"], gdf["PRECINCT"], gdf.geometry.values):
        if _clean(county):
            key = (_county_key(county), _norm_id(precinct))
            groups.setdefault(key, []).append(geom)
            label.setdefault(key, _clean(precinct))
    keys = list(groups)
    ids = ["%s %s" % (k[0].title(), label[k]) for k in keys]
    frame = _shapes_frame(_unique(ids), [label[k] for k in keys], [k[0].title() for k in keys], [_union(groups[k]) for k in keys])
    return frame, {k: i for i, k in enumerate(keys)}


def _vista_frame(precincts):
    """The 2026 precincts of the results as shapes of the Vista ballot-area map: (frame lon/lat, {(COUNTY, precinct): row})."""
    gdf = gpd.read_file("zip://%s!VistaBallotAreas.shp" % VISTA_ZIP)
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True).to_crs("EPSG:4326")
    gdf["geometry"] = gdf.geometry.make_valid()
    shapes = list(gdf.geometry.values)
    by_county = {}
    for i, (cid, vid) in enumerate(zip(gdf["CountyID"], gdf["VistaID"])):
        by_county.setdefault(COUNTY_NAMES[int(cid) - 1], []).append((i, str(vid)))
    keys, geoms = [], []
    for county in COUNTY_NAMES:
        names = sorted({p for c, p in precincts if c == county})
        if not names or county not in by_county:
            continue
        ids = by_county[county]
        found = _vista_shapes(county, names, [v for _, v in ids])
        for name in names:
            if name in found:
                keys.append((county, name))
                geoms.append(_union([shapes[ids[k][0]] for k in found[name]]))
    frame = _shapes_frame(_unique(["%s %s" % (c.title(), p) for c, p in keys]), [p for c, p in keys], [c.title() for c, p in keys], geoms)
    return frame, {k: i for i, k in enumerate(keys)}


def read_year(year):
    """(sets, candidate frame, reference county totals) of one election. Each set is {"name", "shapes" (lon/lat), "votes", "direct"}:
    `direct` sets are on the 2024 precincts themselves (their votes are copied to the 2024 map); the others are allocated."""
    t0 = time.time()
    precincts, cands = _year_data(year)[:2]
    reg = Registry()
    cid_of = {}
    order = lambda c: (c[1] == "Write-in", c[2] != "DEM", c[2] != "REP", c[1])
    for (office, district), lst in sorted(cands.items()):
        contest, dist = OFFICE_CONTEST[office], ("%02d" % int(district) if district else "")
        for fld, name, party in sorted(lst, key=order):
            cid_of[fld] = (contest, dist, reg.cid(contest, dist, name, party))
    rows = [(k[0].title(), cid_of[f][0], cid_of[f][2], v) for k, vs in precincts.items() for f, v in vs.items() if f in cid_of]
    ref = pd.DataFrame(rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()

    def long(pairs, ids):
        rows = [(ids[i], cid_of[f][0], cid_of[f][1], cid_of[f][2], v) for i, votes in pairs for f, v in votes.items() if v and f in cid_of]
        out = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
        return out.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()

    if year == BASE_YEAR:
        frame, index = shapes_2024()
        direct = True
    elif year == "2026":
        frame, index = _vista_frame(precincts)
        direct = False
    else:
        frame, index = _vest_shapes(year)
        direct = False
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
    sets = [{"name": "", "shapes": frame, "votes": long(pairs, ids), "direct": direct}]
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
    common.fd_write_report(OUT_DIR, YEARS, "Utah")
    common.fd_ensure_demographics("UtahMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
