"""GeorgiaData: turns Georgia's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python GeorgiaData.py                    every year (2020, 2022, 2024)
    python GeorgiaData.py 2024               only those years
    python GeorgiaData.py --county=Fulton --county="Ben Hill"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Georgia/...   gaprec_2024-website-shapefile.zip (the General Assembly's Reapportionment Office 2024 precinct
                                             map), 2024/Total Votes Results_<id>.xlsx (the Secretary of State's results site: one workbook
                                             per county, its "Precinct Results" sheet holds every contest by precinct) and
                                             2024Statewide.xlsx (the same site's statewide workbook: its "County Results" sheet gives the
                                             official county totals, which also tell which county each workbook is)
                                             2022: ga-precincts2022-shape.zip (the same office's 2022 map), "November 8, 2022 -
                                             General-Special Election.zip" and "december_6_2022_-_general_election_runoff.zip" (the results
                                             site's older download: one zip per county, detail/xml/ holds the votes by precinct), and
                                             "2022 General.xlsx" / "Senate Runoff.xlsx" (the statewide workbooks: county totals, the check)
                                             2020: vtd2020-shape-4-20-21.zip (the same office's 2020 map), "november_3_2020_-_general_
                                             election.zip" and "january_5_2021_-_federal_runoff.zip" (the same older download; its
                                             summary/ folder holds one county-totals file per county: the check). The runoff download
                                             lacks Camden, Chattooga, Grady and Greene: their runoff precinct votes come from VEST's ga_2020.zip (R21 columns, which equal the official county totals).
Writes  Election Info/Formatted Data/Georgia/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id (county FIPS|precinct id),
                                                     prec_name, county, countyfp, totreg (0: the map has no registration)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2024map.csv           the same votes on the 2024 precincts, the app's precinct layer (2024: the same file,
                                                     it is the map's own year; 2022: allocated by overlap, so estimates)
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, LTG (lieutenant governor), SOS, ATG, SPI (school superintendent), AGR, INS, LAB (the commissioners), USR (the
U.S. Senate runoff: December 2022, or the year 2021 for Perdue/Ossoff), USSSP (the 2020 special election for the other Senate seat,
Loeffler's) and USRSP (its January 2021 runoff), CNG (U.S. House), SEN (State Senate), HSE (State House); district is two digits
(statewide: none). 2024 has only the president and the legislative races; 2022 everything but the president; 2020 the president, both
Senate races and the legislative races; 2021 only the January 5 runoffs of the two 2020 Senate races. Candidate ID = contest + party code + number
(CNGDEM01); only unique together with contest and district. The Public Service Commission, judges, ballot questions and local contests
are not read.

Where the votes come from:
  results     2024: each county's workbook, "Precinct Results" sheet. The workbooks carry no county name: each one is matched to its county by
              the presidential totals of the statewide workbook's "County Results" sheet. 2022: each county's detail.xml (the county is its
              Region; Spanish titles after a "/" are dropped). A candidate's party is the "(Rep)" at the end of the name, and "(I)" marks the
              incumbent.
  map         the Reapportionment Office's precinct shapefile of the year: "a best fit version of the maps provided by county election
              offices". 27 (2024) or 10 (2022) of its shapes have no county or precinct attributes; their county is the first three digits of
              their DISTRICT code and the rest is the precinct id.
  matching    the results name a precinct the way the results site does (often its polling place: "Christ Church", "Rec Dept"), the map by
              id or by a different spelling ("CHRIST METHODIST CHURCH", "1. REC DEPT"). Within a county, names are matched in steps:
              identical once tidied (capitals, no punctuation, no leading zeros), identical without a leading number, then the best
              pairs by similarity, then a county's last unmatched pair. ALIASES / SHARED_ALIASES settle the rest by hand. Every match
              that was not an exact one is printed, and the precincts that could not be matched at all (their votes are not on the map)
              are listed, so a wrong pair can be fixed with an alias.
Votes are moved onto the block groups the way the app always did: in proportion to the voting-age population living in each overlap.
The check compares the layers with the official county totals of the statewide workbook."""
import difflib
import html
import io
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Georgia")
ELECTION_DIR = os.path.join(RAW_DIR, "2024")   # the county workbooks
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Georgia")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Georgia")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_13_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_13_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "ga_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
# Water-only block groups off the coast (Camden, Glynn, McIntosh, Liberty, Chatham): no land, no people. Any other one with no land is
# found by that too (see load_bg_shapes).
DROP_BGS = ("130399900000", "131279900000", "131919900000", "131799900000", "130519900000")
SHAPE_ZIP = os.path.join(RAW_DIR, "gaprec_2024-website-shapefile.zip")
SHAPE_SHP = "GaPrec_2024-Website-Shapefile.shp"
STATEWIDE_XLSX = os.path.join(RAW_DIR, "2024Statewide.xlsx")
SHAPES = {   # year -> (zip, the shapefile in it): the Reapportionment Office's precinct map of that election
    "2016": (os.path.join(RAW_DIR, "vtd2016-shape.zip"), "VTD2016-Shape.shp"),
    "2018": (os.path.join(RAW_DIR, "vtd2018-shapefile.zip"), "VTD2018-Shapefile.shp"),
    "2020": (os.path.join(RAW_DIR, "vtd2020-shape-4-20-21.zip"), "VTD2020-Shape.shp"),
    "2021": (os.path.join(RAW_DIR, "vtd2020-shape-4-20-21.zip"), "VTD2020-Shape.shp"),   # the January 2021 runoffs: the 2020 map
    "2022":(os.path.join(RAW_DIR, "ga-precincts2022-shape.zip"), "GA-PRECINCTS2022-SHAPE.shp"),
    "2024": (SHAPE_ZIP, SHAPE_SHP),
}
# 2020 and 2022: the results site's older download (a zip of zips per county; detail/xml holds the votes by precinct) and its statewide
# workbooks (2022) or its summary/ folder (2020: one county-totals file per county)
_GEN20 = os.path.join(RAW_DIR, "november_3_2020_-_general_election.zip")
_RUN21 = os.path.join(RAW_DIR, "january_5_2021_-_federal_runoff.zip")
_GEN18 = os.path.join(RAW_DIR, "november_6_2018_-_general_election.zip")
_RUN18 = os.path.join(RAW_DIR, "december_4_2018_-_general_election_runoff.zip")
_GEN16 = os.path.join(RAW_DIR, "november_8_2016_-_general_election.zip")
DETAIL_ZIPS = {"2022": [(os.path.join(RAW_DIR, "November 8, 2022 - General-Special Election.zip"), {}),
                        (os.path.join(RAW_DIR, "december_6_2022_-_general_election_runoff.zip"), {"USS": "USR"})],   # the runoff's Senate race is USR
               "2020": [(_GEN20, {})],
               "2021": [(_RUN21, {"USS": "USR", "USSSP": "USRSP"})],   # the January 5, 2021 runoffs of the two 2020 Senate seats: their own year
               "2018": [(_GEN18, {}),
                        (_RUN18, {"SOS": "SOR"})],   # the December runoff for secretary of state
               "2016": [(_GEN16, {})]}
PARTY_XLSX = {"2016": os.path.join(RAW_DIR, "2016Results.xlsx")}   # a statewide workbook whose "Total Votes" sheet gives every candidate's party
# The January 2021 runoff download has no files for four counties: their precinct votes come from VEST's 2020 file (R21 columns; its
# precinct ids are the state map's), which equals the official county totals. year -> (zip, shapefile, the zip it fills in, {column: (contest,
# candidate, party, incumbent)})
VEST_RUNOFF = {"2021": (os.path.join(RAW_DIR, "ga_2020.zip"), "ga_2020.shp", _RUN21,
                        {"R21USSRPER": ("USR", "David A. Perdue", "REP", 1), "R21USSDOSS": ("USR", "Jon Ossoff", "DEM", 0),
                         "R21USSRLOE": ("USRSP", "Kelly Loeffler", "REP", 1), "R21USSDWAR": ("USRSP", "Raphael Warnock", "DEM", 0)})}
BARE_ZIPS = {os.path.basename(_GEN16)}   # 2016 prints a party after some counties' candidate names only: a name without one is still a candidate
PARTIAL_ZIPS = {os.path.basename(_RUN21)}   # downloads that lack some counties (the results site gave no file for them): tolerated, listed
SUMMARY_ZIPS = {"2020": [(_GEN20, {})], "2021": [(_RUN21, {"USS": "USR", "USSSP": "USRSP"})],
                "2018": [(_GEN18, {}), (_RUN18, {"SOS": "SOR"})], "2016": [(_GEN16, {})]}   # the check of 2020: summary/<County>_..-summary.zip
OFFICIAL_XLSX = {   # year -> [(statewide workbook, sheet of county totals, contest renames)]: the check
    "2022": [(os.path.join(RAW_DIR, "2022 General.xlsx"), "Precinct Results", {}),
             (os.path.join(RAW_DIR, "Senate Runoff.xlsx"), "Precinct Results", {"USS": "USR"})],
    "2024": [(STATEWIDE_XLSX, "County Results", {})],
}
YEARS = ["2016", "2018", "2020", "2021", "2022", "2024"]
COUNTIES = {
    "001": "Appling", "003": "Atkinson", "005": "Bacon", "007": "Baker", "009": "Baldwin", "011": "Banks", "013": "Barrow",
    "015": "Bartow", "017": "Ben Hill", "019": "Berrien", "021": "Bibb", "023": "Bleckley", "025": "Brantley", "027": "Brooks",
    "029": "Bryan", "031": "Bulloch", "033": "Burke", "035": "Butts", "037": "Calhoun", "039": "Camden", "043": "Candler",
    "045": "Carroll", "047": "Catoosa", "049": "Charlton", "051": "Chatham", "053": "Chattahoochee", "055": "Chattooga",
    "057": "Cherokee", "059": "Clarke", "061": "Clay", "063": "Clayton", "065": "Clinch", "067": "Cobb", "069": "Coffee",
    "071": "Colquitt", "073": "Columbia", "075": "Cook", "077": "Coweta", "079": "Crawford", "081": "Crisp", "083": "Dade",
    "085": "Dawson", "087": "Decatur", "089": "DeKalb", "091": "Dodge", "093": "Dooly", "095": "Dougherty", "097": "Douglas",
    "099": "Early", "101": "Echols", "103": "Effingham", "105": "Elbert", "107": "Emanuel", "109": "Evans", "111": "Fannin",
    "113": "Fayette", "115": "Floyd", "117": "Forsyth", "119": "Franklin", "121": "Fulton", "123": "Gilmer", "125": "Glascock",
    "127": "Glynn", "129": "Gordon", "131": "Grady", "133": "Greene", "135": "Gwinnett", "137": "Habersham", "139": "Hall",
    "141": "Hancock", "143": "Haralson", "145": "Harris", "147": "Hart", "149": "Heard", "151": "Henry", "153": "Houston",
    "155": "Irwin", "157": "Jackson", "159": "Jasper", "161": "Jeff Davis", "163": "Jefferson", "165": "Jenkins", "167": "Johnson",
    "169": "Jones", "171": "Lamar", "173": "Lanier", "175": "Laurens", "177": "Lee", "179": "Liberty", "181": "Lincoln",
    "183": "Long", "185": "Lowndes", "187": "Lumpkin", "189": "McDuffie", "191": "McIntosh", "193": "Macon", "195": "Madison",
    "197": "Marion", "199": "Meriwether", "201": "Miller", "205": "Mitchell", "207": "Monroe", "209": "Montgomery",
    "211": "Morgan", "213": "Murray", "215": "Muscogee", "217": "Newton", "219": "Oconee", "221": "Oglethorpe", "223": "Paulding",
    "225": "Peach", "227": "Pickens", "229": "Pierce", "231": "Pike", "233": "Polk", "235": "Pulaski", "237": "Putnam",
    "239": "Quitman", "241": "Rabun", "243": "Randolph", "245": "Richmond", "247": "Rockdale", "249": "Schley", "251": "Screven",
    "253": "Seminole", "255": "Spalding", "257": "Stephens", "259": "Stewart", "261": "Sumter", "263": "Talbot",
    "265": "Taliaferro", "267": "Tattnall", "269": "Taylor", "271": "Telfair", "273": "Terrell", "275": "Thomas", "277": "Tift",
    "279": "Toombs", "281": "Towns", "283": "Treutlen", "285": "Troup", "287": "Turner", "289": "Twiggs", "291": "Union",
    "293": "Upson", "295": "Walker", "297": "Walton", "299": "Ware", "301": "Warren", "303": "Washington", "305": "Wayne",
    "307": "Webster", "309": "Wheeler", "311": "White", "313": "Whitfield", "315": "Wilcox", "317": "Wilkes", "319": "Wilkinson",
    "321": "Worth",
}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTIES.values()}
TOTAL_CONTESTS = ("PRS", "USS", "USR", "USSSP", "USRSP", "GOV", "SOS", "SOR")   # the contests whose statewide totals are printed along the way
CHECK_CONTESTS = ("PRS", "USS", "GOV", "LTG", "SOS", "ATG", "SPI", "AGR", "INS", "LAB", "USR", "USSSP", "USRSP", "SOR", "CNG", "SEN", "HSE")
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "IND": "Independent", "OTH": "Other"}
_PARTY_BY_WORD = {"DEM": "DEM", "DEMOCRAT": "DEM", "REP": "REP", "LIB": "LBT", "L": "LBT", "GRN": "GRN", "IND": "IND"}   # 2022 has "(L)" and "(Democrat)"


def say(msg):
    print(msg, flush=True)


def party3(p):
    return "OTH" if p == "OTHER" or p not in PARTY_FULL else p


def _clean(s):
    if s is None or (isinstance(s, float) and s != s):   # an empty shapefile text field can come back as None or NaN
        return ""
    return " ".join(str(s).split())


# ---- reading the results workbooks (without openpyxl) ---------------------------------------------------------------------------
def _xlsx_sheet(path, sheet_name):
    """[{column letter: text}] of every row of one sheet of an .xlsx workbook."""
    with zipfile.ZipFile(path) as z:
        book = z.read("xl/workbook.xml").decode("utf-8-sig")
        rels = z.read("xl/_rels/workbook.xml.rels").decode("utf-8-sig")
        rid = next((r for n, r in re.findall(r'<sheet name="([^"]*)"[^>]*?r:id="(rId\d+)"', book) if html.unescape(n) == sheet_name), None)
        if rid is None:
            raise SystemExit(f"{path}: no sheet named {sheet_name!r}")
        target = next((t for i, t in re.findall(r'Id="(rId\d+)"[^>]*?Target="([^"]*)"', rels) if i == rid), None) or \
            next(t for t, i in re.findall(r'Target="([^"]*)"[^>]*?Id="(rId\d+)"', rels) if i == rid)
        target = target.lstrip("/")
        target = target if target.startswith("xl/") else "xl/" + target
        shared = [html.unescape(re.sub(r"<[^>]+>", "", x)) for x in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8"), re.S)]
        rows = []
        for row in re.findall(r"<row[^>]*>(.*?)</row>", z.read(target).decode("utf-8"), re.S):
            out = {}
            for col, attr, inner in re.findall(r'<c r="([A-Z]+)\d+"([^>]*?)(?:/>|>(.*?)</c>)', row, re.S):
                v = re.search(r"<v>(.*?)</v>", inner or "")
                if v:
                    out[col] = shared[int(v.group(1))] if 't="s"' in attr else v.group(1)
                elif inner:
                    t = re.search(r"<t[^>]*>(.*?)</t>", inner, re.S)
                    if t:
                        out[col] = html.unescape(t.group(1))
            rows.append(out)
        return rows


def _int(x):
    try:
        return int(round(float(str(x).replace(",", ""))))
    except ValueError:
        return 0


def _canonical_county(name):
    c = _clean(name)
    if c.lower().endswith(" county"):
        c = c[:-7]
    return _COUNTY_BY_LOWER.get(c.lower(), c)


# ---- contests and candidates ----------------------------------------------------------------------------------------------------
# The counties of 2022 title the same office in several ways ("State House Dist 1", "State House - District 128", "US House Dist 4",
# "Commissioner Of Insurance"), so the patterns are loose; a Spanish title after a "/" is cut off first.
_DIST = r"\s*[-,]?\s*Dist(?:rict)?\.?\s*(\d+)$"
_CONTESTS = (("PRS", re.compile(r"^President of the (?:US|United States)$", re.I)),
             ("USS", re.compile(r"^(?:US|United States) Senat(?:e|or)(?: \(Perdue\)|, Isakson)?$", re.I)),   # 2020: the Perdue/Ossoff seat; the other one is the special election
             ("USSSP", re.compile(r"^US Senate \(Loeffler\)(?: - Special(?: Election)?)?$", re.I)),
             ("GOV", re.compile(r"^Governor$", re.I)),
             ("LTG", re.compile(r"^Lieutenant Governor$", re.I)),
             ("SOS", re.compile(r"^Secretary of State$", re.I)),
             ("ATG", re.compile(r"^Attorney General$", re.I)),
             ("SPI", re.compile(r"^State School Superintendent$", re.I)),
             ("AGR", re.compile(r"^Commissioner of Agriculture$", re.I)),
             ("INS", re.compile(r"^Commissioner of Insurance$", re.I)),
             ("LAB", re.compile(r"^Commissioner of Labor$", re.I)),
             ("CNG", re.compile(r"^(?:US|U\.S\.) (?:House(?: of Representatives)?|Representative)" + _DIST, re.I)),
             ("SEN", re.compile(r"^State Senat(?:e|or)" + _DIST, re.I)),
             ("HSE", re.compile(r"^State (?:House(?: of Representatives)?|Representative)" + _DIST, re.I)))
NAME_FIXES = {"Matt Lierberman": "Matt Lieberman", "T. Metz": "Ted Metz",   # a county's typo or short form, so he is one candidate
              "Beasley-Teague (i)d": "Sharon Beasley-Teague"}
# 2016: Dodge County's file lists "James Neal Harris", the Democrat of the U.S. House race there, in the State Senate District 13 race, where
# no other county has him and the Democrat is Ruenette Melton (Dodge has no votes for her): his 1,586 votes there are taken as hers
CONTEST_NAME_FIXES = {("SEN", "13", "James Neal Harris"): "Ruenette Melton"}


def _contest(title):
    """(contest code, district number as text) of an office name, or None for one this app does not show."""
    t = re.split(r"\s*/\s*", _clean(title))[0]
    for code, pattern in _CONTESTS:
        m = pattern.match(t)
        if m:
            return code, (str(int(m.group(1))) if m.groups() else "")
    return None


def _nice_case(name):
    """2016 and 2018 print every ballot name in capitals ("PATRICIA C. MCCRACKEN"): back to "Patricia C. McCracken"."""
    if not name.isupper():
        return name
    out = []
    for w in name.split(" "):
        if re.fullmatch(r"(?:[A-Z]\.)+|II|III|IV|V", w):
            out.append(w)   # initials and numerals
        elif w.startswith("MC") and len(w) > 2:
            out.append("Mc" + w[2:].capitalize())
        else:
            out.append("-".join("'".join(q.capitalize() for q in p.split("'")) for p in w.split("-")))
    return " ".join(out)


def _candidate(ballot_name, bare=False):
    """(name, party code, incumbent) of a ballot name, or None for a line that is no candidate (Ballots Cast, Total Votes). The party code is
    "" when the name carries none (2016 prints it for some counties only: it is filled in from the other counties, see _fill_parties). A
    name with no party and no "(I)" is a candidate only when `bare` (the old downloads' choice lines are all candidates)."""
    t = _clean(ballot_name)
    party, inc = None, 0
    m = re.search(r"\s*\((\w+)\)$", t)
    if m and m.group(1).upper() != "I":
        party, t = m.group(1), t[:m.start()]
    m = re.search(r"\s*\(I\)$", t)
    if m:
        inc, t = 1, t[:m.start()]
    if (party is None and not inc and not bare) or not t or re.match(r"write.?in", t, re.I):
        return None
    name = _nice_case(t.strip())
    return NAME_FIXES.get(name, name), "" if party is None else _PARTY_BY_WORD.get(party.upper(), "OTHER"), inc


def _county_files():
    """{county: workbook path}: every workbook of ELECTION_DIR matched to its county by its presidential totals (Trump, Harris) against
    the statewide workbook's county table, since the workbooks do not say which county they are."""
    pres = defaultdict(dict)
    for r in _xlsx_sheet(STATEWIDE_XLSX, "County Results"):
        if r.get("B") == "President of the US" and r.get("D", "").startswith(("Donald", "Kamala")):
            pres[_canonical_county(r["A"])][r["D"][:3]] = _int(r["G"])
    missing = sorted(set(COUNTIES.values()) - set(pres))
    if missing:
        raise SystemExit(f"the statewide workbook has no presidential totals for: {missing}")
    files = {}
    for name in sorted(os.listdir(ELECTION_DIR)):
        if not name.lower().endswith(".xlsx"):
            continue
        path = os.path.join(ELECTION_DIR, name)
        tot = {r["C"][:3]: _int(r["F"]) for r in _xlsx_sheet(path, "Total Votes")
               if r.get("A") == "President of the US" and r.get("C", "").startswith(("Donald", "Kamala"))}
        hit = [c for c, t in pres.items() if t == tot]
        if len(hit) != 1:
            raise SystemExit(f"{name}: cannot tell which county it is (presidential totals {tot} match {hit})")
        if hit[0] in files:
            raise SystemExit(f"two workbooks are {hit[0]} County: {os.path.basename(files[hit[0]])} and {name}")
        files[hit[0]] = path
    absent = sorted(set(COUNTIES.values()) - set(files))
    if absent:
        raise SystemExit(f"no results workbook for {len(absent)} counties: {absent}")
    say(f"all {len(files)} counties have a results workbook ({len(COUNTIES)} in Georgia)")
    return files


def _read_detail_zip(path, rename):
    """{county: [(precinct name, contest, district, name, party, incumbent, votes)]} of one election's download from the results site's older
    pages: a zip of one zip per county, whose detail/xml/ file lists every contest, choice and vote type by precinct. `rename` changes a
    contest code (the runoff's U.S. Senate race is USR, so it does not mix with the general election's)."""
    out = {}
    bare = os.path.basename(path) in BARE_ZIPS
    with zipfile.ZipFile(path) as z:
        for name in sorted(z.namelist()):
            if "/detail/xml/" not in name or not name.lower().endswith(".zip"):
                continue
            with zipfile.ZipFile(io.BytesIO(z.read(name))) as inner:
                root = ET.fromstring(inner.read(inner.namelist()[0]))
            region = _canonical_county(root.findtext("Region") or "")
            if region not in COUNTIES.values():
                raise SystemExit(f"{os.path.basename(path)}: {name.split('/')[-1]} is for {region!r}, which is not a Georgia county")
            rows = []
            for c in root.findall("Contest"):
                contest = _contest(c.get("text", ""))
                if contest is None:
                    continue
                code = rename.get(contest[0], contest[0])
                for ch in c.findall("Choice"):
                    cand = _candidate(ch.get("text", ""), bare)
                    if cand is None:
                        continue
                    cand = (CONTEST_NAME_FIXES.get((contest[0], contest[1], cand[0]), cand[0]),) + cand[1:]
                    by_precinct = defaultdict(int)
                    for vt in ch.findall("VoteType"):
                        for p in vt.findall("Precinct"):
                            by_precinct[_clean(p.get("name"))] += _int(p.get("votes", 0))
                    for precinct, v in by_precinct.items():
                        rows.append((precinct, code, contest[1], cand[0], cand[1], cand[2], v))
            if region in out:
                raise SystemExit(f"{os.path.basename(path)}: two files for {region} County")
            out[region] = rows
    absent = sorted(set(COUNTIES.values()) - set(out))
    if absent and os.path.basename(path) not in PARTIAL_ZIPS:
        raise SystemExit(f"{os.path.basename(path)}: no file for {len(absent)} counties: {absent}")
    if absent:
        say(f"{os.path.basename(path)}: no file for {len(absent)} counties ({', '.join(absent)}): their votes of this election are not in this download")
    _ZIP_COUNTIES[path] = set(out)
    return out


_ZIP_COUNTIES = {}   # zip path -> the counties it had files for (set when it is read)


def _xlsx_parties(year):
    """{(contest, district, name key): (party, incumbent)} from the year's statewide workbook ("Total Votes" sheet), or {}."""
    path = PARTY_XLSX.get(year)
    if not path or not os.path.exists(path):
        return {}
    out = {}
    for r in _xlsx_sheet(path, "Total Votes")[1:]:
        contest, cand = _contest(r.get("A", "")), _candidate(r.get("C", ""))
        if contest is not None and cand is not None and cand[1]:
            out[(contest[0], contest[1], re.sub(r"[^a-z0-9]", "", cand[0].lower()))] = (cand[1], cand[2])
    return out


def _fill_parties(per_county, authority=None):
    """2016 prints a candidate's party and "(I)" after the name in some counties' files only: they come from the statewide workbook
    (`authority`), else from the other counties. A candidate with no party anywhere is "OTHER" (listed, since an incumbent of a major party
    would then be gray)."""
    known, inc = {}, {}
    for key, (party, i) in (authority or {}).items():
        known[key], inc[key] = party, i
    for rows in per_county.values():
        for _, contest, district, name, party, i, _v in rows:
            key = (contest, district, re.sub(r"[^a-z0-9]", "", name.lower()))
            if party:
                known.setdefault(key, party)
            if not authority or key not in authority:
                inc[key] = max(inc.get(key, 0), i)
    none = defaultdict(int)
    out = {}
    for county, rows in per_county.items():
        fixed = []
        for precinct, contest, district, name, party, i, v in rows:
            key = (contest, district, re.sub(r"[^a-z0-9]", "", name.lower()))
            if not party:
                party = known.get(key)
                if party is None:
                    party = "OTHER"
                    none[(contest, district, name)] += v
            fixed.append((precinct, contest, district, name, party, inc[key], v))
        out[county] = fixed
    if none:
        say(f"{len(none)} candidates have no party in any county's file (shown as Other): " +
            ", ".join(f"{n} ({c}{' ' + d if d else ''})" for (c, d, n), v in sorted(none.items(), key=lambda kv: -kv[1])[:25]))
    return out


def _add_vest_runoff(year, out):
    """Adds the precinct rows of the counties a runoff download lacks, from VEST's file. A precinct is named "@id:<precinct id>": _match_county
    puts it on the map's shape of that id (VEST's ids are the map's), whatever name the county's other results use for that shape."""
    path, shp, filled, columns = VEST_RUNOFF[year]
    have = _ZIP_COUNTIES.get(filled, set())
    absent = sorted(set(COUNTIES.values()) - have)
    if not absent or not os.path.exists(path):
        return
    gdf = _read_shape_zip(path, shp)
    added = defaultdict(int)
    for r in gdf.drop(columns="geometry").to_dict("records"):
        county = COUNTIES.get(_clean(r["FIPS2"]).zfill(3)) or _canonical_county(r["COUNTY"])
        if county not in absent:
            continue
        pid = _clean(r["PRECINCT_I"])
        for col, (contest, name, party, inc) in columns.items():
            v = _int(r.get(col, 0))
            if v:
                out[county].append(("@id:" + pid, contest, "", name, party, inc, v))
                added[county] += v
    _ZIP_COUNTIES[filled] = have | set(added)
    say(f"{year}: the runoff of {', '.join(sorted(added))} comes from VEST's file ({sum(added.values()):,} votes)")


def _county_rows(year):
    """{county: [precinct result rows]} of one election, for the contests this app shows."""
    if year in DETAIL_ZIPS:
        out = defaultdict(list)
        for path, rename in DETAIL_ZIPS[year]:
            for county, rows in _read_detail_zip(path, rename).items():
                out[county] += rows
        if year in VEST_RUNOFF:
            _add_vest_runoff(year, out)
        return _fill_parties(dict(out), _xlsx_parties(year))
    files = _county_files()
    return {county: _read_precinct_rows(files[county]) for county in sorted(files)}


def _official_rows(year, reg):
    """[(county, contest, candidate id, votes)] from the statewide workbooks' county totals (the check); their candidates are added to `reg`."""
    out = []
    for path, rename in SUMMARY_ZIPS.get(year, []):
        bare = os.path.basename(path) in BARE_ZIPS
        have = _ZIP_COUNTIES.get(path)   # a county the download has no precinct file for is not checked
        with zipfile.ZipFile(path) as z:
            for name in sorted(z.namelist()):
                if "/summary/" not in name or not name.lower().endswith(".zip"):
                    continue
                county = _canonical_county(re.sub(r"_\d+_\d+-summary\.zip$", "", name.split("/")[-1]).replace("_", " "))
                if county not in COUNTIES.values():
                    raise SystemExit(f"{os.path.basename(path)}: {name.split('/')[-1]} is not a Georgia county's file")
                if have is not None and county not in have:
                    continue
                with zipfile.ZipFile(io.BytesIO(z.read(name))) as inner:
                    raw = inner.read(inner.namelist()[0])
                    try:
                        text = raw.decode("utf-8-sig")
                    except UnicodeDecodeError:   # a county's file with curly quotes saved as Windows-1252
                        text = raw.decode("cp1252", "replace")
                for r in pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False).to_dict("records"):
                    contest, cand = _contest(r["contest name"]), _candidate(r["choice name"], bare)
                    if contest is None or cand is None:
                        continue
                    cand = (CONTEST_NAME_FIXES.get((contest[0], contest[1], cand[0]), cand[0]),) + cand[1:]
                    code = rename.get(contest[0], contest[0])
                    out.append((county, code, reg.cid(code, _district(contest[1]), cand[0], cand[1], cand[2]), _int(r["total votes"])))
    for path, sheet, rename in OFFICIAL_XLSX.get(year, []):
        for r in _xlsx_sheet(path, sheet)[1:]:
            contest, cand = _contest(r.get("B", "")), _candidate(r.get("D", ""))
            if contest is None or cand is None or not r.get("A"):
                continue
            code = rename.get(contest[0], contest[0])
            district = _district(contest[1])
            out.append((_canonical_county(r["A"]), code, reg.cid(code, district, cand[0], cand[1], cand[2]), _int(r.get("G", 0))))
    return out


# ---- matching a results precinct to a map shape ---------------------------------------------------------------------------------
def _base(s):
    s = s.upper().replace("&", " AND ")
    s = re.sub(r"\([^)]*\)", " ", s)   # "(STC)" and "(N. Carolina)"
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    words = [w for w in s.split() if w not in ("PRECINCT", "PCT", "THE")]
    return " ".join(words) or " ".join(s.split())


def _key(s):
    return re.sub(r"\b0+(\d)", r"\1", _base(s))


def _key_no_number(s):
    return re.sub(r"^\d+\s+(?=[A-Z])", "", _base(s))


def _key_squeezed(s):
    return _key(s).replace(" ", "")   # "L C S C" and "LCSC"


_ABBREVIATIONS = {"BAPT": "BAPTIST", "CH": "CHURCH", "CHUR": "CHURCH", "ELEM": "ELEMENTARY", "ELEMENTA": "ELEMENTARY", "MID": "MIDDLE",
                  "COMM": "COMMUNITY", "CTR": "CENTER", "STAT": "STATION", "DEPT": "DEPARTMENT", "REC": "RECREATION", "SR": "SENIOR",
                  "BLDG": "BUILDING", "MT": "MOUNT", "ST": "SAINT", "CO": "COUNTY", "SCH": "SCHOOL", "NE": "NORTHEAST", "NW": "NORTHWEST",
                  "SE": "SOUTHEAST", "SW": "SOUTHWEST", "COV": "COVINGTON", "BDGE": "BAINBRIDGE"}
_GENERIC_WORDS = {"CHURCH", "CENTER", "SCHOOL", "MIDDLE", "ELEMENTARY", "COMMUNITY", "BAPTIST", "METHODIST", "STATION", "FIRE", "HALL", "CITY",
                  "COUNTY", "RECREATION", "DEPARTMENT", "BUILDING", "PARK", "HIGH", "SENIOR", "LIBRARY", "PUBLIC", "CIVIC", "AND", "OF", "AT"}
MIN_SIMILARITY = 0.50   # two names are paired by similarity only at or above this (and only when each is the other's best)


def _words(s):
    return [_ABBREVIATIONS.get(w, w) for w in _key_no_number(s).split()]


def _similarity(a, b):
    ta, tb = _words(a), _words(b)
    if not ta or not tb:
        return 0.0
    sa, sb = set(ta), set(tb)
    jaccard = len(sa & sb) / len(sa | sb)
    ratio = difflib.SequenceMatcher(None, "".join(ta), "".join(tb)).ratio()
    shared = [w for w in sa & sb if w not in _GENERIC_WORDS and len(w) >= 4]
    prefix = [1 for x in sa for y in sb if x != y and min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x))
              and x not in _GENERIC_WORDS and y not in _GENERIC_WORDS]
    return 0.45 * ratio + 0.25 * jaccard + (0.3 if shared else 0.2 if prefix else 0.0)


# Matches the steps above cannot make, found by hand: (county, name in the results) -> the map's precinct id. A shape named here is
# taken out of the pool of the other results names.
ALIASES = {
    ("Carroll", "Bowden Sr Ctr"): "1111",           # BOWDON
    ("Carroll", "Townsend Ctr UWG"): "714A4",       # UWG
    ("Chattahoochee", "Chattahoochee Acvitity Center"): "1",   # 2018's spelling of the same
    ("Chattahoochee", "Robinson Recreation Center"): "1",   # ACTIVITY CENTER (the other shapes are Fort Benning's, with no voters)
    ("Lamar", "LCSC"): "1713",                      # L C S C
    ("Lamar", "Civic Center"): "1712ABC",
    ("Troup", "Admin"): "2",                        # ADMINISTRATION BLDG
    # The next ones come from the RDH 2024 file (ga_2024_gen_prec.zip), whose precinct names are the results' names and whose
    # PRECINCT_I is the same id this map uses: the results' name -> the id RDH gives it. Thomas has two shapes named COOLIDGE/
    # MERRILLVILLE (104, 112) and two named PAVO/PATTEN (116, 117); RDH confirms the ids below.
    ("Thomas", "Coolidge"): "104", ("Thomas", "Merrillville"): "112", ("Thomas", "Patten"): "116", ("Thomas", "Pavo"): "117",
    ("Hancock", "Hancock BOE"): "2A",                # COURTHOUSE
    ("Hancock", "Hancock Senior Citizen Center"): "1B",   # ST. MARK
    ("Long", "Marcus"): "1",                         # BEARDS CREEK
    ("Long", "Darwell"): "2",                        # RYE PATCH/OAK DALE
    ("Long", "Annex Red"): "3",                      # SOUTH LUDOWICI
    ("Long", "Annex Blue"): "4",                     # NORTH LUDOWICI
    ("Long", "City Hall"): "7",                      # FAITH BAPTIST ANNEX
    ("Polk", "GoodYear"): "3",                       # CEDARTOWN
    ("Polk", "Camp Antioch"): "7",                   # YOUNGS GROVE
    ("Troup", "Hillcrest"): "10",                    # MCLENDON
    ("Troup", "Grace"): "11",                        # LONG CANE
}
# Results names that share a map shape with another name (a precinct the results split in two): their votes are added to that shape.
SHARED_ALIASES = {
    ("Fulton", "SS11C"): "SS07D-11C",    # one shape for the results' SS07D and SS11C
    ("Chattooga", "Teloga"): "C-968X927",   # 2020: one shape (CLOUDLAND-TELOGA) for the results' Cloudland and Teloga
}
# Aliases of one election's map only (its precinct ids are not the other maps'): year -> {(county, name in the results): precinct id}
ALIASES_BY_YEAR = {
    "2020": {("Sumter", "Agri-Center"): "W-27",     # AG CENTER
             ("Sumter", "Thompson"): "17"},         # THOMSON
    "2018": {("Chattooga", "CLOUDLAND"): "XC968"},   # CLOULDLAND-TELOGA
    "2016": {("Chattooga", "CLOUDLAND"): "XC-968", ("Rockdale", "Salem"): "SA", ("Rockdale", "Sheffield"): "SH"},
}

_ROCKDALE = {("Rockdale", "Barksdale"): "BA", ("Rockdale", "Bethel"): "BT", ("Rockdale", "Conyers"): "CO", ("Rockdale", "Fieldstone"): "FI",
             ("Rockdale", "Flat Shoals"): "FS", ("Rockdale", "Honey Creek"): "HC", ("Rockdale", "Hightower"): "HI",
             ("Rockdale", "The Lakes"): "LA", ("Rockdale", "Lorraine"): "LO", ("Rockdale", "Magnet"): "MA", ("Rockdale", "Milstead"): "MI",
             ("Rockdale", "Olde Towne"): "OT", ("Rockdale", "Rockdale"): "RO", ("Rockdale", "Smyrna"): "SM", ("Rockdale", "St. Pius"): "SP",
             ("Rockdale", "Stanton"): "ST"}   # the 2016 and 2018 maps name Rockdale's precincts by two letters
_WARE = {("Ware", "District 1"): "100", ("Ware", "District 2A"): "200A", ("Ware", "District 2B"): "200B", ("Ware", "1231-150B"): "300",
         ("Ware", "1231-150C"): "304", ("Ware", "1231-151"): "400", ("Ware", "Beach-Bickley"): "404", ("Ware", "Haywood"): "405",
         ("Ware", "Jamestown"): "406", ("Ware", "Manor"): "407", ("Ware", "Millwood"): "408", ("Ware", "Waresboro"): "409"}
# Spalding's 2016 map numbers its shapes 01..21 in PRECINCT_I but names them by the precinct's real number (PRECINCT_N: 17, 10, 18, ...); the
# results use polling places. Each polling place's number is the one of the same place in 2018's results ("01 SECOND BAPTIST CH"), and the
# pair of Boy Scouts / Cabin (08, 09) by vote shares against 2018's and 2020's; the value is the shape whose name is that number.
_SPALDING16 = {"SECOND BAPTISH CH": "17", "FAIRMONT": "15", "SENIOR CENTER": "08", "THIRD WARD": "09", "UGA CAMPUS": "10", "CITY PARK": "06",
               "FIRST METHODIST": "18", "BOY SCOUTS HDQTRS": "13", "CABIN": "21", "CARVER": "02", "FIRST PRESBYTERIA": "19", "LIBERTY": "07",
               "COUNTY LINE": "11", "SUNNYSIDE METHODI": "16", "BLALOCK": "12", "GARY REID": "20", "AMBUCS": "01", "COMMUNITY": "03",
               "FIRST ASSEMBLY": "14", "ROBERTS": "04", "EAGES LANDING BAPTIST": "05"}
SHARED_BY_YEAR = {   # the same, for names that share a shape with another name
    "2018": {("Chattooga", "TELOGA"): "XC968", ("Lowndes", "Clyatt"): "007",   # Clyatt and Clyattville
             ("Gwinnett", "035 Cates D - 04"): "035"},   # the same precinct as "CATES D", counted apart for a district
    "2016": {("Chattooga", "TELOGA"): "XC-968", ("Gwinnett", "035 Cates D - 04"): "035"},
}


ALIASES_BY_YEAR["2021"] = dict(ALIASES_BY_YEAR["2020"])   # the 2021 runoffs are held on the 2020 map
ALIASES_BY_YEAR["2018"].update(_ROCKDALE)
ALIASES_BY_YEAR["2018"].update(_WARE)   # Ware's results use the districts' names; the map (and 2016, 2020) its ids. Matched by each precinct's registered voters and vote shares against the 2016 and 2020 files of the same ids
ALIASES_BY_YEAR["2016"].update(_ROCKDALE)
ALIASES_BY_YEAR["2016"].update({("Spalding", k): v for k, v in _SPALDING16.items()})
SPLIT_YEARS = {"2016"}   # the elections whose results name a precinct once per legislative district ("Rocky Plains-10")


def _match_county(county, names, shapes, year=""):
    """({results precinct name: shape row}, [(name, shape name, how, similarity)], names left over, shapes left over) of one county.
    names: the results' precinct names; shapes: [(precinct id, precinct name, row)]."""
    found, report = {}, []
    # 2016 lists a precinct that lies in two districts as two names ("Rocky Plains-10", "Rocky Plains-4"): both are the one shape of "Rocky Plains"
    direct = [x for x in names if x.startswith("@id:")]   # named by the map's precinct id
    names = [x for x in names if not x.startswith("@id:")]
    canon = {x: re.sub(r"-\d{1,3}$", "", x) for x in names if year in SPLIT_YEARS and re.search(r"[A-Za-z].*-\d{1,3}$", x)}
    names = sorted({canon.get(x, x) for x in names})
    left_x, left_s = list(names), list(shapes)
    by_id = {s[0]: s for s in shapes}

    named = {}   # results name -> the shape's name

    def take(x, s, how, score):
        nonlocal left_x, left_s
        found[x] = s[2]
        named[x] = s[1]
        report.append((x, s[1], how, score))
        left_x = [n for n in left_x if n != x]
        left_s = [t for t in left_s if t is not s]

    def same_with_city(by_number=False):
        """The results can list one precinct twice: with its city ("2-06C Eli Whitney Complex - Savannah"), or (by_number) with its number in
        one election and without in another ("001 Harbins A", "Harbins A"). Such a name shares the shape of the one already placed."""
        nonlocal left_x
        for x in list(left_x):
            base = re.sub(r"\s+-\s+[^-]+$", "", x)
            twin = None
            if base != x:   # "X - 05" shares the shape of "X" or of "X - 04"
                twin = base if base in found else next((y for y in found if y != x and re.sub(r"\s+-\s+[^-]+$", "", y) == base), None)
            if twin is None and by_number:
                twin = next((y for y in found if _key_no_number(y) == _key_no_number(x) or _key_squeezed(y) == _key_squeezed(x)), None)
            if twin is not None:
                found[x] = found[twin]
                report.append((x, named.get(twin, ""), "shared", 1.0))
                left_x = [n for n in left_x if n != x]

    for x in list(left_x):   # by hand
        pid = ALIASES_BY_YEAR.get(year, {}).get((county, x)) or ALIASES.get((county, x))
        if pid is not None and pid in by_id and by_id[pid] in left_s:
            take(x, by_id[pid], "alias", 1.0)

    def step(key_x, key_s, how):
        index = defaultdict(list)
        for s in left_s:
            for k in {key_s(s[0]), key_s(s[1])}:
                if k:
                    index[k].append(s)
        for x in list(left_x):
            hit = [s for s in index.get(key_x(x), []) if s in left_s]
            if hit:
                take(x, hit[0], how, 1.0)

    step(_key, _key, "exact")
    step(_key_no_number, _key_no_number, "without number")
    step(_key_squeezed, _key_squeezed, "without spaces")
    same_with_city()
    # a name that starts with a precinct id ("7-11C Seventh Day Adv Church", "01 Bethlehem Community Center") when the map names that
    # precinct by something else ("COURTYARD BY MARRIOTT") or by its id alone: the id is taken when exactly one shape has it
    for x in list(left_x):
        m = re.match(r"^(\S+)\s+\S", x)
        if not m:
            continue
        hit = [s for s in left_s if _key(s[0]) in (_key(m.group(1)), _key(m.group(1)) + "C")]   # Chatham's ids end in C ("4-07C")
        if len(hit) == 1:
            take(x, hit[0], "by id", 1.0)
    progress = True
    while progress and left_x and left_s:   # each pair must be the other's best
        progress = False
        sim = {(x, id(s)): _similarity(x, s[1]) for x in left_x for s in left_s}
        best_s = {x: max(left_s, key=lambda s: sim[(x, id(s))]) for x in left_x}
        best_x = {id(s): max(left_x, key=lambda x: sim[(x, id(s))]) for s in left_s}
        for x in list(left_x):
            s = best_s[x]
            if s in left_s and best_x[id(s)] == x and sim[(x, id(s))] >= MIN_SIMILARITY:
                take(x, s, "similar", round(sim[(x, id(s))], 2))
                progress = True
    same_with_city(by_number=True)
    if len(left_x) == 1 and len(left_s) == 1:
        take(left_x[0], left_s[0], "only one left", 0.0)
    for x in list(left_x):   # names that share a shape with another
        pid = SHARED_BY_YEAR.get(year, {}).get((county, x)) or SHARED_ALIASES.get((county, x))
        if pid is not None and pid in by_id:
            found[x] = by_id[pid][2]
            report.append((x, by_id[pid][1], "shared", 1.0))
            left_x = [n for n in left_x if n != x]
    for x, base in canon.items():
        if base in found:
            found[x] = found[base]
    for x in direct:
        part = [t for t in shapes if x[4:] in t[0]]   # a merged shape's id holds both ("C-968X927" for VEST's "C-968" and "927")
        if x[4:] in by_id:
            found[x] = by_id[x[4:]][2]
        elif len(part) == 1:
            found[x] = part[0][2]
        else:
            left_x.append(x)
    return found, report, left_x, left_s


# ---- the map --------------------------------------------------------------------------------------------------------------------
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


def _countyfp(name):
    code = next((k for k, v in COUNTIES.items() if v == name), "")
    return "13" + code if code else ""


def _read_shape_zip(shape_zip, shape_shp):
    """The shapefile of a zip. The 2016 zip names its attribute file "VTD2016-SHAPE.DBF" next to "VTD2016-Shape.shp", which the reader cannot pair
    on a case-sensitive lookup: then the files are copied out under one lower-case extension."""
    try:
        gdf = gpd.read_file("zip://%s!%s" % (shape_zip, shape_shp))
        if "DISTRICT" in gdf.columns:
            return gdf
    except Exception:
        pass
    import tempfile
    stem = os.path.splitext(shape_shp)[0]
    with tempfile.TemporaryDirectory() as folder, zipfile.ZipFile(shape_zip) as z:
        for name in z.namelist():
            base, ext = os.path.splitext(os.path.basename(name))
            if base.lower() == stem.lower() and ext:
                with open(os.path.join(folder, stem + ext.lower()), "wb") as f:
                    f.write(z.read(name))
        return gpd.read_file(os.path.join(folder, stem + ".shp"))


def read_shapes(year):
    """(frame lon/lat with prec_id, prec_name, county, countyfp, totreg and the shapes, [(county, precinct id, precinct name, row)]) of the
    precinct map of one election."""
    shape_zip, shape_shp = SHAPES[year]
    gdf = _read_shape_zip(shape_zip, shape_shp)
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf = gdf.to_crs("EPSG:4326")
    gdf["geometry"] = gdf.geometry.make_valid()
    ids, names, counties, keys, blank = [], [], [], [], 0
    seen = defaultdict(int)
    for i, r in enumerate(gdf.itertuples(index=False)):
        fips = (_clean(r.FIPS2) or _clean(r.DISTRICT)[:3]).zfill(3)   # some shapes have no county (or "55" for "055"): the DISTRICT code starts with its FIPS
        county = COUNTIES.get(fips)
        if county is None:
            raise SystemExit(f"shape {r.ID}: county {fips!r} is not a Georgia county (DISTRICT {r.DISTRICT!r})")
        pid, pname = _clean(r.PRECINCT_I), _clean(r.PRECINCT_N)
        if not pid:
            pid, blank = _clean(r.DISTRICT)[3:], blank + 1
        pname = pname or pid
        base = "%s|%s" % (fips, pid)
        seen[base] += 1
        ids.append(base if seen[base] == 1 else "%s#%d" % (base, seen[base]))
        names.append(pname)
        counties.append(county)
        keys.append((county, pid, pname, i))
    if blank:
        say(f"{blank} shapes have no precinct attributes: their DISTRICT code gives the county and the precinct id")
    shapes = gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": counties, "countyfp": [_countyfp(c) for c in counties],
                               "totreg": 0.0}, geometry=gdf.geometry.values, crs="EPSG:4326")
    return shapes, keys


# ---- the standard-format pieces -------------------------------------------------------------------------------------------------
class Registry:
    """Hands out the candidate ids (CNGDEM01) and keeps the candidate table."""

    def __init__(self):
        self.ids, self.count, self.rows = {}, {}, []

    def cid(self, contest, district, name, party, incumbent=0):
        # one candidate can be spelled differently by the counties and the statewide workbook ("Johnson- Green", "Jr." / "Jr", "DeLoach" /
        # "Deloach"): the key ignores capitals, spaces and punctuation, and the first spelling is the one kept
        key = (contest, district, re.sub(r"[^a-z0-9]", "", name.lower()))
        if key not in self.ids:
            p3 = party3(party)
            n = self.count.get((contest, district, p3), 0) + 1
            self.count[(contest, district, p3)] = n
            self.ids[key] = "%s%s%02d" % (contest, p3, n)
            self.rows.append((contest, district, self.ids[key], name, PARTY_FULL.get(p3, "Other"), incumbent))
        return self.ids[key]

    def frame(self):
        return pd.DataFrame(self.rows, columns=["contest", "district", "cid", "candidate", "party", "incumbent"])


def _district(d):
    d = str(d).strip()
    return "%02d" % int(d) if d.isdigit() else d


def _read_precinct_rows(path):
    """[(precinct name, contest, district, name, party, incumbent, votes)] of one county workbook's "Precinct Results" sheet, for the
    contests this app shows. A candidate line has the party in its name; "Ballots Cast" and "Total Votes" lines are skipped."""
    out = []
    for r in _xlsx_sheet(path, "Precinct Results")[1:]:
        contest = _contest(r.get("B", ""))
        if contest is None or not r.get("A"):
            continue
        cand = _candidate(r.get("D", ""))
        if cand is None:
            continue
        out.append((_clean(r["A"]), contest[0], contest[1], cand[0], cand[1], cand[2], _int(r.get("G", 0))))
    return out


def read_year(year):
    """(shapes lon/lat, votes long frame, candidate frame, official county totals) of one election."""
    t0 = time.time()
    shapes, keys = read_shapes(year)
    by_county = defaultdict(list)
    for county, pid, pname, row in keys:
        by_county[county].append((pid, pname, row))
    reg = Registry()
    per_county = _county_rows(year)
    # candidate ids in a fixed order: Democrats, then Republicans, then the others, each by name
    cands = {}
    for rows in per_county.values():
        for _, contest, district, name, party, inc, _v in rows:
            cands.setdefault((contest, _district(district), name), (party, inc))
    for (contest, district, name), (party, inc) in sorted(cands.items(), key=lambda c: (c[0][0], c[0][1], c[1][0] != "DEM", c[1][0] != "REP", c[0][2])):
        reg.cid(contest, district, name, party, inc)
    ids = shapes["prec_id"].to_numpy()
    rows, lost, placed, unplaced, loose = [], 0, 0, defaultdict(int), []
    for county in sorted(per_county):
        names = sorted({r[0] for r in per_county[county]})
        found, report, left_x, left_s = _match_county(county, names, by_county[county], year)
        loose += [(county,) + r for r in report if r[2] not in ("exact", "without number", "without spaces")]
        for x in left_x:
            loose.append((county, x, "", "NO MATCH", 0.0))
        for precinct, contest, district, name, party, inc, v in per_county[county]:
            if not v:
                continue
            row = found.get(precinct)
            if row is None:
                lost += v
                unplaced[(county, precinct)] += v
            else:
                rows.append((ids[row], contest, _district(district), reg.cid(contest, _district(district), name, party, inc), v))
                placed += v
    votes = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
    votes = votes.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    # official county totals, from the statewide workbooks
    ref = pd.DataFrame(_official_rows(year, reg), columns=["county", "contest", "cid", "votes"]).groupby(
        ["county", "contest", "cid"], as_index=False)["votes"].sum()
    if loose:
        say(f"{year}: {len(loose)} precincts were not matched by an identical name (similar names, an only unmatched pair, or no match):")
        for county, x, shp, how, sc in loose:
            say(f"    {county:14s} {x!r:42s} -> {shp!r:44s} {how}{'' if how == 'NO MATCH' or not sc else ' %.2f' % sc}")
    if unplaced:
        say(f"{year}: {len(unplaced)} results precincts have no map shape; their votes (all races) are not on the map. Add an alias for them:")
        for (county, precinct), v in sorted(unplaced.items(), key=lambda kv: -kv[1])[:40]:
            say(f"    {county:14s} {precinct!r:42s} {v:,} votes")
    say(f"{year}: {sum(len(v) for v in per_county.values()):,} result lines, {len(shapes):,} shapes; {placed:,.0f} votes placed, {lost:,.0f} "
        f"(all races) in precincts with no shape in {time.time() - t0:.0f}s")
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


def load_bg_shapes():
    bg = gpd.read_file("zip://" + BG_ZIP_PATH).reset_index(drop=True)
    county = bg["COUNTYFP"].astype(str).str[-3:].map(COUNTIES)
    bg_m = bg.to_crs(EQUAL_AREA_CRS)
    bg_m["geometry"] = bg_m.geometry.make_valid()
    water = (pd.to_numeric(bg["ALAND"], errors="coerce").fillna(0) == 0).to_numpy()   # off the coast: no land, no people
    drop = bg["GEOID"].isin(DROP_BGS).to_numpy() | water
    if water.any():
        say(f"{int(water.sum())} water-only block groups are dropped: " + ", ".join(bg["GEOID"][water].astype(str)))
    return bg["GEOID"].astype(str).to_numpy(), county.to_numpy(), list(bg_m.geometry.values), drop


VOTE_COLS = ["unit", "contest", "district", "cid", "votes"]


def build_year(year, bg, points, counties=None):
    t0 = time.time()
    say(f"===== {year} =====")
    folder = os.path.join(OUT_DIR, year)
    os.makedirs(folder, exist_ok=True)
    common.fd_clear_old_files(folder, ["precincts", "blockgroups", "precincts_2024map"], counties)
    shapes, native, cands, ref = read_year(year)
    common.fd_contest_totals(native, "reported", TOTAL_CONTESTS)
    totals = native.groupby(["contest", "district", "cid"], as_index=False)["votes"].sum()
    cands = cands.merge(totals, on=["contest", "district", "cid"], how="left").fillna({"votes": 0})
    cands["votes"] = cands["votes"].round().astype(int)
    cands = cands.sort_values(["contest", "district", "cid"]).reset_index(drop=True)
    cands.to_csv(os.path.join(folder, "candidates.csv"), index=False,
                 header=["Contest", "District", "Candidate ID", "Candidate", "Party", "Incumbent", "Votes"])

    write_shapes(shapes, folder)
    county_of = dict(zip(shapes["prec_id"], shapes["county"]))
    layers = {"precincts": common.fd_write_county_csvs(native, "Precinct ID", county_of, cands, folder, "precincts", counties)}

    p24_ll = shapes.reset_index(drop=True) if year == "2024" else read_shapes("2024")[0].reset_index(drop=True)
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
    else:   # an older election's precincts are carried onto the 2024 precincts by overlap
        p24_geoms = [_only_polygons(g) for g in p24_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values]
        ov24 = common.fd_overlay_transfer(src_geoms, p24_geoms, f"{year} precincts -> 2024 precincts", points)
        alloc24 = common.fd_allocate(votes, src_ids, ov24, len(src_geoms))
        alloc24["unit"] = ids24[alloc24["target"].to_numpy()]
        m24 = alloc24[VOTE_COLS]
    ov = common.fd_overlay_transfer(src_geoms, b_geoms, f"{year} precincts -> block groups", points)
    keep = ~drop[ov["tid"]]
    ov = {k: v[keep] for k, v in ov.items()}
    alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
    alloc["unit"] = geoids[alloc["target"].to_numpy()]
    b = alloc[VOTE_COLS]
    common.fd_contest_totals(m24, "on 2024 precincts", TOTAL_CONTESTS)
    layers["map2024"] = common.fd_write_county_csvs(m24, "Precinct ID", dict(zip(ids24, p24_ll["county"])), cands, folder, "precincts_2024map", counties)
    common.fd_contest_totals(b, "on block groups", TOTAL_CONTESTS)
    layers["blockgroups"] = common.fd_write_county_csvs(b, "GEOID", dict(zip(geoids, bg_county)), cands, folder, "blockgroups", counties)
    sov = common.fd_reference_from_csv(os.path.join(RAW_DIR, f"county_totals_{year}.csv"))   # your own official county totals, if you add the file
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
    common.fd_write_report(OUT_DIR, YEARS, "Georgia")
    common.fd_ensure_demographics("GeorgiaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
