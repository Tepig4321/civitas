"""AlaskaData: turns Alaska's raw election files into Civitas's one standard format (the same one as CaliforniaData and MontanaData). Run it
by itself whenever the raw files change (it is not part of the build):

    python AlaskaData.py                    every year (2026, 2024, 2022, 2020, 2018, 2016)
    python AlaskaData.py 2024               only those years
    python AlaskaData.py --county=Anchorage --county="Fairbanks North Star"   only those boroughs' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Alaska/...    ak_gen_2022_prec.zip + the Division's "Results_per_Precinct_2022..." text file (2022: the RDH
                                             2022 precinct shapes with the votes in their columns and its README, and the Division's file to
                                             check every candidate's total), and ak_2024_gen_prec.zip (the Redistricting Data Hub's 2024 precinct shapes, which also hold the 2024
                                             votes in their columns, and its README: candidate names and parties) and 2024Results.csv (the
                                             Division of Elections' own precinct file: used for the registered voters of each precinct and to
                                             check every candidate's statewide total)
Writes  Election Info/Formatted Data/Alaska/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (registered voters). Longitudes west of the 180th meridian (the end of the
                                                     Aleutian Islands) are written as below -180 (the shapes are continuous across it), which is
                                                     what the app's map projection needs.
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <Borough>_precincts.csv                  votes in the election's own precincts
            <Borough>_precincts_2024map.csv          the same votes on the 2024 precincts (the app's precinct layer: the same file)
            <Borough>_blockgroups.csv                the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Alaska has no counties: the "county" of this program is the borough or census area (30 of them) where most of a precinct's adults live (its land area only if nobody lives in it).
Contests: PRS, USS, GOV, CNG (the one at-large U.S. House seat), SEN (State Senate), HSE (State House); district is two digits for the House
and the one letter (A to T) of a Senate district; statewide: none. Candidate ID = contest + party code + number (PREREP01); only unique
together with contest and district.

Where the votes come from:
  2024        the votes in the RDH 2024 precinct file (from the Division of Elections' results), on that file's own map, which is the app's
              map. The president's candidates are named by the top of the ticket (the surname only: "Harris/Walz" is Harris).
              Ranked-choice voting: these are FIRST-CHOICE (round 1) votes only. The RDH file says so, and so does the Division's
              file (one vote total per candidate, no later rounds), so none of the ranked-choice tabulation is in this data: the races where
              no candidate had more than half of the first choices are called "R1" in the app (see AlaskaMain). The Division reports
              absentee, questioned and overseas ballots by House district, not by precinct; the RDH file already shares them among
              the district's precincts in proportion to each precinct's votes in that race (its README says so), so every vote is on a shape.
              Ballot measures, the Supreme Court, the Court of Appeals and the other judges are not read.
  2022        the same kind of file (RDH 2022 precincts, the U.S. Senate, the governor, the U.S. House, State Senate and State House), on the
              2022 precinct map, which is not the 2024 one: a precinct with the same shape as a 2024 precinct is copied to it and the others
              are allocated by overlap. The Division's 2022 file is "Unofficial", RDH checked its totals against the official ones. Write-in
              columns are not read. The governor is named by the top of the ticket.
  2020        the Division's own results per precinct (AK2020.txt: president, U.S. Senate, U.S. House, State Senate, State House; its 441 precincts
              are the 2020 map of ak_2020.zip, matched by precinct number). The absentee, early and question ballots are reported by House
              district and the overseas ones for the state: they are shared among the precincts here, in proportion to each precinct's votes for
              the same candidate (see _read_rows_2020). Nothing is ranked-choice that year. The names and parties and the statewide check are
              from the Division's official Election Summary Report (ElectionSummaryReportRPT20.xml; RPT22 checks 2022).
  2026        the Division's official results per precinct (GA_ENR_Precinct_State_of_Alaska.csv: U.S. Senate, governor, U.S. House, State Senate,
              State House) on the 2024 map: its 402 precincts are the 2024 map's, by name. The district-level ballots ("District 10 - Absentee",
              "- Early Voting", "- Question") and "HD99 Fed Overseas Absentee" (the overseas federal ballots) are shared among the precincts as
              2020's are. The check: the totals of every House district's Statement of Votes Cast PDF (the 2026 folder, read with pdftotext).
  2018, 2016  the same kind of file as 2020 (2018resultsbyprecinct.txt: governor and U.S. House, odd-lettered State Senate seats and the State
              House; 2016resultsbyprct.txt: president, U.S. Senate, U.S. House, even-lettered State Senate seats and the State House), on the
              maps ak_2018.zip and ak_2016.zip, with the district-level ballots shared the same way. Each candidate's total is checked
              against the Division's statewide file (2018results.txt, 2016results.txt). Nothing is ranked-choice.
Moving votes: block groups, and the precincts of every older year onto the 2024 ones; they are allocated in proportion to the voting-age population
living in each overlap. The check compares the layers with the whole of each year's results."""
import csv
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from shapely import STRtree

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Alaska")
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Alaska")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Alaska")
EQUAL_AREA_CRS = "EPSG:3338"   # NAD83 / Alaska Albers (equal area; the CONUS Albers of the other states does not fit Alaska)
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_02_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_02_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "ak_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()   # block groups that are only sea would go here; none were checked yet (see the build's block group report)
ZIP_PATH = os.path.join(RAW_DIR, "ak_2024_gen_prec.zip")   # the RDH 2024 precinct shapes and votes
RDH_SHP = "ak_2024_gen_all_prec/ak_2024_gen_all_prec.shp"
RDH_DBF = "ak_2024_gen_all_prec/ak_2024_gen_all_prec.dbf"
README_NAME = "README.txt"
RESULTS_CSV = os.path.join(RAW_DIR, "2024Results.csv")   # the Division of Elections' precinct results (first choices only)
ZIP_2022 = os.path.join(RAW_DIR, "ak_gen_2022_prec.zip")   # the RDH 2022 precinct shapes and votes
ZIP_2020 = os.path.join(RAW_DIR, "ak_2020.zip")   # the 2020 precinct shapes (their vote columns are not read)
RESULTS_TXT_2020 = os.path.join(RAW_DIR, "AK2020.txt")   # the Division's 2020 results per precinct (and per district for the absentee, early and question ballots)
ZIP_2018 = os.path.join(RAW_DIR, "ak_2018.zip")   # the 2018 and 2016 precinct shapes (their vote columns are not read)
ZIP_2016 = os.path.join(RAW_DIR, "ak_2016.zip")
PRECINCT_TXT = {"2020": RESULTS_TXT_2020, "2018": os.path.join(RAW_DIR, "2018resultsbyprecinct.txt"),   # the Division's results per precinct
                "2016": os.path.join(RAW_DIR, "2016resultsbyprct.txt")}
STATE_TXT = {"2018": os.path.join(RAW_DIR, "2018results.txt"), "2016": os.path.join(RAW_DIR, "2016results.txt")}   # and for the whole state (the check)
TXT_YEARS = ("2020", "2018", "2016")   # the years read from those files, on shapes matched by precinct number
CSV_2026 = os.path.join(RAW_DIR, "GA_ENR_Precinct_State_of_Alaska.csv")   # the Division's 2026 results per precinct (official, one file for the state)
PDF_DIR_2026 = os.path.join(RAW_DIR, "2026")   # its Statement of Votes Cast, one PDF per House district (HD1.pdf ... HD40.pdf, HD99.pdf): the check
XML_OF = {"2022": os.path.join(RAW_DIR, "ElectionSummaryReportRPT22.xml"),   # the Division's official statewide results (the check of 2022 and 2020)
          "2020": os.path.join(RAW_DIR, "ElectionSummaryReportRPT20.xml")}
ZIP_OF = {"2024": ZIP_PATH, "2022": ZIP_2022, "2020": ZIP_2020, "2018": ZIP_2018, "2016": ZIP_2016}
SHP_OF = {"2024": RDH_SHP, "2022": "ak_gen_2022_prec.shp", "2020": "ak_2020.shp", "2018": "ak_2018.shp", "2016": "ak_2016.shp"}
DBF_OF = {"2024": RDH_DBF, "2022": "ak_gen_2022_prec.dbf"}
BASE_YEAR = "2024"   # the year whose precinct map is the app's map
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]   # newest first: the order the years are listed in the app
EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2024 precinct by at least this share of their union is the same precinct

CHECK_CONTESTS = ("PRS", "USS", "GOV", "CNG", "SEN", "HSE")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "CON": "CNG", "SEN": "SEN", "HSE": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "IND": "Independent", "OTH": "Other"}
# The parties of the README ("DEM", "REP", "LIB", and in 2024 also AIP Alaskan Independence, AUR Aurora, CON Constitution, ASP American
# Solidarity, VET Veterans, NOM nominated by petition, NON nonpartisan, UND undeclared). Nonpartisan and undeclared candidates are shown as
# Independent; every other party is "OTHER".
_PARTY_CODES = {"REP": "REP", "DEM": "DEM", "LIB": "LBT", "GRN": "GRN", "GRE": "GRN", "UND": "IND", "NON": "IND", "IND": "IND",
                "NA": "IND"}   # (GRE and NA: the 2016 and 2018 files' Green and non-affiliated)
# The 30 boroughs and census areas (Census Bureau 2020 county codes for Alaska, st02_ak_cou2020.txt), named without their type.
COUNTY_BY_FIPS = {"013": "Aleutians East", "016": "Aleutians West", "020": "Anchorage", "050": "Bethel", "060": "Bristol Bay",
                  "063": "Chugach", "066": "Copper River", "068": "Denali", "070": "Dillingham", "090": "Fairbanks North Star",
                  "100": "Haines", "105": "Hoonah-Angoon", "110": "Juneau", "122": "Kenai Peninsula", "130": "Ketchikan Gateway",
                  "150": "Kodiak Island", "158": "Kusilvak", "164": "Lake and Peninsula", "170": "Matanuska-Susitna", "180": "Nome",
                  "185": "North Slope", "188": "Northwest Arctic", "195": "Petersburg", "198": "Prince of Wales-Hyder", "220": "Sitka",
                  "230": "Skagway", "240": "Southeast Fairbanks", "275": "Wrangell", "282": "Yakutat", "290": "Yukon-Koyukuk"}
FIPS_OF = {v: k for k, v in COUNTY_BY_FIPS.items()}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTY_BY_FIPS.values()}


def say(msg):
    print(msg, flush=True)


def _clean(s):
    return " ".join(str(s).split())


_SUFFIX_WORDS = {"JR", "SR", "II", "III", "IV"}


def _display_name(raw):
    """"Hafner, Eric" is "Eric Hafner"; a suffix after the first names ("McNeill, Ruben A. Jr.") goes to the end ("Ruben A. McNeill Jr.")."""
    n = _clean(raw)
    if "," in n:
        last, first = [x.strip() for x in n.split(",", 1)]
        words = first.split()
        tail = []
        while words and words[-1].strip(".").upper() in _SUFFIX_WORDS:
            tail.insert(0, words.pop())
        n = " ".join(words + [last] + tail)
    return n


def _party(code):
    return _PARTY_CODES.get(_clean(code).upper().split("/")[0], "OTHER")   # (a ticket "DEM/NON" is its top candidate's party)


def _to_num(x):
    try:
        return int(round(float(str(x).replace(",", ""))))
    except ValueError:
        return 0


def _district_code(district):
    """A House district is two digits ("05"), a Senate district its letter ("D"), a statewide race has none."""
    return "%02d" % int(district) if district.isdigit() else district


# ---- 2024: the RDH file (shapes, votes in the columns, candidates in the README) ----------------------------------------------------
# A column is `G24PRE<party letter><first letters of the surname>` for the president, GCONAL<party><3> for the one at-large U.S. House seat,
# GSL<district 2 digits><party><3> for the State House and GSU<district letter><party><3> for the State Senate. The README lists each column's
# candidate: "GSL01NECH  House District 1-:-Echohawk, Grant-:-NON" (title, name, party).
_README_LINE = re.compile(r"^(\S+)\s+(.*?)-:-(.*?)-:-(\w+)\s*$")
# The 2022 README has no titles: "GSL01NORT  Ortiz, Daniel H. "Dan" - NON" (column, name, party); write-in columns have no party and are skipped.
_README_LINE_22 = re.compile(r"^(\S+)\s+(.*?)\s+-\s+(\w+)\s*$")
_RDH_CANDS = {}


def _rdh_race(col):
    """(office code, district) of an RDH column, or None for a race this app does not show (ballot measures and judges)."""
    if re.match(r"^G\d\dPRE", col):
        return "PRE", ""
    if re.match(r"^G\d\dUSS", col):
        return "USS", ""
    if re.match(r"^G\d\dGOV", col):
        return "GOV", ""
    if re.match(r"^G(\d\d)?CON", col):
        return "CON", "01"   # Alaska's one at-large seat
    m = re.match(r"^GSL(\d\d)", col)
    if m:
        return "HSE", str(int(m.group(1)))
    m = re.match(r"^GSU([A-T])", col)
    if m:
        return "SEN", m.group(1)
    return None


def _rdh_candidates(year="2024"):
    """{column: ((office, district), display name, party code, README title, README name)} from the README of the RDH file of a year
    (the title is "" in 2022)."""
    if year not in _RDH_CANDS:
        with zipfile.ZipFile(ZIP_OF[year]) as z:
            text = z.read(README_NAME).decode("utf-8", "replace")
        found = {}
        for line in text.split("\n"):
            if year == "2022":
                m = _README_LINE_22.match(line.rstrip())
                if not (m and _rdh_race(m.group(1))):
                    continue
                title, name, party = "", m.group(2).strip(), m.group(3)
            else:
                m = _README_LINE.match(line.rstrip())
                if not (m and _rdh_race(m.group(1))):
                    continue
                title, name, party = m.group(2).strip(), m.group(3).strip(), m.group(4)
            race = _rdh_race(m.group(1))
            ticket = race[0] in ("PRE", "GOV")
            shown = _display_name(name.split("/")[0]) if ticket else _display_name(name)   # the ticket's top: "Harris/Walz" -> "Harris"
            found[m.group(1)] = (race, shown, party, title, name)
        _RDH_CANDS[year] = found
    return _RDH_CANDS[year]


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


def _read_rows(year):
    """[(precinct, office, district, name, party, votes)] of the RDH file's vote columns, names and parties from its README. A precinct
    is its UNIQUE_ID ("01-600 Ketchikan No. 1")."""
    if year in TXT_YEARS:
        return _read_rows_txt(year)
    if year == "2026":
        return _read_rows_2026()
    cands = _rdh_candidates(year)
    out = []
    for r in _read_dbf(ZIP_OF[year], DBF_OF[year]):
        precinct = _clean(r["UNIQUE_ID"])
        for col, (race, name, party, _title, _raw) in cands.items():
            v = _to_num(r.get(col, 0))
            if v:
                out.append((precinct, race[0], race[1], name, _party(party), v))
    return out


def _registered():
    """{precinct number ("01-600"): registered voters} from the Division's results file (every line of a precinct repeats the number)."""
    out = {}
    with open(RESULTS_CSV, encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["Pct_Id"] and r["Pct_Id"] not in out:
                out[r["Pct_Id"]] = _to_num(r["Reg_voters"])
    return out


def _title_race(title):
    """(office, district) of a contest title of the Division's files ("U.S. Senator", "House District 6"), or None for the measures and judges."""
    title = _clean(title).upper().replace("U.S.", "US")   # ("U.S. Senator" in 2020 and 2022, "US SENATOR" in 2016 and 2018)
    if title.startswith("US PRESIDENT"):
        return "PRE", ""
    if title == "US SENATOR":
        return "USS", ""
    if title == "US REPRESENTATIVE":
        return "CON", "01"
    if title.startswith("GOVERNOR"):
        return "GOV", ""
    m = re.match(r"^SENATE DISTRICT ([A-T])$", title)
    if m:
        return "SEN", m.group(1)
    m = re.match(r"^HOUSE DISTRICT (\d+)$", title)
    if m:
        return "HSE", str(int(m.group(1)))
    return None


def _key_name(office, raw):
    """A candidate's name as the check compares it: without commas and quotes, and for a ticket (president, governor) the first surname."""
    if office in ("PRE", "GOV"):
        raw = re.split(r",|\s{2,}", raw.split("/")[0].strip())[0]   # (the Division's per-precinct file has no commas: "Biden  Joseph R.")
    raw = "".join(ch for ch in unicodedata.normalize("NFKD", raw) if not unicodedata.combining(ch))   # ("Löki" and "Loki" are the same name)
    return _clean(raw.replace('"', " ").replace(",", " "))


def _ticket_name(raw):
    """The president's or governor's candidate by the top of the ticket, surname only: "Biden, Joseph R. Jr. / Harris, Kamala D." is Biden."""
    return _display_name(raw.split("/")[0].split(",")[0])


def _xml_candidates(year):
    """[((office, district), raw name, party code, statewide votes)] of the Division's official Election Summary Report of a year (an XML
    file with every candidate's total; write-ins, measures and judges are left out)."""
    root = ET.parse(XML_OF[year]).getroot()
    tag = lambda e: e.tag.split("}")[-1]
    out = []
    for contest in root.iter():
        if tag(contest) != "ContestIdGroup":
            continue
        race = _title_race(contest.get("contestId", ""))
        if race is None:
            continue
        for ch in contest.iter():
            if tag(ch) != "candidateNameTextBox4":
                continue
            party, total = "", None
            for d in ch:
                if tag(d) == "Textbox2":
                    party = d.get("Textbox14", "")
                elif tag(d) == "Textbox13":
                    total = _to_num(d.get("vot8", 0))
            name = (ch.get("candidateNameTextBox4") or "").strip()
            if total is not None and name and not name.lower().startswith("write"):
                out.append((race, name, party, total))
    return out


def _txt_lines(year):
    """[(label, contest title, candidate, party, votes)] of the Division's per-precinct file of a year. 2020's has doubled quotes and no
    commas in the names; 2016 and 2018 are plain ("01-446 Aurora" ,"US SENATOR" ,"Murkowski, Lisa" ,"REP" ,"Total" ,465 ,)."""
    out = []
    with open(PRECINCT_TXT[year], encoding="utf-8", errors="replace", newline="") as fh:
        for r in csv.reader(fh):
            if year == "2020":
                if len(r) >= 8:
                    out.append((r[0].strip(), _clean(r[1].replace('"', " ")), r[4].strip().strip('"').strip(), r[5].strip('"').strip(), _to_num(r[7])))
            else:
                r = [c.strip() for c in r]
                if r and r[-1] == "":
                    r = r[:-1]
                if len(r) >= 6:
                    out.append((r[0], _clean(r[1]), r[2], r[3], _to_num(r[5])))
    return out


def _official_candidates(year):
    """[((office, district), raw name, party code, statewide votes)] of the Division's statewide results of a year: the XML Election Summary
    Report (2022, 2020) or the statewide text file (2018, 2016)."""
    if year in XML_OF:
        return _xml_candidates(year)
    out = []
    with open(STATE_TXT[year], encoding="utf-8", errors="replace", newline="") as fh:
        for r in csv.reader(fh):
            r = [c.strip() for c in r]
            if r and r[-1] == "":
                r = r[:-1]
            if len(r) < 5 or r[1] in _STAT_LINES or r[1].lower().startswith("write"):
                continue
            race = _title_race(r[0])
            if race is not None:
                out.append((race, r[1], r[2], _to_num(r[4])))
    return out


def _check_official(rows, year="2024"):
    """Compare every candidate's statewide total in the data with the Division's own official results: 2024Results.csv (first choices),
    and for the other years the Division's statewide results (the Election Summary Report XML of 2022 and 2020, the statewide text files of
    2018 and 2016)."""
    ours = {}
    for precinct, office, district, name, party, v in rows:
        ours[(office, district, name)] = ours.get((office, district, name), 0) + v
    if year == "2026":
        return _check_2026(ours)
    bad, missing, checked = 0, 0, 0
    if year == BASE_YEAR:
        cands = _rdh_candidates(year)
        official = {}
        with open(RESULTS_CSV, encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                k = (_clean(r["Contest_title"]), _clean(r["candidate_name"]))
                official[k] = official.get(k, 0) + _to_num(r["total_votes"])
        entries = [(race, name, official.get((_clean(title), _clean(raw))), "%s / %s" % (title, raw))
                   for race, name, _party, title, raw in cands.values()]
    else:
        official = {(race[0], race[1], _key_name(race[0], raw)): total for race, raw, _party, total in _official_candidates(year)}
        if year == "2022":
            entries = [(race, name, official.get((race[0], race[1], _key_name(race[0], raw))), "%s %s / %s" % (race[0], race[1], raw))
                       for race, name, _party, _title, raw in _rdh_candidates(year).values()]
        else:
            entries = [(race, _shown_name(race, raw), total, "%s %s / %s" % (race[0], race[1], raw))
                       for race, raw, _party, total in _official_candidates(year)]
    for race, name, want, label in entries:
        checked += 1
        if want is None:
            missing += 1
            say(f"  CHECK: {label} is not in the Division's file")
            continue
        got = round(ours.get((race[0], race[1], name), 0))
        if got != want:
            bad += 1
            say(f"  CHECK: {label}: the data has {got:,}, the Division's file {want:,}")
    say(f"  CHECK {year}: {checked - bad - missing} of {checked} candidates have the same statewide total as the Division's official results"
        + (f" ({bad} differ, {missing} missing)" if bad or missing else ""))


def _shown_name(race, raw):
    return _ticket_name(raw) if race[0] in ("PRE", "GOV") else _display_name(raw)


# ---- 2020, 2018, 2016: the Division's results per precinct (AK2020.txt, 2018resultsbyprecinct.txt, 2016resultsbyprct.txt) -----------------------------------------------------------------------
# The file has a line per precinct, contest and candidate: "06-005 Anderson", "House District 6", "Verhagen  Elijah M.", "REP", votes. The
# absentee, early-voting and question ballots are reported by House district ("District 6 - Absentee ...") and the federal overseas ones for
# the state ("HD99 Fed Overseas Absentee"), not by precinct: each of those votes is shared among the district's (or the state's) precincts in
# proportion to the precinct's votes for the same candidate (the way the RDH did it for 2022 and 2024); a candidate with no precinct votes
# there shares by the precinct's votes in the race, and a race with none by equal parts. Names and parties come from the Division's XML.
_STAT_LINES = {"Number of Precincts for Race", "Number of Precincts Reporting", "Registered Voters", "Times Counted", "Number of Precincts"}


# ---- 2026: the Division's results per precinct (GA_ENR_Precinct_State_of_Alaska.csv) -------------------------------------------------
# A line per precinct (and per district-level "precinct": "District 10 - Absentee", "- Early Voting", "- Question", and "HD99 Fed Overseas
# Absentee"), contest and candidate, with the votes by kind of ballot and their total (total_votes). The district-level ballots are shared
# among the precincts the way 2020's are. There is no write-in line. The precincts are those of the 2024 map, by name.
def _csv_2026():
    """[(label, contest title, candidate name, party code, total votes)] of the 2026 file."""
    out = []
    with open(CSV_2026, encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            out.append((_clean(r["Precinct_name"]), _clean(r["Contest_title"]), _clean(r["candidate_name"]), _clean(r["Party_Code"]),
                        _to_num(r["total_votes"])))
    return out


def _read_rows_2026():
    """[(precinct name, office, district, name, party code, votes)] of 2026, the district-level ballots shared among the precincts."""
    cands, own, extra = {}, {}, {}
    for label, title, raw, party, v in _csv_2026():
        race = _title_race(title)
        if race is None or raw.lower().startswith("write"):
            continue
        key = (race, _key_name(race[0], raw))
        cands.setdefault(key, (_shown_name(race, raw), party))
        if re.match(r"^\d\d-\d", label):
            d = own.setdefault(key, {})
            d[label] = d.get(label, 0) + v
            continue
        m = re.match(r"^District (\d+)", label)
        if m or label.startswith("HD99"):
            extra.setdefault(key, []).append((int(m.group(1)) if m else None, v))
    return _share_district_votes(own, extra, cands)


def _pdf_totals(path):
    """{contest title: [votes of its candidates in the PDF's column order, write-ins, total]} from the "State - Total" line of each contest of
    one Statement of Votes Cast PDF (read with poppler's pdftotext, which keeps each table row on one line with -raw)."""
    text = subprocess.run([shutil.which("pdftotext"), "-raw", "-enc", "UTF-8", path, "-"], capture_output=True, text=True, encoding="utf-8",
                          errors="replace").stdout
    out = {}
    for page in text.split("\f"):   # (a form feed ends each page; its first line is "Page: 2 of 21 date", the next is the contest's title)
        lines = [ln.strip() for ln in page.split("\n") if ln.strip()]
        if len(lines) < 2 or not lines[0].startswith("Page:"):
            continue
        title = lines[1]
        for ln in lines:
            if ln.startswith("State - Total") and "%" in ln and ln.count("%") > 1:
                nums = [t.replace(",", "") for t in ln[len("State - Total"):].split() if not t.endswith("%")]
                if all(t.isdigit() for t in nums):
                    out[title] = [int(t) for t in nums]
    return out


def _check_2026(ours):
    """Check the 2026 data: every candidate's statewide total after the district-level ballots were shared must equal the file's own total,
    and, when pdftotext is available, every House district's totals in the file must equal the Statement of Votes Cast PDF of that district."""
    raw = {}
    for label, title, name, party, v in _csv_2026():
        race = _title_race(title)
        if race is not None and not name.lower().startswith("write"):
            k = (race[0], race[1], _shown_name(race, name))
            raw[k] = raw.get(k, 0) + v
    bad = [k for k, v in raw.items() if round(ours.get(k, 0)) != v]
    for k in bad[:20]:
        say(f"  CHECK: {k}: the data has {round(ours.get(k, 0)):,}, the file {raw[k]:,}")
    say(f"  CHECK 2026: {len(raw) - len(bad)} of {len(raw)} candidates keep their statewide total after sharing the district-level ballots")
    if not shutil.which("pdftotext") or not os.path.isdir(PDF_DIR_2026):
        say("  CHECK 2026: pdftotext (poppler) or the 2026 folder of House district PDFs was not found: the PDFs were not checked")
        return
    # the file's votes by House district: its precincts (they start with the district number), its "District N - ..." lines, and HD99
    order, by_hd = {}, {}
    for label, title, name, party, v in _csv_2026():
        m = re.match(r"^(\d\d)-\d", label) or re.match(r"^District (\d+) ", label)
        hd = int(m.group(1)) if m else 99 if label.startswith("HD99") else None
        if hd is None:
            continue
        order.setdefault(title, [])
        if name not in order[title]:
            order[title].append(name)
        by_hd.setdefault((hd, title), {})
        by_hd[(hd, title)][name] = by_hd[(hd, title)].get(name, 0) + v
    done = wrong = 0
    for hd in sorted({k[0] for k in by_hd}):
        path = os.path.join(PDF_DIR_2026, "HD%d.pdf" % hd)
        if not os.path.exists(path):
            say(f"  CHECK 2026: {path} is missing")
            continue
        for title, vec in _pdf_totals(path).items():
            if _title_race(title) is None or (hd, title) not in by_hd:
                continue
            names = [n for n in order[title] if not n.lower().startswith("write")]
            have = [by_hd[(hd, title)].get(n, 0) for n in names]
            done += 1
            if vec[:len(names)] != have or len(vec) != len(names) + 2:
                wrong += 1
                say(f"  CHECK: House district {hd}, {title}: the PDF has {vec}, the file {have}")
    say(f"  CHECK 2026: {done - wrong} of {done} contests of the House district PDFs have the same totals as the file"
        + (f" ({wrong} differ)" if wrong else ""))


def _read_rows_txt(year):
    """[(precinct number, office, district, name, party code, votes)] of 2020, 2018 or 2016, the district-level ballots shared among the
    precincts."""
    cands = {}
    for race, raw, party, _total in _official_candidates(year):
        cands[(race, _key_name(race[0], raw))] = (_shown_name(race, raw), party)
    own = {}      # (race, key) -> {precinct number: votes}
    extra = {}    # (race, key) -> [(house district number or None for the whole state, votes)]
    for label, title, name, _party_code, v in _txt_lines(year):
        race = _title_race(title)
        if race is None or name in _STAT_LINES or name.lower().startswith("write"):
            continue
        key = (race, _key_name(race[0], name))
        if key not in cands:
            continue
        if re.match(r"^\d\d-\d", label):
            d = own.setdefault(key, {})
            d[label.split(" ")[0]] = d.get(label.split(" ")[0], 0) + v
            continue
        m = re.match(r"^District (\d+)", label)
        if m or label.startswith("HD99"):
            extra.setdefault(key, []).append((int(m.group(1)) if m else None, v))
    return _share_district_votes(own, extra, cands)


def _share_district_votes(own, extra, cands):
    """[(unit, office, district, name, party code, votes)]: the votes of each unit (a precinct number or name, which starts with its House
    district number "06-005") plus the district-level ballots (`extra`: (House district number, or None for the whole state, votes) for each
    candidate) shared among the district's (or the state's) units in proportion to each unit's votes for the same candidate; with none, by the
    unit's votes in the race, and with none, in equal parts."""
    numbers = sorted({n for d in own.values() for n in d})
    in_hd = {}
    for n in numbers:
        in_hd.setdefault(int(n[:2]), []).append(n)
    race_total = {}   # (race, precinct number) -> votes of every candidate of the race there
    for (race, _k), d in own.items():
        for n, v in d.items():
            race_total[(race, n)] = race_total.get((race, n), 0) + v
    out = []
    for key, d in own.items():
        race = key[0]
        shared = dict(d)
        for hd, v in extra.get(key, []):
            targets = in_hd.get(hd, []) if hd is not None else numbers
            for weights in ([d.get(n, 0) for n in targets], [race_total.get((race, n), 0) for n in targets],
                            [1] * len(targets) if hd is not None else []):
                if sum(weights) > 0:
                    break
            else:
                continue
            tot = float(sum(weights))
            for n, w in zip(targets, weights):
                if w:
                    shared[n] = shared.get(n, 0) + v * w / tot
        name, party = cands[key]
        for n, v in shared.items():
            if v:
                out.append((n, race[0], race[1], name, _party(party), v))
    return out


def _read_official(year):
    """({precinct: {field: votes}}, {(office, district): [(field, name, party)]}) of the election. A field is `office|district|name`.
    The candidates of a race are those with votes."""
    rows = _read_rows(year)
    _check_official(rows, year)
    precincts, cands, parties, totals = {}, {}, {}, {}
    for precinct, office, district, name, party, v in rows:
        fld = "%s|%s|%s" % (office, district, name)
        votes = precincts.setdefault(precinct, {})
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
    """Hands out the candidate ids (PREREP01) and keeps the candidate table."""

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


def _unwrap(geom):
    """A lon/lat geometry with the longitudes east of 0 (the Aleutian Islands past the 180th meridian, where the Census and the state cut
    their files) moved to below -180, so Alaska is one continuous piece. Alaska has no land at positive longitudes otherwise."""
    if geom is None or geom.is_empty:
        return geom
    return shapely.transform(geom, lambda c: np.column_stack([np.where(c[:, 0] > 0, c[:, 0] - 360.0, c[:, 0]), c[:, 1]]))


_POP_POINTS = {}


def _pop_points():
    """Where Alaska's adults live (2020 block points weighted by voting-age population), read once."""
    if "points" not in _POP_POINTS:
        _POP_POINTS["points"] = common.fd_dasymetric_points(BLOCK20_ZIP, BLOCK_VAP20_CSV, EQUAL_AREA_CRS)
    return _POP_POINTS["points"]


def _borough_fips(frame_ll):
    """The borough or census area (county code, "020") where most of each precinct's adults live, from the 2025 block groups' counties
    (the votes are moved onto block groups by population, so the borough must follow the people: a huge precinct such as Valdez No. 3 or
    North Douglas can hold more land in one borough than its voters live in). A precinct with no population in any block group takes the
    borough holding most of its area; one that touches no block group takes the nearest one's."""
    bg = gpd.read_file("zip://" + BG_ZIP_PATH).reset_index(drop=True)
    fips = bg["COUNTYFP"].astype(str).str[-3:].to_numpy()
    bg_m = bg.to_crs(EQUAL_AREA_CRS)
    bg_geoms = [_only_polygons(g) for g in bg_m.geometry.make_valid().values]
    src = [_only_polygons(g) for g in frame_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values]
    ov = common.fd_overlay_transfer(src, bg_geoms, "precincts -> boroughs", _pop_points())
    area, pop = {}, {}
    for p, t, a, f in zip(ov["pid"].tolist(), ov["tid"].tolist(), ov["a"].tolist(), ov["f"].tolist()):
        d = area.setdefault(p, {})
        d[fips[t]] = d.get(fips[t], 0.0) + a
        if f > 0:
            e = pop.setdefault(p, {})
            e[fips[t]] = e.get(fips[t], 0.0) + f
    area = {p: pop.get(p, d) for p, d in area.items()}   # the people where there are any, else the land
    tgt = np.empty(len(bg_geoms), dtype=object)
    tgt[:] = bg_geoms
    tree = STRtree(tgt)
    out = []
    for i, g in enumerate(src):
        if i in area:
            out.append(max(area[i], key=area[i].get))
        else:
            near = tree.query_nearest(g)
            out.append(fips[int(near[0])] if len(near) else "")
    return out


_BASE = {}


def _wrap180(geom):
    """Longitudes past 180 (a file in Web Mercator can run on across the meridian) wrapped to -180..180, the way the 2024 file has them."""
    if geom is None or geom.is_empty:
        return geom
    return shapely.transform(geom, lambda c: np.column_stack([np.where(c[:, 0] > 180, c[:, 0] - 360.0, c[:, 0]), c[:, 1]]))


def shapes_year(year):
    """The precinct map of one election: (frame lon/lat, {precinct (UNIQUE_ID): row}). Longitudes are as the file has them (cut at the
    180th meridian); write_shapes moves the western Aleutians to below -180. The 2024 map is the app's precinct layer; 2022 has its own
    (registered voters are only known for the 2024 map)."""
    if year == "2026":
        return shapes_year(BASE_YEAR)   # 2026 is on the 2024 map: the Division's 2026 file has exactly the 402 precincts of the 2024 map, by name
    if year in _BASE:
        return _BASE[year]
    gdf = gpd.read_file("zip://%s!%s" % (ZIP_OF[year], SHP_OF[year])).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = [_wrap180(g) for g in gdf.geometry.make_valid().values]
    names = [_clean(u) for u in gdf["NAME" if year in TXT_YEARS else "UNIQUE_ID"]]   # (those files' own name column)
    fips = _borough_fips(gdf)
    reg = _registered() if year == BASE_YEAR else {}
    frame = gpd.GeoDataFrame({"prec_id": _unique(names), "prec_name": names, "county": [COUNTY_BY_FIPS.get(f, "Borough " + f) for f in fips],
                              "countyfp": ["02" + f for f in fips], "totreg": [float(reg.get(n.split(" ")[0], 0)) for n in names]},
                             geometry=list(gdf.geometry.values), crs="EPSG:4326")
    say(f"{year} precinct map: {len(frame):,} precincts in {frame['county'].nunique()} boroughs and census areas, "
        f"{int(frame['totreg'].sum()):,} registered voters")
    index = {}
    for i, n in enumerate(names):
        # those years' results are by precinct number ("06-005"): the names of the Division's file and of the map differ in some precincts
        index.setdefault(n.split(" ")[0] if year in TXT_YEARS else n, i)
    _BASE[year] = (frame, index)
    return _BASE[year]


def shapes_base():
    """The 2024 precinct map (the app's precinct layer)."""
    return shapes_year(BASE_YEAR)


def read_year(year):
    """(sets, candidate frame, reference borough totals) of one election. Each set is {"name", "shapes" (lon/lat), "votes", "direct"}:
    `direct` sets are on the 2024 precincts themselves (their votes are the 2024 map's votes); Alaska has one set a year: 2024 on its own
    map (direct), 2022 on the 2022 precincts (moved onto the 2024 ones by build_year)."""
    t0 = time.time()
    precincts, cands = _read_official(year)
    reg = Registry()
    cid_of = {}
    order = lambda c: (c[2] != "DEM", c[2] != "REP", c[1])
    for (office, district), lst in sorted(cands.items()):
        contest, dist = OFFICE_CONTEST[office], _district_code(district)
        for fld, name, party in sorted(lst, key=order):
            cid_of[fld] = (contest, dist, reg.cid(contest, dist, name, party))
    frame, index = shapes_year(year)
    ids = frame["prec_id"].to_numpy()
    pairs, lost = [], 0.0
    for key, votes in precincts.items():
        i = index.get(key)
        if i is None:
            lost += sum(votes.values())
        else:
            pairs.append((i, votes))
    county_of = frame["county"].to_numpy()
    rows = [(county_of[i], cid_of[f][0], cid_of[f][2], v) for i, vs in pairs for f, v in vs.items() if f in cid_of]
    ref = pd.DataFrame(rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()
    rows = [(ids[i], cid_of[f][0], cid_of[f][1], cid_of[f][2], v) for i, votes in pairs for f, v in votes.items() if v and f in cid_of]
    votes = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
    votes = votes.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    sets = [{"name": "", "shapes": frame, "votes": votes, "direct": year in (BASE_YEAR, "2026")}]
    say(f"{year}: {len(precincts):,} results precincts, {len(frame):,} shapes; {votes['votes'].sum():,.0f} votes placed, {lost:,.0f} (all races) "
        f"with no matching shape in {time.time() - t0:.0f}s")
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
    shapes_ll["geometry"] = [_unwrap(_only_polygons(g)) for g in shapes_ll.geometry.values]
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
    common.fd_contest_totals(native, "reported", ("PRS", "USS", "GOV", "CNG"))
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

    base_ll = shapes_base()[0]   # the app's precincts, the 2024 map
    ids_base = base_ll["prec_id"].astype(str).to_numpy()
    base_geoms = [_only_polygons(g) for g in base_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values]
    geoids, bg_county, b_geoms, drop = bg
    on_base, bgs = [], []
    for s in sets:
        shapes_m = s["shapes"].reset_index(drop=True).to_crs(EQUAL_AREA_CRS)
        src_ids = shapes_m["prec_id"].to_numpy()
        votes = s["votes"]
        if counties:   # only the chosen boroughs' precincts need moving (the overlay is the slow part)
            pick = shapes_m["county"].isin(counties).to_numpy()
            shapes_m, src_ids = shapes_m[pick], src_ids[pick]
            votes = votes[votes["unit"].isin(set(src_ids))]
        src_geoms = [_only_polygons(g) for g in shapes_m.geometry.make_valid().values]
        label = f"{year} {s['name'] or 'statewide'}"
        if s["direct"]:
            on_base.append(votes)   # already on the 2024 precincts
        else:
            ov = common.fd_overlay_transfer(src_geoms, base_geoms, f"{label} precincts -> 2024 precincts", points)
            same = _same_shape_rows(ov, src_geoms, base_geoms)
            copied = np.zeros(len(src_geoms), dtype=bool)
            copied[ov["pid"][same]] = True
            say(f"  {int(copied.sum()):,} of {len(src_geoms):,} precincts have the same shape as a 2024 precinct and are copied; "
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
    m24 = pd.concat(on_base, ignore_index=True).groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    common.fd_contest_totals(m24, "on 2024 precincts", ("PRS", "USS", "GOV", "CNG"))
    layers["map2024"] = common.fd_write_county_csvs(m24, "Precinct ID", dict(zip(ids_base, base_ll["county"])), cands, folder, "precincts_2024map", counties)
    b = pd.concat(bgs, ignore_index=True)
    common.fd_contest_totals(b, "on block groups", ("PRS", "USS", "GOV", "CNG"))
    layers["blockgroups"] = common.fd_write_county_csvs(b, "GEOID", dict(zip(geoids, bg_county)), cands, folder, "blockgroups", counties)
    common.fd_validate(year, folder, layers, counties, ref, CHECK_CONTESTS)
    say(f"{year} done in {time.time() - t0:.0f}s")


def main(argv):
    counties = []
    for a in argv:
        if a.startswith("--county="):
            for name in a.split("=", 1)[1].split(","):
                if name.strip().lower() not in _COUNTY_BY_LOWER:
                    raise SystemExit(f"unknown borough or census area {name!r}; choose from {sorted(_COUNTY_BY_LOWER.values())}")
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
    common.fd_write_report(OUT_DIR, YEARS, "Alaska")
    common.fd_ensure_demographics("AlaskaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
