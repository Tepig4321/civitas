"""ArizonaData: turns Arizona's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python ArizonaData.py                    every year
    python ArizonaData.py 2024 2022          only those years
    python ArizonaData.py --county=Pima --county="Santa Cruz"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Arizona/...   <year>/<County>_<year>_precincts.csv (the counties' own results turned into one CSV per county:
                                             2016-2020 from the county files and the state's XML, 2024 from the counties' canvass reports),
                                             az_2024_gen_prec.zip (the Redistricting Data Hub's 2024 precinct shapes and README: candidate
                                             names and parties), az_2022_gen_prec.zip (RDH 2022: shapes and the votes of 2022),
                                             az_2016/2018/2020.zip (VEST's precinct maps),
                                             2026Results.xlsx (the Secretary of State's 2026 precinct results) and az_2026_precincts.zip
                                             (the 2026 precinct map: the counties' own 2026 maps where we have them, the 2024 shapes for
                                             the other counties; PRECINCTNA is the results' spelling of the precinct)
Writes  Election Info/Formatted Data/Arizona/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (0: the maps have no registration)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2026map.csv           the same votes moved onto the 2026 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, SOS, ATG, TRS (treasurer), SPI, STM (mine inspector), CNG (U.S. House), SEN (State Senate), HSE (State House; two
seats a district, a party's votes are summed); district is two digits (statewide: none). Candidate ID = contest + party code + number
(GOVREP01); only unique together with contest and district.

Where the votes come from (the same sources the old arizona.py used):
  2026        2026Results.xlsx (one statewide file, precinct level) matched to az_2026_precincts.zip by county and precinct name (no
              allocation: that is the app's map). A candidate with a name-based Choice ID is a declared write-in. Races: governor, secretary of state, attorney general, treasurer, superintendent, mine
              inspector, U.S. House, State Senate, State House (no president or U.S. Senate in 2026). Corporation Commission, judges,
              propositions and local contests are not read. A precinct with no shape in the map (Mohave's "Non-Resident Property Owners")
              only carries local votes, so nothing is lost.
  2024        the county CSVs matched to the RDH 2024 shapes by county and precinct, then moved onto the 2026 precincts.
  2022        the RDH 2022 file's own vote columns on its own map, moved onto the 2026 precincts.
  2016-2020   the county CSVs matched to VEST's precinct map of that year (by county and precinct number), moved onto the 2026 precincts.
Moving votes: a precinct that kept its shape is copied; the rest are allocated in proportion to the voting-age population living in
each overlap. The check compares the layers with the whole of each year's results (votes of precincts with no shape included)."""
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
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Arizona")
ELECTION_DIR = RAW_DIR   # (the pasted-in code below calls it that)
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Arizona")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Arizona")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_04_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_04_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "az_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()
ZIP_PATH = os.path.join(RAW_DIR, "az_2024_gen_prec.zip")   # the RDH 2024 precinct shapes
# The app's precinct map, az_2026_precincts.zip: the counties' own 2026 maps (Maricopa, Pima, Pinal, Coconino, Navajo, Graham) and the RDH
# 2024 shapes for the other counties (whose precinct lists match the 2026 results). It has the RDH layout (UNIQUE_ID, COUNTY_NAM).
BASE_ZIP = os.path.join(RAW_DIR, "az_2026_precincts.zip")
BASE_SHP = "az_2026_precincts.shp"
common.FD_LAYER_NAMES["map2026"] = "2026 Map"


def say(msg):
    print(msg, flush=True)


# ---- code carried over from the old arizona.py: results readers, README candidates, VEST/RDH matching ----
RESULT_DIRS = {y: os.path.join(ELECTION_DIR, y) for y in ("2016", "2018", "2020", "2024")}
BASE_YEAR = "2026"   # the year whose precinct map is the app's map; every other election is carried onto it
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]   # newest first: the order the years are listed in the app
ELECTION_DATES = {"2016": "Nov. 8, 2016", "2018": "Nov. 6, 2018", "2020": "Nov. 3, 2020", "2022": "Nov. 8, 2022",
                  "2024": "Nov. 5, 2024", "2026": "Nov. 3, 2026"}
XLSX_YEARS = {"2026": os.path.join(ELECTION_DIR, "2026Results.xlsx")}   # the elections whose votes are one statewide results workbook
# The elections other than 2026 are carried from their own precinct maps onto the 2026 map: a precinct that kept its shape is copied, the
# others are allocated by overlapping area. 2022's map is the RDH 2022 file, which also holds that election's votes (its columns, read
# with _read_dbf; see _read_rows_dbf).
SHAPE_YEARS = {
    # 2024: the RDH 2024 shapes (the votes are the county CSVs, matched to them by county and precinct)
    "2024": {"zip": ZIP_PATH, "shp": "az_2024_gen_prec.shp", "readme": "README.txt", "set": "az2024", "rdh": True},
    # 2016-2020: VEST's precinct file of each election (az_<year>.zip); results are matched to it by county and precinct number
    "2020": {"zip": os.path.join(ELECTION_DIR, "az_2020.zip"), "shp": "az_2020.shp", "set": "az2020", "vest": True},
    "2018": {"zip": os.path.join(ELECTION_DIR, "az_2018.zip"), "shp": "az_2018.shp", "set": "az2018", "vest": True},
    "2016": {"zip": os.path.join(ELECTION_DIR, "az_2016.zip"), "shp": "az_2016.shp", "set": "az2016", "vest": True},
    "2022": {"zip": os.path.join(ELECTION_DIR, "az_2022_gen_prec.zip"), "shp": "az_2022_gen_prec/az_2022_gen_prec.shp",
             "dbf": "az_2022_gen_prec/az_2022_gen_prec.dbf", "readme": "az_2022_gen_prec/readme_az_2022_gen_prec.txt",
             "set": "az2022", "rdh": True},
}
SHP_NAME = "az_2024_gen_prec.shp"   # the 2024 shapes inside the RDH zip
README_NAME = "README.txt"
DBF_YEARS = ("2022",)   # the elections whose votes are the RDH file's columns instead of county CSVs
EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2024 precinct by at least this share of their union is the same precinct
_PARTY_CODES = {"REPUBLICAN": "REP", "REP": "REP", "DEMOCRATIC": "DEM", "DEM": "DEM", "LIBERTARIAN": "LBT", "LIB": "LBT", "LBT": "LBT",
                "GREEN": "GRN", "GRN": "GRN", "INDEPENDENT": "IND", "IND": "IND", "NON": "IND", "NONPARTISAN": "IND", "NON-PARTISAN": "IND",
                "": ""}   # (anything else, such as 2026's No Labels "NOL", is "OTHER")
_RDH_OFFICES = ("PRE", "USS", "GOV", "SOS", "ATG", "TRE", "SPI", "STM")   # the statewide offices of an RDH column (characters 4-6)
_PARTY_NAMES = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "IND": "Independent", "OTHER": "other"}
_PARTY_LETTERS = {"DEM": "D", "REP": "R", "LBT": "L", "GRN": "G", "IND": "I", "OTHER": "O"}
_YEAR_DATA = {}
_WRITE_IN = re.compile(r"write.?in|scatter|invalid", re.I)


def _clean(s):
    return " ".join(str(s).split())


def _norm_id(text):
    """A precinct id with its spaces tidied and in capitals, so "Beaver 1" and "BEAVER  1" are one precinct."""
    return _clean(text).upper()


def _county_key(name):
    """A county as the map spells it: "Santa Cruz County" and "SANTA CRUZ" are "SANTA CRUZ"."""
    n = _clean(name).upper()
    return n[:-7].strip() if n.endswith(" COUNTY") else n


# A few precincts that a county's report spells another way than the map does (a typo in one or the other).
_PRECINCT_ALIASES = {("COCHISE", "06 BI WARREN"): "06 BL WARREN",
                     ("GILA", "P/S EAST"): "PINE STRAWBERRY EAST", ("GILA", "P/S WEST"): "PINE STRAWBERRY WEST",
                     ("LA PAZ", "059 CIBOLA"): "059 COBOLA",
                     ("PINAL", "40 APACHE JUNCTION SUPERSTITION"): "40 APACHE JCT SUPERSTITION"}


def _map_precinct(county, precinct):
    """The map's precinct id (the part of the RDH UNIQUE_ID after the county number, in capitals) of a report's precinct: Pima's and
    Yuma's "Precinct 001" is "1", Mohave's "201_Wikieup" is "201 Wikieup", and Santa Cruz's reports split precincts into pieces
    ("Nogales 1 01.1", "Coronado 5 05.1/05.2/05.3/05.5") that the map keeps whole ("Nogales 1", "Coronado 5")."""
    p = _norm_id(precinct)
    if (county, p) in _PRECINCT_ALIASES:
        return _PRECINCT_ALIASES[(county, p)]
    if county == "MOHAVE":
        p = p.replace("_", " ")
    if county in ("PIMA", "YUMA"):
        m = re.match(r"^PRECINCT\s+0*(\d+)$", p)
        if m:
            p = m.group(1)
    if county == "SANTA CRUZ":
        m = re.match(r"^(.*?\s\d+)\s+\d\d\.\d.*$", p)
        if m:
            p = m.group(1)
    return p


def _split_unique_id(unique_id):
    """The precinct id of an RDH UNIQUE_ID ("013-:-0048 BALBOA" is "0048 BALBOA")."""
    return unique_id.split("-:-", 1)[1] if "-:-" in unique_id else unique_id


# The contests of the county CSVs.
_STATEWIDE_TITLES = {"President": "PRE", "U.S. Senate": "USS", "Governor": "GOV", "Secretary of State": "SOS", "Attorney General": "ATG",
                     "State Treasurer": "TRE", "Superintendent of Public Instruction": "SPI", "State Mine Inspector": "STM",
                     "Governor and Lieutenant Governor": "GOV"}   # (2026's title of the governor's race)
_DISTRICT_TITLES = (("CON", re.compile(r"^U\.S\. House District (\d+)$")), ("SEN", re.compile(r"^State Senate District (\d+)$")),
                    ("HSE", re.compile(r"^State House District (\d+)$")),
                    # 2026's titles ("State Senator - District No.  6": the state prints a doubled space, which _clean removes)
                    ("CON", re.compile(r"^U\.S\. Representative in Congress - District No\. (\d+)$")),
                    ("SEN", re.compile(r"^State Senator - District No\. (\d+)$")),
                    ("HSE", re.compile(r"^State Representative - District No\. (\d+)$")))


def _contest(title):
    """(office code, district) of a contest label, or None for a contest this app does not show."""
    t = _clean(title)
    if t in _STATEWIDE_TITLES:
        return _STATEWIDE_TITLES[t], ""
    for office, pattern in _DISTRICT_TITLES:
        m = pattern.match(t)
        if m:
            return office, str(int(m.group(1)))
    return None


_UPPER_OK = {"II", "III", "IV"}


def _display_name(raw):
    """"Last, First" as "First Last"; names the state prints in capitals ("KARI LAKE") are put in ordinary case."""
    n = _clean(re.sub(r"\s*(?:\"+|'')[^\"']*(?:\"+|'')", "", str(raw)))   # a quoted nickname is left out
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


def _letters(s):
    import unicodedata
    return re.sub(r"[^A-Z]", "", unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().upper())


# ---- The RDH file's candidates ---------------------------------------------------------------------------------------------------
# A column of an RDH file is `G<yy><office><party letter><first three letters of the surname>`; the README lists each column's
# candidate in full ("G24PRERTRU    DONALD J. TRUMP (REP), President"). The counties' own candidate names are matched to these.
_README_LINE = re.compile(r"^(G\d\d\w{7}|GCON\w{6}|GS[UL]\w{6})\s+(.*?)\s+\((\w[\w\-]*)\),\s*(.*?)\s*$")
_RDH_CANDS = {}


def _rdh_race(col):
    """(office code, district) of an RDH column, or None for a race this app does not show."""
    if re.match(r"^G\d\d[A-Z]{3}[A-Z]", col) and col[3:6] in _RDH_OFFICES:
        return col[3:6], ""
    m = re.match(r"^GCON(\d\d)", col)
    if m:
        return "CON", str(int(m.group(1)))
    m = re.match(r"^GSU(\d\d)", col)
    if m:
        return "SEN", str(int(m.group(1)))
    m = re.match(r"^GSL(\d\d)", col)
    if m:
        return "HSE", str(int(m.group(1)))
    return None


def _readme(year):
    """(zip path, README member) of the RDH file of a year."""
    if year in SHAPE_YEARS and SHAPE_YEARS[year].get("rdh"):
        return SHAPE_YEARS[year]["zip"], SHAPE_YEARS[year]["readme"]
    return ZIP_PATH, README_NAME


def _rdh_candidates(year):
    """{(office, district): [(RDH column, full name, party code or "WRITE-IN")]} from the README of the year's RDH file."""
    if year not in _RDH_CANDS:
        out = {}
        zip_path, member = _readme(year)
        with zipfile.ZipFile(zip_path) as z:
            text = z.read(member).decode("utf-8", "replace")
        for line in text.split("\n"):
            m = _README_LINE.match(line.rstrip())
            if m and _rdh_race(m.group(1)):
                out.setdefault(_rdh_race(m.group(1)), []).append((m.group(1), m.group(2), m.group(3).upper()))
        _RDH_CANDS[year] = out
    return _RDH_CANDS[year]


def _match_candidate(year, office, district, printed, party):
    """(full name, party code) of the RDH candidate a county printed in its own way ("LAKE, KARI", "HARRIS WALZ"), or None when it is
    nobody the RDH file names (a write-in): the candidate whose column has the first three letters of a word of the printed name,
    and the printed party when that settles it."""
    cands = [c for c in _rdh_candidates(year).get((office, district), []) if not c[0].endswith("OWRI")]
    keys = {_letters(w)[:3] for w in re.split(r"[\s,/]+", printed) if len(_letters(w)) >= 2}
    hit = [c for c in cands if _letters(c[0][-3:]) in keys]
    if party and len(hit) > 1:
        letter = {"REP": "R", "DEM": "D", "LBT": "L", "GRN": "G", "IND": "I"}.get(party, "O")
        narrowed = [c for c in hit if c[0][-4] == letter]
        hit = narrowed or hit
    if len(hit) > 1:   # a surname that is also a write-in's (party letter O): the real candidate's column wins
        real = [c for c in hit if c[0][-4] != "O"]
        hit = real or hit
    if len(hit) != 1:
        return None
    return hit[0][1], hit[0][2]


def _read_dbf(zip_path, member):
    """[{field: text}] of a .dbf file inside a zip (an RDH or VEST attribute table), without geopandas."""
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


def _to_num(x):
    try:
        return int(round(float(str(x).replace(",", ""))))
    except ValueError:
        return 0


def _read_rows_dbf(year):
    """The candidate lines of an RDH file's vote columns, in the shape _read_rows gives: [(county, precinct, office, district, name,
    party, is_write_in, votes)]. Names and parties are the README's; a write-in column (several in one race are added up) is "Write-in"."""
    cfg = SHAPE_YEARS[year]
    cands = {col: (race, name, party) for race, lst in _rdh_candidates(year).items() for col, name, party in lst}
    out = []
    for r in _read_dbf(cfg["zip"], cfg["dbf"]):
        county, precinct = _county_key(r["COUNTY_NAM"]), _norm_id(_split_unique_id(r["UNIQUE_ID"]))
        for col, (race, name, party) in cands.items():
            v = _to_num(r.get(col, 0))
            if not v:
                continue
            if party == "WRITE-IN" or col.endswith("OWRI"):
                out.append((county, precinct, race[0], race[1], "Write-in", "", True, v))
            else:
                out.append((county, precinct, race[0], race[1], _display_name(name), _PARTY_CODES.get(party, "OTHER"), False, v))
    return out


def _canonical_rows(rows):
    """One spelling for each candidate of the older years' files (the counties print "Raúl", "Raul" and a garbled "RaãL"; "Clinton",
    "Clinton-Kaine" and "Hillary Clinton"; "Linda C Gross" and "Linda C. Gross"): candidates of a race with the same party, surname
    and first initial are one (a presidential candidate is known by the party). The spelling with the most votes wins, one with accents
    before one without, one with scanner damage never."""
    votes, spell = {}, {}
    def key(r):
        county, precinct, office, district, name, party, wi, v = r
        words = name.split()
        if office == "PRE":
            return (office, district, party)
        return (office, district, party, _letters(words[-1])[:6], _letters(words[0])[:1])
    for r in rows:
        if r[6]:
            continue
        spell.setdefault(key(r), {}).setdefault(r[4], 0)
        spell[key(r)][r[4]] += r[7]
    best = {}
    for k, d in spell.items():
        clean = {n: v for n, v in d.items() if not re.search("[-ãÃ]", n)} or d
        best[k] = max(clean, key=lambda n: (any(ord(ch) > 127 for ch in n), clean[n]))
    return [r if r[6] else r[:4] + (best[key(r)],) + r[5:] for r in rows]


def _xlsx_sheet_rows(path, sheet_name):
    """The rows of one worksheet of an .xlsx as {column index: text}, read with the standard library (the 2026 sheet is a 200 MB XML
    file, far too big for a spreadsheet reader)."""
    def local(tag):
        return tag.rsplit("}", 1)[-1]

    def col(ref):
        n = 0
        for ch in re.match(r"[A-Z]+", ref).group():
            n = n * 26 + ord(ch) - 64
        return n - 1

    with zipfile.ZipFile(path) as z:
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rel_id = next(el.attrib[k] for el in wb.iter() if local(el.tag) == "sheet" and el.attrib.get("name") == sheet_name
                      for k in el.attrib if local(k) == "id")
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        target = next(el.attrib["Target"] for el in rels if el.attrib.get("Id") == rel_id)
        member = target.lstrip("/") if target.startswith("/") else "xl/" + target
        strings = []
        if "xl/sharedStrings.xml" in z.namelist():
            for _ev, el in ET.iterparse(z.open("xl/sharedStrings.xml")):
                if local(el.tag) == "si":
                    strings.append("".join(t.text or "" for t in el.iter() if local(t.tag) == "t"))
                    el.clear()
        for _ev, el in ET.iterparse(z.open(member)):
            if local(el.tag) != "row":
                continue
            row = {}
            for c in el:
                v = None
                for ch in c:
                    if local(ch.tag) == "v":
                        v = ch.text
                    elif local(ch.tag) == "is":
                        v = "".join(t.text or "" for t in ch.iter() if local(t.tag) == "t")
                if v is None:
                    continue
                row[col(c.attrib["r"])] = strings[int(v)] if c.attrib.get("t") == "s" else v
            el.clear()
            yield row


def _read_rows_xlsx(year):
    """_read_rows of an election that is one statewide results workbook (2026Results.xlsx, sheet "Precinct Results": Precinct, County,
    Office Name, Contest ID, Ballot Name, Choice ID, Party, Total, Votes Allowed). Lines without a Choice ID are the ballots cast, over
    votes and under votes. A governor's line names the ticket ("Katie Hobbs (DEM) / John Giles (PND)"): the candidate is the first name."""
    out, head = [], None
    for row in _xlsx_sheet_rows(XLSX_YEARS[year], "Precinct Results"):
        if head is None:
            head = {_clean(v): i for i, v in row.items()}
            continue
        title = row.get(head["Office Name"], "")
        contest = _contest(title)
        if contest is None or not _clean(row.get(head["Choice ID"], "")):
            continue
        txt = _clean(row.get(head["Total"], "")).replace(",", "")
        if not re.fullmatch(r"\d+(\.0+)?", txt):
            continue
        printed = _clean(re.sub(r"\s*\([A-Z]{2,4}\)\s*$", "", _clean(row.get(head["Ballot Name"], "")).split(" / ")[0]))
        # A candidate on the ballot has a numeric Choice ID ("25"); a declared write-in candidate's is made of the name ("AliceNovoa-6-Republican"),
        # so those (Alice Novoa and Gertritrude Gonzalez for governor, the write-ins of a few other races) are counted as write-ins
        wi = bool(_WRITE_IN.search(printed)) or not _clean(row[head["Choice ID"]]).isdigit()
        name, party = ("Write-in", "") if wi else (_display_name(printed), _PARTY_CODES.get(_clean(row.get(head["Party"], "")).upper(), "OTHER"))
        out.append((_county_key(row[head["County"]]), _norm_id(row[head["Precinct"]]), contest[0], contest[1], name, party, wi, int(float(txt))))
    return out


def _read_rows(year):
    """[(county, precinct, office, district, name, party, is_write_in, votes)] of one election's candidate lines for the races this
    app shows. A name and party are the RDH README's; a line that matches none of its candidates is a "Write-in"."""
    if year in DBF_YEARS:
        return _read_rows_dbf(year)
    if year in XLSX_YEARS:
        return _read_rows_xlsx(year)
    out = []
    for path in sorted(glob.glob(os.path.join(RESULT_DIRS[year], "*_%s_precincts.csv" % year))):
        with open(path, encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                contest = _contest(r["contest"])
                if contest is None:
                    continue
                txt = str(r["votes"]).strip().replace(",", "")
                if not txt.isdigit():
                    continue
                county = _county_key(r["county"])
                printed = _clean(r["candidate"])
                if year == "2024":   # the counties print names their own way: take the RDH README's
                    hit = None if _WRITE_IN.search(printed) else _match_candidate(
                        year, contest[0], contest[1], printed, _PARTY_CODES.get(_clean(r["party"]).upper(), ""))
                    if hit is None or hit[1] == "WRITE-IN":
                        name, party, wi = "Write-in", "", True
                    else:
                        name, party, wi = _display_name(hit[0]), _PARTY_CODES.get(hit[1], "OTHER"), False
                    precinct = _map_precinct(county, r["precinct"])
                else:   # the other years' files name their candidates in one way ("Biden, Joseph")
                    wi = bool(_WRITE_IN.search(printed))
                    name, party = ("Write-in", "") if wi else (_display_name(printed), _PARTY_CODES.get(_clean(r["party"]).upper(), "OTHER"))
                    precinct = _vest_results_key(county, r["precinct"])[1]
                out.append((county, precinct, contest[0], contest[1], name, party, wi, int(txt)))
    return out if year == "2024" else _canonical_rows(out)


_VEST_COUNTIES = {"AP": "APACHE", "CH": "COCHISE", "CN": "COCONINO", "GI": "GILA", "GM": "GRAHAM", "GN": "GREENLEE", "LP": "LA PAZ",
                  "MC": "MARICOPA", "MO": "MOHAVE", "NA": "NAVAJO", "PM": "PIMA", "PN": "PINAL", "SC": "SANTA CRUZ", "YA": "YAVAPAI",
                  "YU": "YUMA"}   # VEST's county codes (CDE_COUNTY)


def _vest_key(county_code, pctnum, name):
    """The results key of a VEST precinct: its county and precinct number ("AP0002" is 2). Gila's numbers are not the ones its own
    reports use, so Gila's precincts are known by name."""
    county = _VEST_COUNTIES[county_code]
    if county == "GILA":
        return county, _norm_id(name)
    return county, str(int(re.sub(r"\D", "", pctnum) or 0))


_GILA_NAMES = {"PINE-STRAWBERRY EAST": "P/S EAST", "PINE STRAWBERRY WEST": "P/S WEST", "PINE-STRAWBERRY WEST": "P/S WEST"}   # the 2020 report's spellings of VEST's names


def _vest_results_key(county, precinct):
    """The key of a result line of a VEST-map year (see _vest_key): the precinct's number from a code ("AP0002"), a leading number
    ("02 ALPINE", "0255 GLENVIEW", "001"), a "(230.00)" or "#13" in its name, or a trailing number ("Baca 19", "PRECINCT 001")."""
    p = _clean(precinct)
    if county == "GILA":
        n = _norm_id(p).replace(" NO. ", " #")
        return county, _GILA_NAMES.get(n, n)
    m = re.match(r"^[A-Z]{2}(\d{4})$", p) or re.search(r"\((\d+)\.\d\d\)", p) or re.match(r"^\D*(\d+)", p) or re.search(r"(\d+)\D*$", p)
    return county, str(int(m.group(1))) if m else p.upper()


def _read_official(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) of one election's official CSVs. A field is
    `office|district|name`. The candidates of a race are those with votes, write-ins last."""
    precincts, cands, parties, totals = {}, {}, {}, {}
    for county, precinct, office, district, name, party, wi, v in _read_rows(year):
        fld = "%s|%s|%s" % (office, district, name)
        votes = precincts.setdefault((county, precinct), {})
        votes[fld] = votes.get(fld, 0.0) + v
        totals[fld] = totals.get(fld, 0) + v
        parties[fld] = "OTHER" if wi else party
        lst = cands.setdefault((office, district), [])
        if fld not in [c[0] for c in lst]:
            lst.append((fld, name, parties[fld]))
    for lst in cands.values():
        lst[:] = [c for c in lst if totals.get(c[0], 0) > 0]
        lst.sort(key=lambda c: c[1] == "Write-in")   # write-ins last
    return precincts, cands


def _shp_uri(member):
    return "zip://%s!%s" % (ZIP_PATH, member)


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



# ============================================================================
# Standard-format layer
# ============================================================================
CHECK_CONTESTS = ("PRS", "USS", "GOV", "SOS", "ATG", "TRS", "SPI", "STM", "CNG", "SEN", "HSE")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "SOS": "SOS", "ATG": "ATG", "TRE": "TRS", "SPI": "SPI", "STM": "STM",
                  "CON": "CNG", "SEN": "SEN", "HSE": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "IND": "Independent", "OTH": "Other"}
COUNTY_BY_FIPS = {"001": "Apache", "003": "Cochise", "005": "Coconino", "007": "Gila", "009": "Graham", "011": "Greenlee", "012": "La Paz",
                  "013": "Maricopa", "015": "Mohave", "017": "Navajo", "019": "Pima", "021": "Pinal", "023": "Santa Cruz", "025": "Yavapai",
                  "027": "Yuma"}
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
                             "countyfp": ["04" + FIPS_OF[c] if c in FIPS_OF else "" for c in counties], "totreg": 0.0},
                            geometry=list(geoms), crs="EPSG:4326")


def shapes_base():
    """The 2026 precinct map (the app's precinct layer, az_2026_precincts.zip): (frame lon/lat, {(COUNTY, PRECINCT): row}). A key that
    appears on several shapes gets its votes on the first one."""
    gdf = gpd.read_file("zip://%s!%s" % (BASE_ZIP, BASE_SHP)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_clean(c).title() for c in gdf["COUNTY_NAM"]]
    names = [_clean(_split_unique_id(u)) for u in gdf["UNIQUE_ID"]]
    ids = _unique([str(u) for u in gdf["UNIQUE_ID"]])
    index = {}
    for i, k in enumerate(zip([c.upper() for c in county], [_norm_id(p) for p in names])):
        index.setdefault(k, i)
    return _shapes_frame(ids, names, county, gdf.geometry.values), index


def _older_shapes(year):
    """An older election's own precinct map (RDH 2022 or VEST), one shape per (county, precinct) key (pieces joined):
    (frame lon/lat, {key: row})."""
    cfg = SHAPE_YEARS[year]
    gdf = gpd.read_file("zip://%s!%s" % (cfg["zip"], cfg["shp"])).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    if cfg.get("rdh"):
        keys = [(_county_key(c), _norm_id(_split_unique_id(u))) for c, u in zip(gdf["COUNTY_NAM"], gdf["UNIQUE_ID"])]
        labels = [_clean(_split_unique_id(u)) for u in gdf["UNIQUE_ID"]]
    else:
        keys = [_vest_key(c, n, nm) for c, n, nm in zip(gdf["CDE_COUNTY"], gdf["PCTNUM"], gdf["PRECINCTNA"])]
        labels = [_clean(nm) or k[1] for k, nm in zip(keys, gdf["PRECINCTNA"])]
    groups, label = {}, {}
    for key, lab, geom in zip(keys, labels, gdf.geometry.values):
        groups.setdefault(key, []).append(geom)
        label.setdefault(key, lab)
    order = list(groups)
    ids = ["%s %s" % (k[0].title(), label[k]) for k in order]
    frame = _shapes_frame(_unique(ids), [label[k] for k in order], [k[0].title() for k in order], [_union(groups[k]) for k in order])
    return frame, {k: i for i, k in enumerate(order)}


def read_year(year):
    """(sets, candidate frame, reference county totals) of one election. Each set is {"name", "shapes" (lon/lat), "votes", "direct"}:
    `direct` sets are on the 2026 precincts themselves (their votes are copied to the 2026 map); the others are allocated."""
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
        frame, index = shapes_base()
        direct = True
    else:
        frame, index = _older_shapes(year)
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

    p24_ll = shapes_base()[0]   # (the app's precincts, the 2026 map; p24 is the old name)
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
            map24.append(votes)   # already on the 2026 precincts
        else:
            ov = common.fd_overlay_transfer(src_geoms, p24_geoms, f"{label} precincts -> 2026 precincts", points)
            same = _same_shape_rows(ov, src_geoms, p24_geoms)
            copied = np.zeros(len(src_geoms), dtype=bool)
            copied[ov["pid"][same]] = True
            say(f"  {int(copied.sum()):,} of {len(src_geoms):,} precincts have the same shape as a 2026 precinct and are copied; "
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
    common.fd_contest_totals(m24, "on 2026 precincts", ("PRS", "USS", "GOV"))
    layers["map2026"] = common.fd_write_county_csvs(m24, "Precinct ID", dict(zip(ids24, p24_ll["county"])), cands, folder, "precincts_2026map", counties)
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
    common.fd_write_report(OUT_DIR, YEARS, "Arizona")
    common.fd_ensure_demographics("ArizonaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
