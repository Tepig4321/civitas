"""WashingtonData: turns Washington's raw election files into Civitas's one standard format (the same one as CaliforniaData and
OregonData). Run it by itself whenever the raw files change (it is not part of the build):

    python WashingtonData.py                    every year (2026, 2024, 2022, 2020, 2018, 2016)
    python WashingtonData.py 2024 2022          only those years (do 2024 first if its map has never been written)
    python WashingtonData.py --county=King --county="Pend Oreille"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Washington/...  (the Secretary of State's precinct maps and results, King County's own precinct results,
                                                  the candidate lists, and the county results files used for the check)
Writes  Election Info/Formatted Data/Washington/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   that election's precinct map, lon/lat (EPSG:4326): prec_id (the St_Code), prec_name,
                                                     county, countyfp, totreg (registered voters, 2024 only)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2024map.csv           the same votes moved onto the 2024 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS (U.S. Senate), GOV, LTG, SOS, TRS, AUD, ATG, CPL (public lands), SPI (schools), INC (insurance), CNG (U.S. House),
SEN (State Senate), HS1 and HS2 (the State House has two seats per district: position 1 and 2); district is two digits.
Candidate ID = contest + party code + number (CNGDEM01), unique only together with contest and district. Washington's top-two primary
often leaves two candidates of one party: they are DEM01 and DEM02 in ballot order.

The matching of results to precinct maps is the code the old washington.py used, carried over unchanged: the 2024 results are the
Secretary of State's GIS-Ready CSVs (joined by St_Code), 2016-2022 and 2026 each have their own precinct map and results file, King County's
precinct results come from its own files, and a candidate's party comes from the candidate lists. Votes are moved between maps in
proportion to the voting-age population living in each overlap. The county results files (20241105_allcounties.csv and so on, and the 2026
"All Results" xlsx) are used to check the totals; the 2026 file has no statewide races, so only its district races are checked."""
import csv
import glob
import html
import io
import json
import os
import re
import sys
import time
import unicodedata
import zipfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
_RAW_CANDIDATES = [os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Washington"), os.path.join(CIVITAS_DIR, "Election Info", "Washington")]
RAW_DIR = next((p for p in _RAW_CANDIDATES if os.path.exists(os.path.join(p, "Statewide_Precincts_2024General_1.zip"))), _RAW_CANDIDATES[0])
ELECTION_DIR = RAW_DIR   # (the pasted-in code below calls it that)
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Washington")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Washington")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_53_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_53_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "wa_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block (made by the first build)
DROP_BGS = ("530099901000", "530279900000", "530299922010", "530319900000", "530339901000", "530359901000", "530499901000",
            "530559901000", "530579901000", "530619900020", "530619901000")   # offshore water-only block groups
ZIP_PATH = os.path.join(ELECTION_DIR, "Statewide_Precincts_2024General_1.zip")   # the Secretary of State's 2024 precinct shapes
PRECINCT_SHP = "Statewide_Precincts_2024General.shp"   # inside that zip
RESULTS_ZIP = os.path.join(ELECTION_DIR, "2024Gen_Precinct_Results_GIS-Ready.zip")   # the 2024 general election, one row per precinct
CANDIDATES_CSV = os.path.join(ELECTION_DIR, "24CandidateList.csv")   # who ran in the 2024 general election, and their party preference
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]
COUNTIES = {
    "001": "Adams", "003": "Asotin", "005": "Benton", "007": "Chelan", "009": "Clallam", "011": "Clark", "013": "Columbia",
    "015": "Cowlitz", "017": "Douglas", "019": "Ferry", "021": "Franklin", "023": "Garfield", "025": "Grant", "027": "Grays Harbor",
    "029": "Island", "031": "Jefferson", "033": "King", "035": "Kitsap", "037": "Kittitas", "039": "Klickitat", "041": "Lewis",
    "043": "Lincoln", "045": "Mason", "047": "Okanogan", "049": "Pacific", "051": "Pend Oreille", "053": "Pierce", "055": "San Juan",
    "057": "Skagit", "059": "Skamania", "061": "Snohomish", "063": "Spokane", "065": "Stevens", "067": "Thurston", "069": "Wahkiakum",
    "071": "Walla Walla", "073": "Whatcom", "075": "Whitman", "077": "Yakima",
}
STATEWIDE_CONTEST = {"PRS": "PRS", "SEN": "USS", "GOV": "GOV", "LTG": "LTG", "SOS": "SOS", "TRE": "TRS", "AUD": "AUD", "ATG": "ATG",
                     "CPL": "CPL", "SPI": "SPI", "INC": "INC"}   # code in a race prefix (G24GOV) -> contest
CHECK_CONTESTS = ("PRS", "USS", "GOV", "LTG", "SOS", "TRS", "AUD", "ATG", "CPL", "SPI", "INC", "CNG", "SEN", "HS1", "HS2")
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "CON": "Conservative", "LBT": "Libertarian", "IND": "Independent", "OTH": "Other"}
SOV_FILES = {"2024": "20241105_allcounties.csv", "2022": "20221108_allcounties.csv", "2020": "20201103_allcounties.csv",
             "2018": "20181106_allcounties.txt", "2016": "20161108_allcounties.txt"}
SOV_2026 = "All Results_986db492-64e3-40aa-8634-eccbf1a05aee.xlsx"   # the county results of 2026 (a "Precinct Results" sheet with county rows)


def say(msg):
    print(msg, flush=True)


# ---- code carried over from the old washington.py: the election files, candidate lists, King County and precinct matching ----

OLD_ELECTIONS = {
    # 2026 is read from the Secretary of State's results export (an xlsx, one row per precinct, race and choice, with the county's and the
    # precinct's NAME but no precinct code; see _xlsx_results), joined to the 2026 precinct map by name. "splits" is the map of the
    # precinct parts (a precinct cut by district lines, named like 484.01): the results name some precincts by part ("484 - 01"), and the
    # part's St_Code is the precinct it belongs to. The xlsx's King County precinct rows were all 0 (King had not posted), so King's own
    # final results file ("king_csv", the same layout as 2022's) replaces them; its precinct names end in the precinct's code on the map
    # ("SHL 32-0001" is KI00000001), which "king_dash" uses to find the precinct.
    "2026": {"date": "Nov. 3, 2026", "shapes": os.path.join(ELECTION_DIR, "Statewide_Precincts_2026General_0.zip"),
             "results": os.path.join(ELECTION_DIR, "Results_a64121e6-3e56-43b3-aea8-7bab4a342615.xlsx"),
             "cands": os.path.join(ELECTION_DIR, "CandidateList.csv"), "kind": "list", "xlsx": True,
             "splits": os.path.join(ELECTION_DIR, "Statewide_Splits_2026General.zip"),
             "king_csv": os.path.join(ELECTION_DIR, "king_2026final-results-report.csv"), "king_dash": True,
             # Snohomish County's own precinct map (Precinct = the code after "SN", Name): six precincts created after the state's map
             # (Warm Beach, Isabel, Everett 99 and 100, Snohomish 12, Lynnwood 37) are on it; only precincts the state's map lacks are added
             "extra_shapes": [{"zip": os.path.join(ELECTION_DIR, "Voter_Precinct_Districts_5524806797386004678.zip"), "county": "SN",
                               "county_name": "Snohomish"}]},
    "2022": {"date": "Nov. 8, 2022", "shapes": os.path.join(ELECTION_DIR, "statewide_precincts_2022general.zip"),
             "results": os.path.join(ELECTION_DIR, "20221108_allstateprecincts.csv"),
             "cands": os.path.join(ELECTION_DIR, "22CandidateList.csv"), "kind": "list",
             # King County's own final precinct results (data.kingcounty.gov, "November 2022 General Election Final Precinct Results"): one
             # row per precinct, race and candidate, with the party preference; the state's CSV has only King's county totals
             "king_csv": os.path.join(ELECTION_DIR, "king_2022_final-precinct-results.csv")},
    "2020": {"date": "Nov. 3, 2020", "shapes": os.path.join(ELECTION_DIR, "Statewide_Precincts_2020General.zip"),
             "results": os.path.join(ELECTION_DIR, "20201103_allstateprecincts.csv"),
             "cands": os.path.join(ELECTION_DIR, "20CandidateList.csv"), "kind": "list",
             "king": (os.path.join(ELECTION_DIR, "2020Gen_Precinct_Results_GIS-Ready.zip"), "2020Gen_Precinct_Results_GIS-Ready.xlsx", "FINAL")},
    "2018": {"date": "Nov. 6, 2018", "shapes": os.path.join(ELECTION_DIR, "2018Precincts_VERIFIED.zip"),
             "results": os.path.join(ELECTION_DIR, "20181106_allstateprecincts.csv"),
             "cands": os.path.join(ELECTION_DIR, "Export_11_18_2026_19_33_xls.csv"), "kind": "export",   # filings of 2018
             # King County's own final precinct results ("2018 General Election eCanvass" on data.kingcounty.gov). Its precincts are named
             # like "BOT 01-0252" (the number is the precinct code on the 2018 map) or by a bare name ("ALDERWOOD"), which the map of
             # "king_codes" (2020) names, so those are found by name.
             "king_csv": os.path.join(ELECTION_DIR, "2018_General_Election_eCanvass_20261118.csv"), "king_codes": "2020"},

    "2016": {"date": "Nov. 8, 2016", "shapes": os.path.join(ELECTION_DIR, "Statewide_Prec_2016.zip"),
             "results": os.path.join(ELECTION_DIR, "20161108_allstateprecincts.csv"),
             "cands": os.path.join(ELECTION_DIR, "Export_11_18_2026_19_34_xls.csv"), "kind": "export",   # filings of 2016
             "king": (os.path.join(ELECTION_DIR, "2016-general-data.zip"),
                      "2016-general-data/2016-general-data/2016Gen_Precinct_Results_GIS-Ready.xlsx", "Sheet1")},
}

# The Superintendent of Public Instruction is nonpartisan: the candidate list gives no party, so the two sides are set here.
# (2016: both candidates were Democrats, so that race is shown in the two same-party colors; 2020: Reykdal against Espinoza, a Republican.)
PARTY_OVERRIDES = {("G24SPI", "Chris Reykdal"): "DEM", ("G24SPI", "David Olson"): "REP",
                   ("G20SPI", "Chris Reykdal"): "DEM", ("G20SPI", "Maia Espinoza"): "REP",
                   ("G16SPI", "Chris Reykdal"): "DEM", ("G16SPI", "Erin Jones"): "DEM"}
# Parties of 2022 legislative candidates that 22CandidateList.csv lacks (the state's export is cut off after 120 rows), from the
# Wikipedia pages "2022 Washington State Senate election" and "2022 Washington House of Representatives election" (which cite the
# Secretary of State's results): (race prefix, name as in the results) -> party. The candidate lists win where they have a candidate.
PARTY_SUPPLEMENT = {
    ("G22031", "Marcus Riccelli"): "DEMOCRATIC",
    ("G22031", "Scotty Nicol"): "REPUBLICAN",
    ("G22032", "Natalie Poulson"): "REPUBLICAN",
    ("G22032", "Timm Ormsby"): "DEMOCRATIC",
    ("G22041", "Suzanne Schmidt"): "REPUBLICAN",
    ("G22041", "Ted Cummings"): "DEMOCRATIC",
    ("G22042", "Leonard Christian"): "REPUBLICAN",
    ("G22042", "Rob Chase"): "REPUBLICAN",
    ("G22061", "Mike Volz"): "REPUBLICAN",
    ("G22062", "Jenny Graham"): "REPUBLICAN",
    ("G22062", "Michaela Kelso"): "DEMOCRATIC",
    ("G2206S", "Jeff Holy"): "REPUBLICAN",
    ("G22181", "John Zingale"): "DEMOCRATIC",
    ("G22181", "Stephanie McClintock"): "REPUBLICAN",
    ("G22182", "Duncan Camacho"): "DEMOCRATIC",
    ("G22182", "Greg Cheney"): "REPUBLICAN",
    ("G22211", "Amy Schaper"): "REPUBLICAN",
    ("G22211", "Strom Peterson"): "DEMOCRATIC",
    ("G22212", "Lillian Ortiz-Self"): "DEMOCRATIC",
    ("G22212", "Petra Bigea"): "REPUBLICAN",
    ("G2221S", "Janelle Cass"): "REPUBLICAN",
    ("G2221S", "Marko Liias"): "DEMOCRATIC",
    ("G22221", "Beth Doglio"): "DEMOCRATIC",
    ("G22221", "Loretta Byrnes"): "REPUBLICAN",
    ("G22222", "Jessica Bateman"): "DEMOCRATIC",
    ("G22222", "Kate Plager"): "REPUBLICAN",
    ("G22231", "Janell Hulst"): "REPUBLICAN",
    ("G22231", "Tarra Simmons"): "DEMOCRATIC",
    ("G22232", "Drew Hansen"): "DEMOCRATIC",
    ("G22232", "Paige A Jarquin"): "REPUBLICAN",
    ("G22251", "Jamie Smith"): "DEMOCRATIC",
    ("G22251", "Kelly Chambers"): "REPUBLICAN",
    ("G22252", "Cameron Severns"): "DEMOCRATIC",
    ("G22252", "Cyndy Jacobsen"): "REPUBLICAN",
    ("G22271", "Jalonnie Givens Jackson"): "REPUBLICAN",
    ("G22271", "Laurie Jinkins"): "DEMOCRATIC",
    ("G22272", "Jake Fey"): "DEMOCRATIC",
    ("G22272", "Janet Large"): "REPUBLICAN",
    ("G2227S", "Ashley M. Ray"): "REPUBLICAN",
    ("G2227S", "Yasmin Trudeau"): "DEMOCRATIC",
    ("G22281", "Gabe Sachwitz"): "REPUBLICAN",
    ("G22281", "Mari Leavitt"): "DEMOCRATIC",
    ("G22282", "Dan Bronoske"): "DEMOCRATIC",
    ("G22282", "Susanna Keilman"): "REPUBLICAN",
    ("G22291", "Brett Johnson"): "REPUBLICAN",
    ("G22291", "Melanie Morgan"): "DEMOCRATIC",
    ("G22292", "David H. Figuracion"): "REPUBLICAN",
    ("G22292", "Sharlett Mena"): "DEMOCRATIC",
    ("G2229S", "Steve Conway"): "DEMOCRATIC",
    ("G2229S", "Terry Harder"): "REPUBLICAN",
    ("G2237S", "Rebecca Saldana"): "DEMOCRATIC",
    ("G22381", "Gary Kemp"): "REPUBLICAN",
    ("G22381", "Julio Cortes"): "DEMOCRATIC",
    ("G22382", "Mark James"): "REPUBLICAN",
    ("G22382", "Mary Fosse"): "DEMOCRATIC",
    ("G2238S", "Bernard Moody"): "REPUBLICAN",
    ("G2238S", "June Robinson"): "DEMOCRATIC",
    ("G22421", "Alicia Rule"): "DEMOCRATIC",
    ("G22421", "Tawsha (Dykstra) Thompson"): "REPUBLICAN",
    ("G22422", "Dan Johnson"): "REPUBLICAN",
    ("G22422", "Joe Timmons"): "DEMOCRATIC",
    ("G2242S", "Sharon Shewmake"): "DEMOCRATIC",
    ("G2242S", "Simon Sefzik"): "REPUBLICAN",
    ("G22441", "Brandy Donaghy"): "DEMOCRATIC",
    ("G22441", "Mark Harmsworth"): "REPUBLICAN",
    ("G22442", "April Berg"): "DEMOCRATIC",
    ("G22442", "Ryne Rohla"): "REPUBLICAN",
    ("G2244S", "Jeb Brewer"): "REPUBLICAN",
    ("G2244S", "John Lovick"): "DEMOCRATIC",
    ("G22491", "Park Llafet"): "REPUBLICAN",
    ("G22491", "Sharon Wylie"): "DEMOCRATIC",
    ("G22492", "Jeremy Baker"): "REPUBLICAN",
    ("G22492", "Monica Jurado Stonier"): "DEMOCRATIC",
}
_STATE_OFFICE_CODES = {"president/vice president": "PRS", "u.s. senator": "SEN", "governor": "GOV", "lt. governor": "LTG",
                       "secretary of state": "SOS", "state treasurer": "TRE", "state auditor": "AUD",
                       "attorney general": "ATG", "commissioner of public lands": "CPL",
                       "superintendent of public instruction": "SPI", "insurance commissioner": "INC"}   # race name -> the code in column prefixes (G24GOV)
_NAME_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V", "ESQ", "MD", "PHD"}
_WA = {}


def _party(preference):
    """A party preference as the candidate lists write it ("DEMOCRATIC", "(Prefers GOP Party)", "Independent Dem", "DEMOCRACTIC", "R"...)."""
    p = re.sub(r"\s+", " ", re.sub(r"[()]", " ", preference.strip().upper()))
    if re.search(r"LIBERTARIAN", p):
        return "LBT"
    if re.search(r"CONSERVATIVE", p):
        return "CON"
    if re.search(r"\bDEM", p):   # also "Independent Dem", "Dem/Working Fmly" and the misspelling DEMOCRACTIC
        return "DEM"
    if re.search(r"\bREP|\bGOP|\bG\.O\.P|^R$", p):   # also "GOP/Independent", "Ind. Republican"
        return "REP"
    if re.search(r"NO PARTY|NON.?PARTISAN|^(PREFERS )?INDEPENDENT( PARTY| CANDIDATES)?$", p):
        return "IND"
    return "OTHER"


def _prefix_of(text, yy):
    """The column prefix of a race (G24GOV, G24C03, G2401S, G24011, ...; "G20" and so on for the other years), or None for a race that is
    not one of the statewide, congressional or legislative ones (counties, cities, courts, measures). `text` is the race as a results
    file or a candidate list names it: "STATEWIDE - Governor", "Congressional District 5 - U.S. Representative",
    "Legislative District 9 - State Representative Pos. 2" (a list gives the district and the race apart: join them with " - ")."""
    t = re.sub(r"\s+", " ", text.strip().lower())
    t = re.sub(r"^(statewide|federal|washington state|united states) - ", "", t)
    if t in _STATE_OFFICE_CODES:
        return "G%s%s" % (yy, _STATE_OFFICE_CODES[t])
    m = re.fullmatch(r"congressional district (\d+) - u\.s\. representative", t)
    if m:
        return "G%sC%02d" % (yy, int(m.group(1)))
    m = re.fullmatch(r"legislative district (\d+) - (.+)", t)
    if m:
        if m.group(2) == "state senator":
            return "G%s%02dS" % (yy, int(m.group(1)))
        m2 = re.fullmatch(r"(?:state )?representative,? pos(?:ition|\.)? ?(\d)", m.group(2))
        if m2:
            return "G%s%02d%s" % (yy, int(m.group(1)), m2.group(1))
    return None


def _race_prefix(district, race):
    """The 2024 column prefix of a race on the candidate list (see _prefix_of)."""
    return _prefix_of("%s - %s" % (district.strip(), race.strip()), "24")


def _results():
    """({St_Code: {column: votes}} with only the non-zero votes, [every column], {column: votes in the whole state}), read once from the
    Secretary of State's GIS-Ready CSVs (every file but the turnout one; the measures file calls its key column "Row Labels")."""
    if "results" in _WA:
        return _WA["results"]
    votes, cols, totals = {}, [], {}
    with zipfile.ZipFile(RESULTS_ZIP) as z:
        for member in sorted(z.namelist()):
            if not member.lower().endswith(".csv") or "turnout" in member.lower():
                continue
            with z.open(member) as f:
                rd = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig"))
                head = next(rd)
                cols.extend(c for c in head[1:] if c not in cols)
                for row in rd:
                    if not row or not row[0].strip() or row[0].strip().lower().startswith(("grand", "total")):
                        continue
                    d = votes.setdefault(row[0].strip(), {})
                    for c, v in zip(head[1:], row[1:]):
                        try:
                            x = float(v)
                        except ValueError:
                            continue
                        if x:
                            d[c] = d.get(c, 0.0) + x
                            totals[c] = totals.get(c, 0.0) + x
    _WA["results"] = (votes, cols, totals)
    return _WA["results"]


def _registered():
    """{St_Code: registered voters} from the turnout CSV (precincts missing from it count 0)."""
    if "reg" in _WA:
        return _WA["reg"]
    reg = {}
    with zipfile.ZipFile(RESULTS_ZIP) as z:
        for member in z.namelist():
            if member.lower().endswith(".csv") and "turnout" in member.lower():
                with z.open(member) as f:
                    rd = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))
                    for row in rd:
                        try:
                            reg[row["St_Code"].strip()] = float(row.get("G24TREGVOT") or 0)
                        except ValueError:
                            pass
    _WA["reg"] = reg
    return reg


# ---- The older general elections (2016, 2018, 2020, 2022) -----------------------------------------------------------------------
# Each has its own precinct shapes and an "all state precincts" results CSV with one row per candidate per precinct, so a candidate's
# column is made up here: the race's prefix, "#" and the candidate's name (G20GOV#Jay Inslee); write-ins of a race are one column,
# the prefix + "W-I", like the 2024 files. A precinct is found by its code, the county's letters + the precinct number padded to eight
# digits ("AD00000111"), which is the St_Code of the precinct shapes.
def _norm_name(name):
    """A name as bare letters, accents removed (Saldana for Salda\u00f1a); a character a file lost (U+FFFD, in the 2016 and 2018 lists) becomes ?."""
    name = unicodedata.normalize("NFKD", name.replace("\ufffd", "?"))
    return re.sub(r"[^a-z?]", "", name.lower())


def _safe(text):
    """Text for a console that cannot print every character (a lost accent comes through as U+FFFD)."""
    return str(text).encode("ascii", "replace").decode()


def _norm_precinct(name):
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _clean_name(name):
    name = html.unescape(name)   # some results spell an accented letter as an entity (D&#237;az)
    return re.sub(r"^Dr\.?\s+", "", name.split(" / ")[0].strip())   # the president's running mate and a "Dr" are left out


def _party_lookup(year):
    """{(race prefix, normalized candidate name): the party preference as written} from the year's candidate list. The list is in one of
    two formats (see OLD_ELECTIONS): the CandidateList.csv format of 2020 and 2022, or the Export format of 2016 and 2018."""
    cfg, yy, out = OLD_ELECTIONS[year], year[2:], {}
    with open(cfg["cands"], encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if cfg["kind"] == "list":
                text, name, pref = "%s - %s" % (row["District"], row["Race"]), row["Name"], row["Party Preference"]
            else:
                text, name, pref = "%s - %s" % (row["RaceJurisdictionName"], row["RaceName"]), row["BallotName"], row["PartyName"]
            prefix = _prefix_of(text, yy)
            if prefix and name.strip():
                out[(prefix, _norm_name(_clean_name(name)))] = pref.strip()
    for (prefix, name), pref in PARTY_SUPPLEMENT.items():
        if prefix[1:3] == yy:
            out.setdefault((prefix, _norm_name(name)), pref)
    if cfg.get("xlsx"):   # the results export names each candidate's party too: it fills in what the candidate list lacks
        xd = _xlsx_results(year)
        for prefix, who, party in xd[["prefix", "Candidate", "Party"]].drop_duplicates().itertuples(index=False):
            if party and not re.search(r"write", who, re.I):
                out.setdefault((prefix, _norm_name(_clean_name(who))), party)
    kd = _king_csv(year)   # King County's file names its candidates' parties too (the 2022 list lacks many legislative candidates)
    if kd is not None:
        for prefix, who, party in kd[["prefix", "who", "party"]].drop_duplicates().itertuples(index=False):
            if party and not re.search(r"write", who, re.I):
                out.setdefault((prefix, _norm_name(_clean_name(who))), party)
    return out


def _king_prefix(race, yy):
    """The column prefix of a race named the way King County's results file names it ("Legislative District No. 32 Representative Position
    No. 2", "Congressional District No. 7 United States Representative", "State of Washington Secretary of State", "Federal United States
    Senator"), or None."""
    t = re.sub(r"\s+", " ", race.strip().lower())
    m = re.fullmatch(r"congressional district no\. (\d+) (?:united states|us|u\.s\.) representative", t)
    if m:
        return "G%sC%02d" % (yy, int(m.group(1)))
    m = re.fullmatch(r"legislative district no\. (\d+) (state senator|(?:state )?representative position no\. (\d))", t)   # 2026 says "State Representative"
    if m:
        return "G%s%02dS" % (yy, int(m.group(1))) if m.group(2) == "state senator" else "G%s%02d%s" % (yy, int(m.group(1)), m.group(3))
    m = re.fullmatch(r"(?:state of washington |federal )?(.+)", t)
    if m:
        name = {"united states senator": "u.s. senator", "us senator": "u.s. senator"}.get(m.group(1), m.group(1))
        if name in _STATE_OFFICE_CODES:
            return "G%s%s" % (yy, _STATE_OFFICE_CODES[name])
    return None


def _king_csv(year):
    """King County's own precinct results of a year (OLD_ELECTIONS[year]["king_csv"]) as a DataFrame of (prefix, who, party, key, nn, votes):
    the race's prefix, the candidate (or "Write-in"), the party preference as written, the precinct's code on the map when it is known
    ("king_codes"), the precinct's name (county letters | name, to find the precinct on the map) and the votes. None when the folder has
    no such file."""
    path = OLD_ELECTIONS[year].get("king_csv")
    if not path or not os.path.exists(path):
        return None
    if ("king_csv", year) in _WA:
        return _WA[("king_csv", year)]
    import pandas as pd

    d = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    d.columns = [c.strip("\ufeff").strip() for c in d.columns]
    d["prefix"] = d["Race"].map({r: _king_prefix(r, year[2:]) for r in d["Race"].unique()})
    d = d[d["prefix"].notna() & ~d["CounterType"].isin(["Registered Voters", "Times Counted", "Times Under Voted", "Times Over Voted"])]
    key_of = lambda n: ""
    if OLD_ELECTIONS[year].get("king_dash"):   # the number after the dash is the precinct's code on the map
        key_of = lambda n: ("KI" + re.search(r"-(\d+)$", n).group(1).zfill(8)) if re.search(r"-(\d+)$", n) else ""
    src = OLD_ELECTIONS[year].get("king_codes")
    if src:   # the precinct's code is the number after the dash in its name; a precinct with a bare name is found in another year's map
        import pyogrio
        gdf = pyogrio.read_dataframe("zip://" + OLD_ELECTIONS[src]["shapes"], read_geometry=False)
        cl = {c.lower(): c for c in gdf.columns}
        names = {_norm_precinct(n): str(c).strip().upper() for n, c in zip(gdf[cl["precname"]], gdf[cl["st_code"]])
                 if str(c).strip().upper().startswith("KI")}

        def key_of(n):
            m = re.search(r"-(\d+)$", n)
            return "KI" + m.group(1).zfill(8) if m else names.get(_norm_precinct(n), "")
    out = pd.DataFrame({"prefix": d["prefix"], "who": d["CounterType"].str.strip(), "party": d["Party"].str.strip(),
                        "key": d["Precinct"].map(key_of), "nn": "KI|" + d["Precinct"].map(_norm_precinct),
                        "votes": pd.to_numeric(d["SumOfCount"], errors="coerce").fillna(0.0)})
    _WA[("king_csv", year)] = out
    return out


def _king_rows(year, cands):
    """The King County precincts of a year from its GIS-Ready spreadsheet (OLD_ELECTIONS[year]["king"]) as (key, nn, col, votes) rows in the
    same made-up columns as the results CSV, or None when the folder has no such file. The spreadsheet has one row per precinct and one
    column per candidate named like the 2024 files (G20GOVINSL: race prefix + four letters of the surname; write-ins are W000 or
    similar), so its candidates are matched to the CSV's by _match_columns."""
    kd = _king_csv(year)
    if kd is not None:
        import pandas as pd
        by_col = {(p, _norm_name(c[1])): c[0] for p, lst in cands.items() for c in lst}
        col_of, unmatched = {}, set()
        for prefix, who in kd[["prefix", "who"]].drop_duplicates().itertuples(index=False):
            if prefix not in cands:
                continue
            if re.search(r"write", who, re.I):
                col_of[(prefix, who)] = prefix + "W-I"
                continue
            n = _norm_name(_clean_name(who))
            col = by_col.get((prefix, n))
            if col is None and "?" in n:   # the file lost a letter of the name (Salda?a): ? stands for any one letter
                pat = re.escape(n).replace(r"\?", "[a-z]")
                col = next((c for (p2, k), c in by_col.items() if p2 == prefix and re.fullmatch(pat, k)), None)
            if col is None:
                unmatched.add((prefix, who))
            else:
                col_of[(prefix, who)] = col
        if unmatched:
            print(f"WARNING: {year}: King County: candidates not matched to the results: " + _safe(", ".join("%s %s" % u for u in sorted(unmatched)[:8])))
        kd = kd.assign(col=[col_of.get((p, w)) for p, w in zip(kd["prefix"], kd["who"])])
        kd = kd[kd["col"].notna() & (kd["votes"] > 0)]
        out = kd.groupby(["key", "nn", "col"], as_index=False)["votes"].sum()
        print(f"{year}: King County: {kd['nn'].nunique()} precincts' results added from {os.path.basename(OLD_ELECTIONS[year]['king_csv'])}")
        return out[["key", "nn", "col", "votes"]]
    spec = OLD_ELECTIONS[year].get("king")
    if not spec or not all(os.path.exists(x) for x in spec[:1]):
        return None
    import openpyxl
    import pandas as pd

    zpath, member, sheet = spec
    with zipfile.ZipFile(zpath) as z:
        raw = io.BytesIO(z.read(member))
    wb = openpyxl.load_workbook(raw, read_only=True, data_only=True)
    rows = wb[sheet].iter_rows(values_only=True)
    head = [str(c).strip() if c is not None else "" for c in next(rows)]
    keep = [r for r in rows if r and r[0] and str(r[0]).strip().upper().startswith("KI")]
    wb.close()
    keys = [str(r[0]).strip().upper() for r in keep]
    num = lambda v: float(v) if isinstance(v, (int, float)) else 0.0
    out = {"key": [], "nn": [], "col": [], "votes": []}

    def add(col, i):
        for k, r in zip(keys, keep):
            v = num(r[i]) if i < len(r) else 0.0
            if v:
                out["key"].append(k)
                out["nn"].append("")
                out["col"].append(col)
                out["votes"].append(v)
    for prefix, lst in cands.items():
        idx = {name: i for i, name in enumerate(head)
               if name.startswith(prefix) and len(name) > len(prefix) and not name.endswith("GVOT")}   # GVOT: registered voters, not a candidate
        wi = [n for n in idx if re.fullmatch(r"W(\d{3}|-I|RIT\w*)", n[len(prefix):])]
        paired = _match_columns(prefix, [(c[1], c[2], "") for c in lst], [n for n in idx if n not in wi])
        by_tuple = {(c[1], c[2], ""): c[0] for c in lst}
        for cand, name in paired.items():
            add(by_tuple[cand], idx[name])
        for n in wi:
            add(prefix + "W-I", idx[n])
    n_prec = len(set(keys))
    print(f"{year}: King County: {n_prec} precincts' results added from {os.path.basename(zpath)}")
    return pd.DataFrame(out)


def _xlsx_strings(z):
    """The shared strings of an xlsx (a list; a string made of several runs is joined)."""
    raw = z.read("xl/sharedStrings.xml").decode("utf-8-sig")
    return [html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))) for si in re.findall(r"<si>(.*?)</si>", raw, re.S)]


def _precinct_index(year):
    """{county (upper case, no "County"): {"name": {normalized name: {St_Code}}, "num": {precinct number: {St_Code}}, "part": {normalized part
    name: {St_Code}}, "codes": {St_Code}}} from the year's precinct map and its precinct parts map. A name or number that two precincts of a
    county share maps to both codes, and is then not used (_find_precinct)."""
    if ("pindex", year) in _WA:
        return _WA[("pindex", year)]
    import pyogrio

    cfg, idx = OLD_ELECTIONS[year], {}
    num_key = lambda s: (str(s).strip().split(".")[0].lstrip("0") or "0")
    strip_pct = lambda s: re.sub(r"^(PRECINCT|PCT)\s*", "", str(s).strip().upper())

    def entry(county):
        return idx.setdefault(re.sub(r"\s+COUNTY$", "", str(county).strip().upper()),
                              {"name": {}, "num": {}, "part": {}, "codes": set(), "ld": {}})
    base = pyogrio.read_dataframe("zip://" + cfg["shapes"], read_geometry=False)
    cl = {c.lower(): c for c in base.columns}
    lds = base[cl["ld"]] if "ld" in cl else [""] * len(base)
    for county, num, name, code, ld in zip(base[cl["countyname"]], base[cl["precinctnu"]], base[cl["precinctna"]], base[cl["st_code"]], lds):
        e, code = entry(county), str(code).strip().upper()
        e["codes"].add(code)
        e["ld"][code] = str(ld).strip().lstrip("0")   # the legislative district, to tell apart two precincts with one name (EVERETT 96)
        for k in (_norm_precinct(name), _norm_precinct(strip_pct(name))):
            if k:
                e["name"].setdefault(k, set()).add(code)
        e["num"].setdefault(num_key(num), set()).add(code)
    for ex in cfg.get("extra_shapes", ()):   # the precincts of a county's own map that the main map lacks (see _old_shapes)
        if not os.path.exists(ex["zip"]):
            continue
        eg = pyogrio.read_dataframe("zip://" + ex["zip"], read_geometry=False)
        ec = {c.lower(): c for c in eg.columns}
        e = entry(ex["county_name"])
        for num, name in zip(eg[ec["precinct"]], eg[ec["name"]]):
            code = ex["county"] + str(num).strip().upper().zfill(8)
            if code in e["codes"]:
                continue
            e["codes"].add(code)
            for k in (_norm_precinct(name), _norm_precinct(strip_pct(name))):
                if k:
                    e["name"].setdefault(k, set()).add(code)
            e["num"].setdefault(num_key(num), set()).add(code)
    if cfg.get("splits") and os.path.exists(cfg["splits"]):   # the parts: "484.01" is a piece of precinct 484, and the part's St_Code is its precinct
        sp = pyogrio.read_dataframe("zip://" + cfg["splits"], read_geometry=False)
        cs = {c.lower(): c for c in sp.columns}
        for county, part, code in zip(sp[cs["countyname"]], sp[cs["ppartname"]], sp[cs["st_code"]]):
            e, code = entry(county), str(code).strip().upper()
            k = _part_key(part)
            if k:
                e["part"].setdefault(k, set()).add(code)
    _WA[("pindex", year)] = idx
    return idx


def _part_key(text):
    """A precinct part's name as a key, keeping its dot: "0001.01" -> "1.01", "484.01" -> "484.01", "0150.1" -> "150.1"; "" for a name with
    no dot (a plain precinct number, or a name like "11-A" that is not a split)."""
    m = re.fullmatch(r"\s*0*(\d+)\.(\w+)\s*", str(text))
    return "%s.%s" % (m.group(1), m.group(2).upper()) if m else ""


def _find_precinct(county, name, idx, ld=""):
    """The St_Code of the map precinct a results row's precinct NAME belongs to, or "". The results spell the names differently from the
    map by county ("ALTO" / "Alto", "PRECINCT 101" / "101", "Pct 001", "CLARKSTON #1" / "CLARKSTON - 201", "1001.01 - NORTH OMAK"), so the
    name is tried in turn as: the map's name; a precinct part ("484 - 01" is part 484.01); a number in it (the longest, then the last, as
    "204 Ward 4" is 204) that is a precinct number; and the name without its digits. A match must be one precinct of the county."""
    e = idx.get(re.sub(r"\s+COUNTY$", "", county.strip().upper()))
    if e is None:
        return ""
    def one(s):   # the one precinct; of several, the one in the legislative district the precinct voted in (`ld`)
        if s and len(s) > 1 and ld:
            s = {c for c in s if e["ld"].get(c) == ld}
        return next(iter(s)) if s and len(s) == 1 else ""
    k = _norm_precinct(name)
    code = one(e["name"].get(k)) or one(e["name"].get(re.sub(r"^(precinct|pct)", "", k)))
    if code:
        return code
    # a precinct part is written with its dot ("2002.01 - EAST WINTH", "005.01") or as "484 - 01" (part 484.01); a bare number is a precinct
    parts = re.findall(r"\d+\.\w+", name)
    m = re.fullmatch(r"\s*(\d+)\s+-\s+(\d+)\s*", name)
    if m:
        parts.append(m.group(1) + "." + m.group(2))
    for tok in parts:
        code = one(e["part"].get(_part_key(tok)))
        if code:
            return code
    tokens = re.findall(r"\d+(?:\.\d+)?", name)
    for pos, tok in sorted(enumerate(tokens), key=lambda t: (-len(t[1].split(".")[0].lstrip("0")), -t[0])):
        code = one(e["num"].get(tok.split(".")[0].lstrip("0") or "0"))
        if code:
            return code
    words = re.sub(r"\s*\d+(\.\d+)?\s*$", "", re.sub(r"^\d+(\.\d+)?\s*", "", re.sub(r"^(PRECINCT|PCT)\s*", "", name.strip().upper())))
    wk = _norm_precinct(words)
    if wk:
        hits = {c for nk, cs in e["name"].items() if nk.startswith(wk) for c in cs}
        return one(hits)
    return ""


def _xlsx_results(year):
    """The year's results export (OLD_ELECTIONS[year]["results"], an xlsx) as a DataFrame of the statewide, congressional and legislative
    races only, one row per precinct, race and choice: Race, Candidate, Party (as written), votes, prefix (see _prefix_of), key (the
    St_Code of the map precinct, "" when the precinct is not found) and nn (empty). The export has a "Summary Results" sheet of county
    totals and the precinct sheets ("Precinct Results", "Precinct Results (2)": Precinct, County, Office Name, Contest ID, Ballot Name,
    Choice ID, Party, Total, Votes Allowed). Rows for a precinct's ballots cast and over and under votes are left out. The sheets are
    read as text, because the biggest is hundreds of megabytes of XML; only the rows of the wanted races are parsed."""
    if ("xlsx", year) in _WA:
        return _WA[("xlsx", year)]
    import pandas as pd

    path, yy = OLD_ELECTIONS[year]["results"], year[2:]
    cell_re = re.compile(r'<c r="([A-Z]+)\d+"([^>]*?)(?:/>|>(.*?)</c>)', re.S)
    row_re = re.compile(r"<row .*?</row>", re.S)
    office_re = re.compile(r'<c r="C\d+"[^>]*><v>(\d+)</v>')
    rows = []
    t0 = time.time()
    with zipfile.ZipFile(path) as z:
        strings = _xlsx_strings(z)
        wanted = {i for i, s in enumerate(strings) if _prefix_of(s, yy)}
        sheets = sorted(n for n in z.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        names = re.findall(r'<sheet name="([^"]*)"', z.read("xl/workbook.xml").decode("utf-8-sig"))
        rid = {s: i for i, s in enumerate(sheets)}
        for sheet in sheets:
            if not names[rid[sheet]].lower().startswith("precinct results"):
                continue
            tail = ""
            with z.open(sheet) as f:
                while True:
                    chunk = f.read(16 << 20)
                    if not chunk:
                        break
                    tail += chunk.decode("utf-8", "ignore")
                    cut = tail.rfind("</row>")
                    if cut < 0:
                        continue
                    block, tail = tail[:cut + 6], tail[cut + 6:]
                    for r in row_re.findall(block):
                        m = office_re.search(r)
                        if not m or int(m.group(1)) not in wanted:
                            continue
                        d = {}
                        for c in cell_re.finditer(r):
                            v = re.search(r"<v>(.*?)</v>", c.group(3) or "")
                            if v:
                                d[c.group(1)] = strings[int(v.group(1))] if 't="s"' in c.group(2) else v.group(1)
                        if d.get("E", "") in ("Ballots Cast", "Over Votes", "Under Votes"):
                            continue
                        rows.append((d.get("A", "").strip(), d.get("B", "").strip(), d["C"], d.get("E", "").strip(), d.get("G", "").strip(),
                                     float(d.get("H") or 0)))
    df = pd.DataFrame(rows, columns=["precinct", "county", "Race", "Candidate", "Party", "votes"])
    df["prefix"] = df["Race"].map({r: _prefix_of(r, yy) for r in df["Race"].unique()})
    king_own = bool(OLD_ELECTIONS[year].get("king_csv"))
    if king_own:   # King County's votes come from its own file (_king_rows); its xlsx rows only name the candidates of its races
        df["votes"] = df["votes"].where(df["county"] != "King County", 0.0)
    idx = _precinct_index(year)
    pairs = df[["county", "precinct"]].drop_duplicates()
    in_ld = {}   # the legislative district each precinct voted in, from its legislative races
    for (c, p), race in zip(zip(df["county"], df["precinct"]), df["Race"]):
        m = re.match(r"Legislative District (\d+)", race)
        if m:
            in_ld[(c, p)] = m.group(1).lstrip("0")
    found = {(c, p): _find_precinct(c, p, idx, in_ld.get((c, p), "")) for c, p in pairs.itertuples(index=False)}
    df["key"] = [found[(c, p)] for c, p in zip(df["county"], df["precinct"])]
    df["nn"] = ""
    missing = sorted({(c, p) for (c, p), k in found.items() if not k and not (king_own and c == "King County")})
    shared = {}
    for (c, p), k in found.items():
        if k:
            shared.setdefault(k, []).append(p)
    print(f"{year}: results read from {os.path.basename(path)}: {len(df):,} rows of {df['Race'].nunique()} races in {time.time()-t0:.0f}s; "
          f"{len(found) - len(missing):,} of {len(found):,} precincts found on the map ({sum(len(v) > 1 for v in shared.values())} map precincts "
          f"take the rows of more than one results precinct: their votes are added)")
    if missing:
        pv = df.groupby(["county", "precinct"])["votes"].sum()
        voted = [(c, p) for c, p in missing if pv.get((c, p), 0) > 0]   # the rest have no votes (placeholders such as "Sample")
        print(f"WARNING: {year}: {len(voted)} results precincts with votes are not on the map (new precincts the state's map lacks), so "
              f"{sum(pv[k] for k in voted):,.0f} votes are left out: "
              + _safe(", ".join("%s: %s (%s)" % (c.replace(" County", ""), p, f"{pv[(c, p)]:,.0f}") for c, p in voted[:12])) + (" ..." if len(voted) > 12 else "")
              + f"; {len(missing) - len(voted)} more have no votes")
    df = df[df["prefix"].notna()].reset_index(drop=True)
    empty = sorted(c for c, v in df.groupby("county")["votes"].sum().items() if v <= 0 and not (king_own and c == "King County"))
    if empty:   # a download made before a county posted its precinct results has its precinct rows at 0
        print(f"WARNING: {year}: no precinct votes at all for {', '.join(empty)}: the export's precinct rows are all 0 there, "
              f"so those counties will show no {year} results until a newer export is added")
    _WA[("xlsx", year)] = df
    return df


def _old_year(year):
    """One older election's results: {"table": a DataFrame of (key, col, votes) with the precinct code, the made-up candidate column and the
    votes, "totals": {column: votes in the whole state}, "cands": {race prefix: [(column, name, party)]}, "prefs": {(prefix, name):
    party preference}}. Races other than the statewide, congressional and legislative ones are left out."""
    if year in _WA.setdefault("old", {}):
        return _WA["old"][year]
    import pandas as pd

    cfg, yy = OLD_ELECTIONS[year], year[2:]
    if cfg.get("xlsx"):   # the results export: the precincts are already matched to the map (_xlsx_results)
        full = df = _xlsx_results(year)
    else:
        df = pd.read_csv(cfg["results"], dtype=str, keep_default_na=False, encoding="utf-8-sig")
        prefix_of = {race: _prefix_of(race, yy) for race in df["Race"].unique()}
        full = df.assign(prefix=df["Race"].map(prefix_of))
        full = full[full["prefix"].notna()]   # every row of the races, the county totals too: they name the candidates of King County's races
        df = full[(full["PrecinctCode"] != "-1") & (~full["PrecinctName"].str.strip().str.lower().isin(["total", "countywide"]))].copy()
        df["votes"] = pd.to_numeric(df["Votes"], errors="coerce").fillna(0.0)
        code = df["PrecinctCode"].str.strip()
        if year == "2018":   # Kitsap's results number its precincts 100001, 100002, ... where the map has 1, 2, ...
            code = code.where(~((df["CountyCode"] == "KP") & (code.str.len() == 6) & code.str.startswith("1")), code.str[1:])
        df["key"] = df["CountyCode"].str.strip().str.upper() + code.str.zfill(8)
        df["nn"] = df["CountyCode"].str.strip().str.upper() + "|" + df["PrecinctName"].map(_norm_precinct)   # the name, to find a precinct whose code differs
    lookup = _party_lookup(year)
    by_surname = {}
    for (prefix, norm), pref in lookup.items():
        by_surname.setdefault((prefix, norm[-6:]), set()).add(pref)
    cands, prefs, col_of, unmatched = {}, {}, {}, []
    for prefix, cand in full[["prefix", "Candidate"]].drop_duplicates().itertuples(index=False):   # in the order the file lists them
        if re.search(r"write", cand, re.I):
            col_of[(prefix, cand)] = prefix + "W-I"
            continue
        name = _clean_name(cand)
        pref = lookup.get((prefix, _norm_name(name)))
        if pref is None:   # the list spells the name a little differently: the same last letters, if that is only one candidate of the race
            hits = by_surname.get((prefix, _norm_name(name)[-6:]), set())
            pref = next(iter(hits)) if len(hits) == 1 else None
        if pref is None:   # a list that lost a letter of the name (Salda?a): ? stands for any one letter
            n = _norm_name(name)
            for (p2, k), v in lookup.items():
                if p2 == prefix and "?" in k and re.fullmatch(re.escape(k).replace("\\?", "[a-z]"), n):
                    pref = v
                    break
        if pref is None and (prefix, name) not in PARTY_OVERRIDES:
            unmatched.append((prefix, name))
        pref = pref or ""
        party = PARTY_OVERRIDES.get((prefix, name)) or _party(pref)
        col = "%s#%s" % (prefix, name)
        col_of[(prefix, cand)] = col
        cands.setdefault(prefix, [])
        if all(c[0] != col for c in cands[prefix]):
            cands[prefix].append((col, name, party))
        prefs[(prefix, name)] = pref.title()
    if unmatched:
        # A race with a candidate whose party is unknown would be drawn with the wrong sides, so it is left out until the candidate
        # list has the candidate (the 2022 list in the folder lacks most of that year's legislative candidates).
        skipped = sorted({p for p, _ in unmatched})
        for p in skipped:
            cands.pop(p, None)
        print(f"WARNING: {year}: {len(unmatched)} candidates are not on the candidate list, so {len(skipped)} races are left out "
              f"(add them to {os.path.basename(cfg['cands'])}): " + _safe(", ".join("%s %s" % u for u in unmatched[:8])) + (" ..." if len(unmatched) > 8 else ""))
    df["col"] = [col_of[(p, c)] for p, c in zip(df["prefix"], df["Candidate"])]
    table = df.groupby(["key", "nn", "col"], as_index=False)["votes"].sum()
    extra = _king_rows(year, cands)   # (an xlsx election without a king_csv has King County's precincts in the xlsx)
    if extra is not None:
        table = pd.concat([table, extra], ignore_index=True)
    elif not cfg.get("xlsx"):
        print(f"WARNING: {year}: the results file has no King County precinct rows (only county totals) and the folder has no file with "
              f"them for that year: King County will show no {year} results")
    totals = table.groupby("col")["votes"].sum().to_dict()
    empty = [p for p in cands if not any(totals.get(c[0], 0) > 0 for c in cands[p])]
    for p in empty:   # a race with no precinct results at all (a King County district while King County is missing) cannot be drawn
        cands.pop(p)
    if empty:
        print(f"{year}: {len(empty)} races have no precinct results and are left out: " + ", ".join(sorted(empty)[:10]) + (" ..." if len(empty) > 10 else ""))
    _WA["old"][year] = {"table": table, "totals": totals, "cands": cands, "prefs": prefs}
    return _WA["old"][year]


def _county_codes():
    """{county FIPS (53001): the two letters in precinct codes (AD)}, from the 2024 precinct shapes."""
    if "codes" not in _WA:
        import pyogrio
        df = pyogrio.read_dataframe("zip://%s!%s" % (ZIP_PATH, PRECINCT_SHP), read_geometry=False)
        _WA["codes"] = {str(c).strip(): str(s).strip()[:2] for c, s in zip(df["County"], df["St_Code"])}
    return _WA["codes"]


def _old_shapes(year):
    """(precinct codes, shapes in the equal-area CRS, {county letters|name: precinct code}) of an older election's precinct map; pieces with
    one code are merged. The names (only those that are one precinct of their county) find the precincts whose results carry another code
    (Pierce and Snohomish number their precincts one way in the results and another on the map)."""
    cfg = OLD_ELECTIONS[year]
    gdf = gpd.read_file("zip://" + cfg["shapes"], on_invalid="fix")   # "fix": the 2026 map has a ring that is not closed (it is closed, not dropped)
    cols = {c.lower(): c for c in gdf.columns}
    if "st_code" in cols:
        key = gdf[cols["st_code"]]
    elif "fullprc" in cols:
        key = gdf[cols["fullprc"]]
    elif "county" in cols and "precinct" in cols:   # 2022: the county's FIPS and the precinct number
        codes = _county_codes()
        key = [codes.get(str(c).strip(), "??") + str(p).strip().zfill(8) for c, p in zip(gdf[cols["county"]], gdf[cols["precinct"]])]
    else:
        raise SystemExit(f"{os.path.basename(cfg['shapes'])}: no precinct code column in {list(gdf.columns)}")
    name_col = next((cols[c] for c in ("precname", "precinctname", "precinctna") if c in cols), None)
    names = [str(n) for n in gdf[name_col]] if name_col else [""] * len(gdf)
    gdf = gpd.GeoDataFrame({"key": [str(k).strip().upper() for k in key], "name": names}, geometry=gdf.geometry.values, crs=gdf.crs)
    for ex in cfg.get("extra_shapes", ()):   # a county's own map adds the precincts the main map lacks
        import pandas as pd

        if not os.path.exists(ex["zip"]):
            print(f"WARNING: {year}: {os.path.basename(ex['zip'])} is not in the folder, so the {ex['county_name']} County precincts the state's "
                  f"map lacks are not on the map (their votes are left out)")
            continue

        eg = gpd.read_file("zip://" + ex["zip"], on_invalid="fix")
        ec = {c.lower(): c for c in eg.columns}
        add = gpd.GeoDataFrame({"key": [ex["county"] + str(p).strip().upper().zfill(8) for p in eg[ec["precinct"]]],
                                "name": [str(n) for n in eg[ec["name"]]]}, geometry=eg.geometry.values, crs=eg.crs).to_crs(gdf.crs)
        add = add[~add["key"].isin(set(gdf["key"]))]
        print(f"{year} map: {len(add)} precincts added from {os.path.basename(ex['zip'])}: " + _safe(", ".join(add["name"])))
        gdf = gpd.GeoDataFrame(pd.concat([gdf, add], ignore_index=True), geometry="geometry", crs=gdf.crs)
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].to_crs(EQUAL_AREA_CRS)
    gdf["geometry"] = gdf.geometry.make_valid()
    gdf = gdf.dissolve(by="key", aggfunc="first")
    gdf["geometry"] = gdf.geometry.make_valid()
    nn = [k[:2] + "|" + _norm_precinct(n) for k, n in zip(gdf.index, gdf["name"])] if name_col else []
    seen = {}
    for k, n in zip(gdf.index, nn):
        seen.setdefault(n, []).append(k)
    by_name = {n: ks[0] for n, ks in seen.items() if len(ks) == 1 and n.split("|", 1)[1]}
    return list(gdf.index), list(gdf.geometry.values), by_name, [str(n) for n in gdf["name"]]


def _match_columns(prefix, cands, cols):
    """Pairs each of a race's candidates [(name, party, preference)] with its column {candidate: column}. A column holds the first letters of
    a surname, so a candidate takes the column that starts his or her surname, then one that starts any word of the name; when one candidate
    and one column are left they belong together (nicknames, misspelled columns)."""
    cols = [c for c in cols if c.startswith(prefix) and not c.endswith("W-I") and len(c) > len(prefix)]
    left_c, left_k, out = list(cands), list(cols), {}
    code = lambda k: k[len(prefix):].replace("-", "")
    for stage in (0, 1):
        for cand in list(left_c):
            words = [re.sub("[^A-Z]", "", w.upper()) for w in cand[0].replace("-", " ").split()]
            words = [w for w in words if w and w not in _NAME_SUFFIXES]
            keys = [words[-1]] if stage == 0 else words + ["".join(words[1:])]
            hits = [k for k in left_k if code(k) and any(w.startswith(code(k)) for w in keys)]
            if len(hits) == 1:
                out[cand] = hits[0]
                left_c.remove(cand)
                left_k.remove(hits[0])
    if len(left_c) == 1 and len(left_k) == 1:
        out[left_c[0]] = left_k[0]
        left_c, left_k = [], []
    if left_c or left_k:
        print(f"WARNING: {prefix}: could not pair candidates {[c[0] for c in left_c]} with columns {left_k}")
    return out


# ============================================================================
# Candidates and units
# ============================================================================
def party3(p):
    return p if p in ("DEM", "REP", "CON", "LBT", "IND") else "OTH"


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
            self.rows.append((contest, district, self.ids[key], name, PARTY_FULL[p3], 0))
        return self.ids[key]

    def frame(self):
        return pd.DataFrame(self.rows, columns=["contest", "district", "cid", "candidate", "party", "incumbent"])


def prefix_contest(prefix):
    """(contest, district) of a race prefix: G24GOV -> GOV; G24C03 -> CNG 03; G2401S -> SEN 01; G24011 / G24012 -> HS1 / HS2 01."""
    code = prefix[3:]
    if code in STATEWIDE_CONTEST:
        return STATEWIDE_CONTEST[code], ""
    m = re.fullmatch(r"C(\d\d)", code)
    if m:
        return "CNG", m.group(1)
    m = re.fullmatch(r"(\d\d)S", code)
    if m:
        return "SEN", m.group(1)
    m = re.fullmatch(r"(\d\d)([12])", code)
    if m:
        return "HS" + m.group(2), m.group(1)
    return None, None


def _county_name(raw):
    return re.sub(r"\s+County$", "", str(raw).strip(), flags=re.I).title()


def _fips(raw):
    return "53" + str(raw).strip()[-3:]


def _shapes_frame(ids, names, counties, fips, geoms_ll, totreg=None):
    return gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": counties, "countyfp": fips,
                             "totreg": totreg if totreg is not None else 0.0}, geometry=geoms_ll, crs="EPSG:4326")


def _code_county():
    """{the two letters of a St_Code: (county name, county FIPS)} from the 2024 precinct map."""
    if "code_county" not in _WA:
        import pyogrio
        df = pyogrio.read_dataframe("zip://%s!%s" % (ZIP_PATH, PRECINCT_SHP), read_geometry=False)
        _WA["code_county"] = {str(s).strip()[:2].upper(): (_county_name(n), _fips(c)) for n, c, s in zip(df["CountyName"], df["County"], df["St_Code"])}
    return _WA["code_county"]


def cands_2024(cols):
    """{race prefix: [(column, name, party)]} of the 2024 general election, in ballot order, from 24CandidateList.csv."""
    by = {}
    with open(CANDIDATES_CSV, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            prefix = _race_prefix(row["District"], row["Race"])
            if prefix is None or row.get("Election Status", "In General").strip().lower() not in ("in general", ""):
                continue
            name = re.sub(r"^Dr\.?\s+", "", row["Name"].split(" / ")[0].strip())   # the president's running mate and a "Dr" are left out
            party = PARTY_OVERRIDES.get((prefix, name)) or _party(row["Party Preference"])
            by.setdefault(prefix, []).append((name, party, row["Party Preference"].strip().title()))
    out = {}
    for prefix, cands in by.items():
        paired = _match_columns(prefix, cands, cols)
        out[prefix] = [(paired[c], c[0], c[1]) for c in cands if c in paired]
    return out


def _column_map(reg, cands, totals):
    """{column: (contest, district, candidate id)} for every candidate column of the races, plus each race's write-in column."""
    colmap = {}
    for prefix in sorted(cands):
        contest, district = prefix_contest(prefix)
        if contest is None:
            continue
        for col, name, party in cands[prefix]:
            colmap[col] = (contest, district, reg.cid(contest, district, name, party))
        if totals.get(prefix + "W-I", 0) > 0:
            colmap[prefix + "W-I"] = (contest, district, reg.cid(contest, district, "Write-ins", "OTHER"))
    return colmap


# ============================================================================
# 2024: the Secretary of State's GIS-Ready CSVs on the 2024 map
# ============================================================================
def read_2024():
    t0 = time.time()
    gdf = gpd.read_file("zip://%s!%s" % (ZIP_PATH, PRECINCT_SHP), on_invalid="fix")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["St_Code"] = gdf["St_Code"].astype(str).str.strip()
    gdf["geometry"] = gdf.geometry.make_valid()
    gdf = gdf.dissolve(by="St_Code", aggfunc="first").reset_index()   # a code on several pieces is one precinct
    gdf = gdf.to_crs("EPSG:4326")
    reg_voters = _registered()
    shapes = _shapes_frame(gdf["St_Code"].to_numpy(), gdf["PrecinctNa"].astype(str).to_numpy(), [_county_name(c) for c in gdf["CountyName"]],
                           [_fips(c) for c in gdf["County"]], gdf.geometry.values, [reg_voters.get(c, 0.0) for c in gdf["St_Code"]])
    votes_by_code, cols, totals = _results()
    cands = cands_2024(cols)
    reg = Registry()
    colmap = _column_map(reg, cands, totals)
    on_map = set(shapes["prec_id"])
    rows = [(code, *colmap[c], v) for code, dv in votes_by_code.items() if code in on_map for c, v in dv.items() if c in colmap]
    votes = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
    votes = votes.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    lost = sum(v for code, dv in votes_by_code.items() if code not in on_map for c, v in dv.items() if c in colmap)
    say(f"2024: {len(shapes):,} precincts, {len(reg.rows)} candidates, {votes['votes'].sum():,.0f} votes read in {time.time() - t0:.0f}s"
        + (f"; {lost:,.0f} votes belong to precinct codes with no shape on the map" if lost else ""))
    return [{"name": "", "shapes": shapes, "votes": votes}], reg.frame()


# ============================================================================
# 2016-2022 and 2026: each year's own map and results
# ============================================================================
def read_old(year):
    t0 = time.time()
    old = _old_year(year)
    keys, geoms, by_name, names = _old_shapes(year)
    index = {k: i for i, k in enumerate(keys)}
    reg = Registry()
    colmap = _column_map(reg, old["cands"], old["totals"])
    table = old["table"]
    idx = table["key"].map(index)
    by_code = int(idx.notna().sum())
    idx = idx.fillna(table["nn"].map(by_name).map(index))   # a code the map does not have: the precinct of the same name
    wanted = table["col"].isin(set(colmap)).to_numpy()
    on = idx.notna().to_numpy()
    sub = table[on & wanted]
    unit = np.array(keys, dtype=object)[idx[on & wanted].astype(int).to_numpy()]
    votes = pd.DataFrame({"unit": unit, "col": sub["col"].to_numpy(), "votes": sub["votes"].to_numpy()})
    votes = votes.groupby(["unit", "col"], as_index=False)["votes"].sum()
    votes = votes[votes["votes"] != 0]
    info = votes["col"].map(colmap)
    votes["contest"] = [t[0] for t in info]
    votes["district"] = [t[1] for t in info]
    votes["cid"] = [t[2] for t in info]
    votes = votes[["unit", "contest", "district", "cid", "votes"]]
    lost = table[~on & wanted]
    off = lost.groupby("key")["votes"].sum().sort_values(ascending=False)
    say(f"{year}: {len(keys):,} precincts; {float(table[wanted]['votes'].sum()):,.0f} votes in the races ({len(table) - by_code:,} of "
        f"{len(table):,} result rows found their precinct by name); {float(lost['votes'].sum()):,.0f} votes are in {len(off)} precinct "
        f"codes with no shape on the map" + (" (largest: " + ", ".join("%s %s" % (k, f"{v:,.0f}") for k, v in off.head(4).items()) + ")" if len(off) else "")
        + f"; read in {time.time() - t0:.0f}s")
    cc = _code_county()
    ll = gpd.GeoSeries(geoms, crs=EQUAL_AREA_CRS).to_crs("EPSG:4326")
    shapes = _shapes_frame(np.array(keys, dtype=object), np.array(names, dtype=object), [cc.get(k[:2], ("", ""))[0] for k in keys],
                           [cc.get(k[:2], ("", ""))[1] for k in keys], ll.values)
    return [{"name": "", "shapes": shapes, "votes": votes}], reg.frame()


def read_year(year):
    return read_2024() if year == "2024" else read_old(year)


# ============================================================================
# Checking the totals against the county results files
# ============================================================================
_SOV_STATE = {"president/vice president": "PRS", "u.s. senator": "USS", "governor": "GOV", "lt. governor": "LTG",
              "secretary of state": "SOS", "state treasurer": "TRS", "state auditor": "AUD", "attorney general": "ATG",
              "commissioner of public lands": "CPL", "superintendent of public instruction": "SPI", "insurance commissioner": "INC"}


def _sov_race(race):
    """(contest, district) of a race as the county results files name it ("Washington State Governor", "LEGISLATIVE DISTRICT 15 State
    Representative Pos. 1", "Legislative District 15 Representative, Position 1", "Congressional District 4 U.S. Representative"), or None."""
    t = re.sub(r"\s+", " ", html.unescape(race).strip().lower())
    t = re.sub(r"^(united states|washington state) ", "", t)
    if t in _SOV_STATE:
        return _SOV_STATE[t], ""
    m = re.fullmatch(r"congressional district (\d+)(?: -)? u\.s\. representative", t)
    if m:
        return "CNG", "%02d" % int(m.group(1))
    m = re.fullmatch(r"legislative district (\d+)(?: -)? (state senator|(?:state )?representative,? pos(?:ition|\.)? ?(\d))", t)
    if m:
        return ("SEN", "%02d" % int(m.group(1))) if m.group(2) == "state senator" else ("HS" + m.group(3), "%02d" % int(m.group(1)))
    return None


def _sov_rows(year):
    """[(county, race, candidate, votes)] of the county results file of a year, or None."""
    if year == "2026":
        path = os.path.join(RAW_DIR, SOV_2026)
        if not os.path.exists(path):
            return None
        rows = []
        with zipfile.ZipFile(path) as z:
            strings = _xlsx_strings(z)
            names = re.findall(r'<sheet name="([^"]*)"', z.read("xl/workbook.xml").decode("utf-8-sig"))
            sheet = "xl/worksheets/sheet%d.xml" % (1 + next(i for i, n in enumerate(names) if n.lower().startswith("precinct results")))
            x = z.read(sheet).decode("utf-8", "ignore")
        cell_re = re.compile(r'<c r="([A-Z]+)\d+"([^>]*?)(?:/>|>(.*?)</c>)', re.S)
        for r in re.findall(r"<row .*?</row>", x, re.S)[1:]:
            d = {}
            for c in cell_re.finditer(r):
                v = re.search(r"<v>(.*?)</v>", c.group(3) or "")
                if v:
                    d[c.group(1)] = strings[int(v.group(1))] if 't="s"' in c.group(2) else v.group(1)
            if d.get("D", "") in ("Ballots Cast", "Over Votes", "Under Votes") or "County" not in d.get("A", ""):
                continue
            rows.append((d["A"], d.get("B", ""), d.get("D", ""), float(d.get("G") or 0)))
        return rows
    path = os.path.join(RAW_DIR, SOV_FILES.get(year, ""))
    if not os.path.exists(path):
        return None
    df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig", encoding_errors="replace")
    return list(zip(df["County"], df["Race"], df["Candidate"], pd.to_numeric(df["Votes"], errors="coerce").fillna(0.0)))


def reference_totals(year, cands):
    """Official county totals as a frame of county, contest, cid, votes (the candidates matched to the formatted ones by name), or None."""
    rows = _sov_rows(year)
    if rows is None:
        say(f"  (no county results file for {year}: the layers are compared with the precinct file)")
        return None
    by_race = {}
    for r in cands.itertuples(index=False):
        by_race.setdefault((r.contest, r.district), []).append((r.cid, _norm_name(_clean_name(r.candidate)), r.candidate))
    out, unmatched = {}, {}
    for county, race, who, votes in rows:
        key = _sov_race(race)
        if key is None or key not in by_race:
            continue
        pool = by_race[key]
        n = _norm_name(_clean_name(who))
        if re.search(r"write", who, re.I):
            hit = [c for c in pool if c[2] == "Write-ins"]
        else:
            hit = [c for c in pool if c[1] == n]
            if not hit and n:   # spelled a little differently: the same last letters, if that is only one candidate of the race
                hit = [c for c in pool if c[1][-6:] == n[-6:]]
                if len(hit) != 1:
                    hit = []
            if not hit and "?" in n:
                pat = re.escape(n).replace(r"\?", "[a-z]")
                hit = [c for c in pool if re.fullmatch(pat, c[1])]
        if len(hit) != 1:
            unmatched[(key, who)] = unmatched.get((key, who), 0) + votes
            continue
        k = (_county_name(county), key[0], hit[0][0])
        out[k] = out.get(k, 0.0) + votes
    if unmatched:
        big = sorted(unmatched.items(), key=lambda kv: -kv[1])
        say(f"  WARNING: {year}: {len(unmatched)} candidates of the county results file match no candidate of the formatted data "
            f"({sum(unmatched.values()):,.0f} votes), e.g. " + _safe(", ".join("%s %s (%s)" % (k[0][0] + k[0][1], k[1], f"{v:,.0f}") for k, v in big[:6])))
    return pd.DataFrame([(c, t, i, v) for (c, t, i), v in out.items()], columns=["county", "contest", "cid", "votes"])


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


def write_shapes(shapes_ll, folder):
    shapes_ll = shapes_ll.copy()
    shapes_ll["geometry"] = [_only_polygons(g) for g in shapes_ll.geometry.values]
    path = os.path.join(folder, "precincts.shp")
    shapes_ll[["prec_id", "prec_name", "county", "countyfp", "totreg", "geometry"]].to_file(path, driver="ESRI Shapefile", encoding="utf-8")
    say(f"  wrote {path} ({len(shapes_ll):,} precincts)")


def load_2024_shapes():
    path = os.path.join(OUT_DIR, "2024", "precincts.shp")
    if not os.path.exists(path):
        raise SystemExit("the 2024 precinct map is not there yet: run `python WashingtonData.py 2024` first (older years are allocated onto it)")
    return gpd.read_file(path)


def load_bg_shapes():
    bg = gpd.read_file("zip://" + BG_ZIP_PATH).reset_index(drop=True)
    county = bg["COUNTYFP"].astype(str).str[-3:].map(COUNTIES)
    bg_m = bg.to_crs(EQUAL_AREA_CRS)
    bg_m["geometry"] = bg_m.geometry.make_valid()
    drop = bg["GEOID"].isin(DROP_BGS).to_numpy()
    return bg["GEOID"].astype(str).to_numpy(), county.to_numpy(), list(bg_m.geometry.values), drop


VOTE_COLS = ["unit", "contest", "district", "cid", "votes"]
TOTALS = ("PRS", "USS", "GOV", "CNG")
MAX_SHORTFALL_RATIO = 1.6   # a candidate whose county total is more than this many times the precinct votes is a name mismatch, not missing ballots


def match_to_county_totals(sets, ref):
    """The state's precinct files do not hold every ballot: some counties' precincts add up to 1-8% less than the county's own results
    (Chelan 2016, president: Trump 17,567 in the precincts, 18,114 in the county's results; Walla Walla 2016, Didier 852 and 1,260;
    Douglas 2022, Amenn 408 and 512), the ballots not yet assigned to a precinct. Each candidate's precinct votes of such a county are
    scaled up, every precinct keeping its share, to the county's total (`ref`: county, contest, cid, votes). A candidate the county's
    results have no total for, or whose precinct votes are already as many as the total, is left as it is; so is one with a gap of more
    than MAX_SHORTFALL_RATIO times (a name that was not matched, not missing ballots)."""
    if ref is None or ref.empty:
        return
    county_of = {}
    for s in sets:
        county_of.update(zip(s["shapes"]["prec_id"], s["shapes"]["county"]))
    key = ["county", "contest", "cid"]
    cur = pd.concat([s["votes"].assign(county=s["votes"]["unit"].map(county_of)) for s in sets], ignore_index=True)
    cur = cur.groupby(key)["votes"].sum()
    ratio = (ref.set_index(key)["votes"] / cur).dropna()
    ratio = ratio[(ratio > 1.0) & (ratio <= MAX_SHORTFALL_RATIO) & np.isfinite(ratio)]
    if ratio.empty:
        return
    added = 0.0
    for s in sets:
        v = s["votes"]
        idx = pd.MultiIndex.from_arrays([v["unit"].map(county_of), v["contest"], v["cid"]])
        f = ratio.reindex(idx).to_numpy()
        f = np.where(np.isnan(f), 1.0, f)
        added += float((v["votes"] * (f - 1.0)).sum())
        s["votes"] = v.assign(votes=v["votes"] * f)
    say(f"  precinct votes of {len(ratio):,} county candidates scaled up to the county totals (+{added:,.0f} votes)")


def build_year(year, bg, points, counties=None):
    t0 = time.time()
    say(f"===== {year} =====")
    folder = os.path.join(OUT_DIR, year)
    os.makedirs(folder, exist_ok=True)
    common.fd_clear_old_files(folder, ["precincts", "blockgroups", "precincts_2024map"], counties)
    sets, cands = read_year(year)
    ref = reference_totals(year, cands)
    match_to_county_totals(sets, ref)
    native = pd.concat([s["votes"] for s in sets], ignore_index=True)
    common.fd_contest_totals(native, "reported", TOTALS)
    totals = native.groupby(["contest", "district", "cid"], as_index=False)["votes"].sum()
    cands = cands.merge(totals, on=["contest", "district", "cid"], how="left").fillna({"votes": 0})
    cands["votes"] = cands["votes"].round().astype(int)
    cands = cands.sort_values(["contest", "district", "cid"]).reset_index(drop=True)
    cands.to_csv(os.path.join(folder, "candidates.csv"), index=False,
                 header=["Contest", "District", "Candidate ID", "Candidate", "Party", "Incumbent", "Votes"])

    native_layer = []
    for s in sets:
        write_shapes(s["shapes"].reset_index(drop=True), folder)
        county_of = dict(zip(s["shapes"]["prec_id"], s["shapes"]["county"]))
        native_layer.append(common.fd_write_county_csvs(s["votes"], "Precinct ID", county_of, cands, folder, "precincts", counties))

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
        if year == "2024":
            map24.append(votes)   # the 2024 file is the 2024 map itself
        else:
            ov = common.fd_overlay_transfer(src_geoms, p24_geoms, f"{year} precincts -> 2024 precincts", points)
            alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
            alloc["unit"] = ids24[alloc["target"].to_numpy()]
            map24.append(alloc[VOTE_COLS])
        ov = common.fd_overlay_transfer(src_geoms, b_geoms, f"{year} precincts -> block groups", points)
        keep = ~drop[ov["tid"]]
        ov = {k: v[keep] for k, v in ov.items()}   # offshore/water block groups take no votes (the weights are renormalized)
        alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
        alloc["unit"] = geoids[alloc["target"].to_numpy()]
        bgs.append(alloc[VOTE_COLS])
    layers = {"precincts": pd.concat(native_layer, ignore_index=True)}
    m24 = pd.concat(map24, ignore_index=True)
    common.fd_contest_totals(m24, "on 2024 precincts", TOTALS)
    layers["map2024"] = common.fd_write_county_csvs(m24, "Precinct ID", dict(zip(ids24, p24_ll["county"])), cands, folder, "precincts_2024map", counties)
    b = pd.concat(bgs, ignore_index=True)
    common.fd_contest_totals(b, "on block groups", TOTALS)
    layers["blockgroups"] = common.fd_write_county_csvs(b, "GEOID", dict(zip(geoids, bg_county)), cands, folder, "blockgroups", counties)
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
    for year in ([y for y in years if y == "2024"] + [y for y in years if y != "2024"]):   # 2024 first: the others are placed on its map
        build_year(year, bg, points, counties or None)
    common.fd_write_report(OUT_DIR, YEARS, "Washington")
    common.fd_ensure_demographics("WashingtonMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
