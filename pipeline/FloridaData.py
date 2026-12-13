"""FloridaData: turns Florida's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python FloridaData.py                    every year
    python FloridaData.py 2026 2024          only those years
    python FloridaData.py --county=Leon --county="Palm Beach"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Florida/...   fl_2026_gen_prec.zip (the Redistricting Data Hub's 2026 precinct file: the shapes and the 2026
                                             votes, named by its README), the Division of Elections' county precinct files of 2016-2024
                                             (one zip per year, recount files included), fl_2024_gen_prec.zip and fl_gen_22_prec.zip (RDH's
                                             2024 and 2022 maps), fl.zip, fl_2018.zip and fl_2020.zip (VEST's 2016-2020 maps) and the
                                             statement of votes of each year (<mmddyyyy>Election.txt: county totals, used to check)
Writes  Election Info/Formatted Data/Florida/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (0: the maps have no registration)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2026map.csv           the same votes moved onto the 2026 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, ATG, CFO (chief financial officer), AGR (commissioner of agriculture), CNG (U.S. House), SEN (State Senate), HSE
(State House); district is two digits (statewide: none). Candidate ID = contest + party code + number (GOVREP01); only unique together
with contest and district.

Where the votes come from (the same sources the old florida.py used):
  2026        the RDH 2026 file's vote columns on its own shapes (no allocation). There is no statement of votes for 2026 yet, so the
              check compares the layers with the whole of the 2026 file.
  2016-2024   the official county files matched to that election's own precinct map by county and precinct, then moved onto the 2026
              precincts: a precinct that kept its shape is copied, the rest are allocated in proportion to the voting-age population
              living in each overlap. The check compares the layers with that year's statement of votes (county totals).
Recount files replace an original file's votes only when they cover exactly its precincts."""
import csv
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
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Florida")
ELECTION_DIR = RAW_DIR   # (the pasted-in code below calls it that)
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Florida")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Florida")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_12_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_12_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "fl_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
ZIP_PATH = os.path.join(RAW_DIR, "fl_2026_gen_prec.zip")   # the RDH 2026 precinct shapes, votes and README
common.FD_LAYER_NAMES["map2026"] = "2026 Map"
# Water-only block groups off the coast (no people, tract 99xxxx) that are dropped from the map.
DROP_BGS = ("120879900000",   # Monroe
            "120869900000",   # Miami-Dade
            "120119900000",   # Broward
            "120999900000",   # Palm Beach
            "120859900000",   # Martin
            "121119900000",   # St. Lucie
            "121099902000",   # St. Johns
            "120319900000",   # Duval
            "120219900000",   # Collier
            "120719900000",   # Lee
            "120159900000",   # Charlotte
            "120579900000", "120579802000", "120579901000",   # Hillsborough
            "120819900000",   # Manatee
            "121039901000", "121039900000",   # Pinellas
            "121019900000",   # Pasco
            "120539900000",   # Hernando
            "120179900000",   # Citrus
            "121239900000",   # Taylor
            "120659900000",   # Jefferson
            "121299900000",   # Wakulla
            "120379901000",   # Franklin
            "120059900000",   # Bay
            "121319900000")   # Walton


def say(msg):
    print(msg, flush=True)


# ---- code carried over from the old florida.py: official file readers, 2026 file reader, map matching ----
RESULT_ZIPS = {   # year -> zip in Election Info/Florida holding the official county files
    "2024": "2024-gen-outputofficial1.zip",
    "2022": "2022-gen-outputofficial.zip",
    "2020": "2020-general-election-rev.zip",
    "2018": "precinctlevelelectionresults2018gen.zip",
    "2016": "precinctlevelelectionresults2016gen.zip",
}
BASE_YEAR = "2026"   # the year whose precinct map is the app's map; every older election is carried onto it
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]   # newest first: the order the years are listed in the app
ELECTION_DATES = {"2026": "Nov. 3, 2026", "2024": "Nov. 5, 2024", "2022": "Nov. 8, 2022", "2020": "Nov. 3, 2020",
                  "2018": "Nov. 6, 2018", "2016": "Nov. 8, 2016"}
# Each older election's own precinct map: the RDH files of 2022 and 2024 and the VEST files of 2016-2020. An election's official
# results are matched to its own map by county and precinct (see _load_shape_sources) and carried onto the 2026 map by
# attach_sources_to_precincts: a precinct that is the same shape on both maps is copied, the rest are allocated by overlap.
SHAPE_YEARS = {
    "2024": {"zip": os.path.join(ELECTION_DIR, "fl_2024_gen_prec.zip"), "shp": "fl_2024_gen_all_prec/fl_2024_gen_all_prec.shp",
             "county": "CNTY_CODE", "precinct": "PREC_ID", "name": "POLL_LOC", "set": "fl2024", "dade_by_name": True,
             # Miami-Dade precinct 100 (and its pieces 100.1-100.5, 3,780 presidential votes) is missing from RDH's 2024 map (and the
             # 2026 one); the 2022 map has its shape (PREC_ID 1000), so that shape stands in for it.
             "borrow": [{"county": "DAD", "key": "100", "zip": os.path.join(ELECTION_DIR, "fl_gen_22_prec.zip"),
                         "shp": "fl_gen_22_st_prec/fl_gen_22_st_prec.shp", "where": "CNTY_CODE = 'DAD' AND PREC_ID = '1000'"}]},
    "2022": {"zip": os.path.join(ELECTION_DIR, "fl_gen_22_prec.zip"), "shp": "fl_gen_22_st_prec/fl_gen_22_st_prec.shp",
             "county": "CNTY_CODE", "precinct": "PREC_ID", "name": "POLL_LOC", "set": "fl2022", "dade_by_name": False},
    "2020": {"zip": os.path.join(ELECTION_DIR, "fl_2020.zip"), "shp": "fl_2020.shp",
             "county": "COUNTY", "precinct": "PRECINCT", "name": None, "set": "fl2020", "dade_by_name": True},
    "2018": {"zip": os.path.join(ELECTION_DIR, "fl_2018.zip"), "shp": "fl_2018.shp",
             "county": "COUNTY", "precinct": "PRECINCT", "name": None, "set": "fl2018", "dade_by_name": True, "merge_pieces": True},
    "2016": {"zip": os.path.join(ELECTION_DIR, "fl.zip"), "shp": "fl_2016.shp",
             "county": "COUNTY", "precinct": "PRECINCT", "name": None, "set": "fl2016", "dade_by_name": True, "merge_pieces": True},
}
# VEST renumbered a few counties' precincts 1, 2, 3... in order while the official files keep the original ids (Monroe 2018: 1-5,
# 8-25, 28-32, 35-38, 41; Hardee, Putnam and Washington 2016, Washington 2018 likewise). Matching those counties by rank (the nth
# smallest official id is the nth smallest shape id) puts every precinct on its own shape: checked against the votes in VEST's tables,
# every precinct agrees. A same-numbered precinct would otherwise be matched to the wrong shape. {year: counties}
RANK_COUNTIES = {"2018": ("MON", "WAS"), "2016": ("HAR", "PUT", "WAS")}
# VEST's 2016 and 2018 maps cut some Miami-Dade precincts into pieces (258 and 258.1) that the official files report as one row, and
# some "PCT 106/107" rows cover two precincts: the pieces and the partner shapes that have no row of their own are joined into the
# precinct the row names (see _load_shape_sources), so the row's votes are spread over all of them by the later overlay, not
# put on one piece.
# Walton County's official 2016 file reports a few precincts in two rows (430 and 431); VEST has one shape (430) with both rows' votes.
# Miami-Dade's 2022 ids end in the piece number (1002 is piece 2 of precinct 100, whose shape is 1000): a piece with no shape joins it.
MERGE_LAST_DIGIT = {"2016": ("WAL",), "2022": ("DAD",)}
ALL_FOLDER = "fl_2026_gen_all_prec"   # the 2026 shapes (and votes) inside the RDH zip
EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2026 precinct by at least this share of their union is the same precinct
# Spellings that differ between counties (Seminole's 2016 file names the presidential candidates, the others name the tickets):
# the votes of both are added up under the second name. Names are as _candidate makes them (the ticket's first name for the president
# and governor).
NAME_FIXES = {"2016": {("PRE", "Donald J. Trump"): "Trump", ("PRE", "Hillary R. Clinton"): "Clinton", ("PRE", "Gary Johnson"): "Johnson",
                       ("PRE", "Jill Stein"): "Stein", ("PRE", "Darrell L. Castle"): "Castle",
                       ("PRE", "Roque De La Fuente"): "De La Fuente"}}
# Party corrections {year: {(office, district, name): party}} for lines whose party is wrong in the files (none are known: State House
# District 56 in 2018 really was Republican Melony Bell against Republican Jeff Mann, which is drawn as two candidates of one party).
PARTY_FIXES = {}
_PARTY_CODES = {"REP": "REP", "DEM": "DEM", "LPF": "LBT", "GRE": "GRN", "CPF": "CON", "REF": "REF", "PSL": "PSL", "ASP": "ASP",
                "NPA": "NPA", "IND": "IND"}
_PARTY_NAMES = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "CON": "Constitution", "REF": "Reform",
                "PSL": "Party for Socialism and Liberation", "ASP": "American Solidarity", "NPA": "No Party Affiliation",
                "IND": "Independent Party", "FFP": "Florida Forward", "MGT": "MGTOW", "OTHER": "other"}
_PARTY_LETTERS = {"DEM": "D", "REP": "R", "LBT": "L", "GRN": "G", "CON": "C", "REF": "Ref", "PSL": "PSL", "ASP": "ASP", "NPA": "NPA",
                  "IND": "IPF", "FFP": "FF", "MGT": "MGTOW", "OTHER": "O"}
_YEAR_DATA = {}
_RECOUNTS = {}   # (year, office, district) -> ("used" | "skipped", county code): the recount files found for the races shown


def _clean(s):
    return " ".join(str(s).split())


def _norm_id(text):
    """A precinct id with its spaces and leading zeros removed, so "0012", " 12" and "12" are one precinct."""
    return re.sub(r"^0+(?=.)", "", _clean(text).upper())


_STATEWIDE_CODES = {"100000": "PRE", "120000": "USS", "160000": "GOV", "160200": "ATG", "160500": "CFO", "160800": "AGR"}
_DISTRICT_CODES = {"14": "CON", "24": "SEN", "26": "HSE"}


def _contest(code):
    """(office code, district) of a contest code, or None for a contest this app does not show (judges, county and local races)."""
    if code in _STATEWIDE_CODES:
        return _STATEWIDE_CODES[code], ""
    m = re.fullmatch(r"(14|24|26)(\d{3})0", code)
    if m:
        return _DISTRICT_CODES[m.group(1)], str(int(m.group(2)))
    return None


def _candidate(year, office, district, name, party):
    """(name, party) of a candidate line, or None for over- and undervote lines. The president and governor are listed as tickets
    ("Trump / Vance"); they are shown by the first name. Write-in lines are the candidate "Write-ins" of party OTHER."""
    n = _clean(name).strip('"')   # a name some counties put in quotation marks
    if re.fullmatch(r"(?i)(over|under)\s*votes?|times (blank|over) voted", n):
        return None
    if re.search(r"(?i)write[\s-]*in", n):
        return "Write-ins", "OTHER"
    if office in ("PRE", "GOV") and " / " in n:
        n = n.split(" / ")[0].strip()
    n = NAME_FIXES.get(year, {}).get((office, n), n)
    p = _PARTY_CODES.get(_clean(party), "OTHER")
    return n, PARTY_FIXES.get(year, {}).get((office, district, n), p)


def _read_lines(zf, members):
    """(columns, (office, district)) of every line of the given files that belongs to a contest this app shows."""
    for member in members:
        for line in zf.read(member).decode("utf-8", "replace").splitlines():
            f = line.lstrip("﻿").split("\t")
            if len(f) < 19 or not f[18].strip().isdigit():
                continue
            contest = _contest(f[13].strip())
            if contest is not None:
                yield f, contest


def _without_repeated_precincts(lines):
    """The lines with a repeated precinct left out once. Palm Beach's 2016 file lists some precincts twice under the same id, once as
    the group they were counted with ("1170, 1172, 1173") and once alone ("1173"), with the same votes in every contest, so the
    precinct counted double (about 30,000 votes more than the state's results). Of the precinct names sharing one id in a county, a
    name whose votes are exactly those of an earlier name's is the repeat. Lines without an id are never dropped."""
    lines = list(lines)
    groups = {}
    for n, (f, contest) in enumerate(lines):
        id_ = _clean(f[5])
        if id_:
            groups.setdefault((f[0].strip(), id_), {}).setdefault(_clean(f[6]), []).append(n)
    drop = set()
    for (county, id_), by_name in groups.items():
        if len(by_name) < 2:
            continue
        seen = []
        for name, rows in by_name.items():
            sig = sorted((lines[n][0][13].strip(), _clean(lines[n][0][14]), lines[n][0][18].strip()) for n in rows)
            if sig in seen:
                drop.update(rows)
            else:
                seen.append(sig)
    if drop:
        print(f"  {len(drop):,} result lines repeat another line of the same precinct id (same votes under another name): left out once")
    return [x for n, x in enumerate(lines) if n not in drop]


def _read_official(year):
    """({(county code, precinct id, precinct name): {field: votes}}, {(office, district): [(field, name, party)]}) of one election's
    official county files. A field is `office|district|name`. A recount file replaces its contest's votes in the county, but only if it
    covers exactly the precincts of the original results with that contest's candidates; one that does not is reported and ignored
    (Miami-Dade's recount files of 2020 and 2022 hold the presidential and Senate results under the recounted contest's name)."""
    zf = zipfile.ZipFile(os.path.join(ELECTION_DIR, RESULT_ZIPS[year]))
    names = [i.filename for i in zf.infolist() if i.filename.lower().endswith(".txt")]
    recount_files = [n for n in names if "recount" in n.lower()]
    precincts, cands, in_contest = {}, {}, {}
    for f, (office, district) in _without_repeated_precincts(_read_lines(zf, [n for n in names if n not in recount_files])):
        cand = _candidate(year, office, district, f[14], f[15])
        if cand is None:
            continue
        key = (f[0].strip(), _clean(f[5]), _clean(f[6]))
        fld = "%s|%s|%s" % (office, district, cand[0])
        votes = precincts.setdefault(key, {})
        votes[fld] = votes.get(fld, 0.0) + int(f[18])
        lst = cands.setdefault((office, district), [])
        if fld not in [c[0] for c in lst]:
            lst.append((fld, cand[0], cand[1]))
        in_contest.setdefault((f[0].strip(), f[13].strip()), set()).add(key)
    recounts = {}
    for f, (office, district) in _read_lines(zf, recount_files):
        cand = _candidate(year, office, district, f[14], f[15])
        if cand is None:
            continue
        key = (f[0].strip(), _clean(f[5]), _clean(f[6]))
        fld = "%s|%s|%s" % (office, district, cand[0])
        votes = recounts.setdefault((f[0].strip(), f[13].strip()), {}).setdefault(key, {})
        votes[fld] = votes.get(fld, 0.0) + int(f[18])
    for (county, code), by_precinct in sorted(recounts.items()):
        office, district = _contest(code)
        original = in_contest.get((county, code))
        if not original:
            continue
        ids = {k[1] for k in by_precinct}
        wanted = {c[0] for c in cands.get((office, district), [])}
        got = {fld for votes in by_precinct.values() for fld in votes}
        if ids != {k[1] for k in original} or not got <= wanted:
            _RECOUNTS[(year, office, district)] = ("skipped", county)
            print(f"{year}: the {county} recount file for {office} {district or ''} covers {len(ids):,} precincts and the original results "
                  f"{len({k[1] for k in original}):,} (or its candidates differ), so it is not used")
            continue
        by_id = {k[1]: votes for k, votes in by_precinct.items()}
        for key in original:
            votes = precincts[key]
            for fld in got:   # the recount's candidates; a candidate it leaves out (write-ins) keeps the original votes
                votes.pop(fld, None)
            votes.update(by_id[key[1]])
        _RECOUNTS[(year, office, district)] = ("used", county)
        print(f"{year}: {county} recount used for {office} {district or ''}")
    _writeins_to_official(year, precincts)
    return precincts, cands


def _writeins_to_official(year, precincts):
    """The counties' precinct files report a race's "WriteinVotes": every write-in oval marked, whether or not it names a qualified
    write-in candidate (Leon 2020, U.S. House district 2: 10,490, where the state counted 3,369 for the one qualified candidate; a race
    with no qualified write-in candidate counts none). The state's statement of votes holds the votes that count, so each county's
    write-ins of a race are scaled down (or up) to its total, whole votes by largest remainder, keeping each precinct's share. A race
    the statement has no lines for in that county is left as the county reported it."""
    name = SOV_FILES.get(year)
    path = os.path.join(RAW_DIR, name) if name else None
    if not path or not os.path.exists(path):
        return
    office_of = {c: o for o, c in OFFICE_CONTEST.items()}
    seen, official = set(), {}
    with open(path, encoding="latin-1", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        next(reader, None)
        for r in reader:
            if len(r) < 15:
                continue
            contest = SOV_RACES.get(r[3].strip())
            votes = r[14].strip().replace(",", "")
            if contest is None or contest not in office_of or not votes.isdigit():
                continue
            district = str(int(r[7])) if contest in ("CNG", "SEN", "HSE") and r[7].strip().isdigit() else ""
            key = (r[5].strip(), office_of[contest], district)
            seen.add(key)
            if r[1].strip() == "WRI":
                official[key] = official.get(key, 0) + int(votes)
    groups = {}
    for pkey, votes in precincts.items():
        for fld in votes:
            office, district, who = fld.split("|", 2)
            if who == "Write-ins":
                groups.setdefault((pkey[0], office, district), []).append(pkey)
    changed = removed = 0
    for key, pkeys in groups.items():
        if key not in seen:
            continue
        fld = "%s|%s|Write-ins" % (key[1], key[2])
        cur = [precincts[p].get(fld, 0.0) for p in pkeys]
        total, target = sum(cur), official.get(key, 0)
        if total <= 0 or total == target:
            continue
        exact = [c * target / total for c in cur]
        whole = [int(x) for x in exact]
        order = sorted(range(len(exact)), key=lambda i: exact[i] - whole[i], reverse=True)
        for i in order[:target - sum(whole)]:
            whole[i] += 1
        for p, v in zip(pkeys, whole):
            precincts[p][fld] = float(v)
        changed += 1
        removed += total - target
    if changed:
        print(f"  {year}: write-in votes of {changed:,} county races set to the state's counts ({removed:+,.0f} votes)")


# ---- The 2026 file ---------------------------------------------------------------------------------------------------------------
_OFFICES_2026 = {"Governor": "GOV", "U.S. Senator": "USS", "Attorney General": "ATG", "Chief Financial Officer": "CFO",
                 "Commissioner of Agriculture": "AGR", "U.S. Representative": "CON", "Florida State Senator": "SEN",
                 "Florida State Representative": "HSE"}
_PARTIES_2026 = {"Democratic": "DEM", "Republican": "REP", "Libertarian": "LBT", "No Party Affiliation": "NPA", "Florida Forward Party": "FFP",
                 "American Solidarity Party": "ASP", "Constitution Party": "CON", "Independent Party of Florida": "IND", "MGTOW Party": "MGT"}


def _shp_uri(folder):
    return "zip://%s!%s/%s.shp" % (ZIP_PATH, folder, folder)


def _readme_fields():
    """{vote column: (office code, district, candidate name, party)} of the RDH 2026 file, from the field list in its README
    ("G26GOVDJOL  Governor-:-David Jolly-:-NO DISTRICT-:-Democratic"). Amendments and the court retention are left out."""
    text = zipfile.ZipFile(ZIP_PATH).read("README.txt").decode("utf-8", "replace")
    out = {}
    for line in text.splitlines():
        m = re.match(r"^(G\w+?)\s+(\S.*-:-.*)$", line.strip())
        if not m:
            continue
        parts = [_clean(p) for p in m.group(2).split("-:-")]
        if len(parts) != 4 or parts[0] not in _OFFICES_2026:
            continue
        office = _OFFICES_2026[parts[0]]
        district = "" if parts[2].upper().startswith("NO DISTRICT") else str(int(parts[2]))
        name, party = ("Write-ins", "OTHER") if re.search(r"(?i)write[\s-]*in", parts[1]) else (
            parts[1], _PARTIES_2026.get(parts[3], "OTHER"))
        out[m.group(1)] = (office, district, name, party)
    return out


def _read_base():
    """({(county code, precinct id): {field: votes}}, {(office, district): [(field, name, party)]}) of the 2026 file: the votes are
    columns of the RDH shapefile's table (read without its shapes)."""
    import pyogrio

    df = pyogrio.read_dataframe(_shp_uri(ALL_FOLDER), read_geometry=False)
    fields = _readme_fields()
    cols = [c for c in df.columns if c in fields]
    cands = {}
    for c in cols:
        office, district, name, party = fields[c]
        cands.setdefault((office, district), []).append(("%s|%s|%s" % (office, district, name), name, party))
    for lst in cands.values():
        lst.sort(key=lambda c: c[1] == "Write-ins")   # the write-in line last, like the official files
    arrays = {c: np.nan_to_num(df[c].to_numpy(dtype=float)) for c in cols}
    precincts = {}
    for i, (county, precinct) in enumerate(zip(df["CountyCode"], df["PREC_CODE"])):
        votes = precincts.setdefault((_clean(county), _norm_id(precinct)), {})
        for c in cols:
            office, district, name, _ = fields[c]
            fld = "%s|%s|%s" % (office, district, name)
            votes[fld] = votes.get(fld, 0.0) + float(arrays[c][i])
    return precincts, cands


def _year_data(year):
    """({precinct: {field: votes}}, {(office, district): [(field, name, party)]}, {field: votes in the whole state}) of one election,
    read once. The precincts of 2026 are keyed (county code, precinct id); the others (county code, id, name) as the official files
    list them."""
    if year in _YEAR_DATA:
        return _YEAR_DATA[year]
    precincts, cands = _read_base() if year == BASE_YEAR else _read_official(year)
    totals = {}
    for votes in precincts.values():
        for fld, v in votes.items():
            totals[fld] = totals.get(fld, 0.0) + v
    _YEAR_DATA[year] = (precincts, cands, totals)
    return _YEAR_DATA[year]


def _dade_key(precinct_id, precinct_name):
    """The shape a Miami-Dade row is for on a map that numbers its precincts 1, 100.2, ...: read from the name ("PRECINCT 100.2"), else the id."""
    m = re.search(r"(\d+)\.(\d+)", precinct_name)
    if m:
        return ("DAD", _norm_id(m.group(1)) + ("" if int(m.group(2)) == 0 else "." + m.group(2)))
    return ("DAD", _norm_id(precinct_id))


def _candidate_keys(county, precinct_id, precinct_name, dade_by_name=True, year=""):
    """The (county code, precinct) keys an official results line may have on an election's map, best first. Most counties number the
    precincts the same on both. Miami-Dade's ids carry an extra digit (0010 is precinct 1, 1002 is 100.2): most maps number its precincts
    1, 100.2, ... so the precinct is read from the name, but the 2022 map keeps the official ids (dade_by_name False). A line for two
    precincts ("1A & 1B", "201/201C") is looked for as the pair and then as each one."""
    keys = [(county, _norm_id(precinct_id) + "|" + _norm_id(precinct_name))]   # an id several precincts share, with the name that tells them apart
    if county == "DAD" and dade_by_name and re.search(r"(\d+)\.(\d+)", precinct_name):
        key = _dade_key(precinct_id, precinct_name)
        return [key] + ([(county, key[1].split(".")[0])] if "." in key[1] else [])   # a piece with no shape of its own joins its precinct
    keys += [(county, _norm_id(precinct_id)), (county, _norm_id(precinct_id.replace("&", "/").replace(" ", "")))]
    keys += [(county, _norm_id(part)) for part in re.split(r"[/,&]", precinct_id) if part.strip()]
    keys.append((county, _norm_id(precinct_name)))
    if county in MERGE_LAST_DIGIT.get(year, ()) and re.fullmatch(r"\d+[1-9]", precinct_id.strip()):
        keys.append((county, _norm_id(precinct_id.strip()[:-1] + "0")))   # 431 is a second row of precinct 430
    return keys



def _load_older(year):
    """One older election as a set of precinct shapes (equal-area CRS), every race of that year's official votes matched to them by
    county and precinct. Shapes of one precinct (a precinct drawn in several pieces) are joined into one. Returns
    {"geoms": [...], "races": {race_key: {"dem"/"rep"/"other"/"third": array}}}."""
    t0 = time.time()
    cfg = SHAPE_YEARS[year]
    precincts = precincts_all = _year_data(year)[0]
    gdf = gpd.read_file("zip://%s!%s" % (cfg["zip"], cfg["shp"]))
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf = gdf.to_crs(EQUAL_AREA_CRS)
    gdf["geometry"] = gdf.geometry.make_valid()
    shapes = list(gdf.geometry.values)
    groups = {}
    names = {}
    for i, (county, precinct) in enumerate(zip(gdf[cfg["county"]], gdf[cfg["precinct"]])):
        key = (str(county).strip().upper(), _norm_id(precinct))
        if key[1]:
            groups.setdefault(key, []).append(i)
    if cfg["name"]:
        poll = list(gdf[cfg["name"]])
        for k in [k for k, idx in groups.items() if len(idx) > 1]:   # several precincts sharing one id (Washington 2022's "1"): told apart by name
            parts = {}
            for i in groups[k]:
                parts.setdefault(_norm_id(poll[i]), []).append(i)
            if len(parts) > 1 and all(parts):
                del groups[k]
                for nm, idx in parts.items():
                    groups[(k[0], k[1] + "|" + nm)] = idx
        for county, precinct, name in zip(gdf[cfg["county"]], gdf[cfg["precinct"]], gdf[cfg["name"]]):
            names.setdefault((str(county).strip().upper(), _norm_id(name)), set()).add((str(county).strip().upper(), _norm_id(precinct)))
    name_index = {k: next(iter(v)) for k, v in names.items() if len(v) == 1 and k[1]}
    for b in cfg.get("borrow", ()):   # a precinct this map lacks, taken from another election's map
        key = (b["county"], _norm_id(b["key"]))
        if key not in groups:
            lent = gpd.read_file("zip://%s!%s" % (b["zip"], b["shp"]), where=b["where"]).to_crs(EQUAL_AREA_CRS)
            lent = [g for g in lent.geometry.make_valid().values if g is not None and not g.is_empty]
            if lent:
                shapes.append(shapely.union_all(lent) if len(lent) > 1 else lent[0])
                groups[key] = [len(shapes) - 1]
            else:
                print(f"{year}: no shape found to stand in for {key}")
    if cfg.get("merge_pieces"):
        rows_dade = [(pid, name) for c, pid, name in precincts_all if c == "DAD"]
        own = {_dade_key(pid, name) for pid, name in rows_dade}   # the shape each official row is for
        for k in [k for k in groups if k[0] == "DAD"]:   # a piece (258.1) of a precinct whose row is 258 and has no row of its own
            m = re.fullmatch(r"(\d+)\.\d+", k[1])
            if m and k not in own and ("DAD", m.group(1)) in groups:
                groups[("DAD", m.group(1))].extend(groups.pop(k))
        for pid, name in rows_dade:   # "PCT 106/107": the partner precinct, if it has no row of its own, joins this row's shape
            m = re.search(r"PCT\s+([\d/]+)", name)
            first = _dade_key(pid, name)
            if m and "/" in m.group(1) and first in groups:
                for part in m.group(1).split("/"):
                    partner = ("DAD", _norm_id(part))
                    if partner != first and partner in groups and partner not in own:
                        groups[first].extend(groups.pop(partner))
    keys = list(groups)
    geoms = [shapes[groups[k][0]] if len(groups[k]) == 1 else shapely.make_valid(shapely.union_all([shapes[i] for i in groups[k]]))
             for k in keys]
    n = len(keys)
    index = {k: i for i, k in enumerate(keys)}
    ranked = {}   # (county code, official id) -> shape key, for the counties in RANK_COUNTIES
    for county in RANK_COUNTIES.get(year, ()):
        order = lambda x: (0, int(x)) if x.isdigit() else (1, x)
        official = sorted({_norm_id(pid) for c, pid, _ in precincts if c == county}, key=order)
        shape_ids = sorted((k[1] for k in keys if k[0] == county), key=order)
        if len(official) == len(shape_ids):
            ranked.update({(county, o): (county, sh) for o, sh in zip(official, shape_ids)})
        else:
            print(f"{year}: {county} has {len(official)} official precincts and {len(shape_ids)} shapes, so it is matched by id")
    vals, lost, lost_by_county = {}, 0.0, {}
    for (county, precinct_id, precinct_name), votes in precincts.items():
        i = None
        if (county, _norm_id(precinct_id)) in ranked:
            candidates = [ranked[(county, _norm_id(precinct_id))]]
        else:
            candidates = _candidate_keys(county, precinct_id, precinct_name, cfg["dade_by_name"], year)
        for k in candidates:
            i = index.get(k)
            if i is None and k in name_index:
                i = index.get(name_index[k])
            if i is not None:
                break
        if i is None:
            total = sum(votes.values())
            lost += total
            lost_by_county[county] = lost_by_county.get(county, 0.0) + total
            continue
        for field, v in votes.items():
            if field not in vals:
                vals[field] = np.zeros(n)
            vals[field][i] += v
    placed = sum(float(a.sum()) for a in vals.values())
    worst = ", ".join("%s %s" % (c, f"{v:,.0f}") for c, v in sorted(lost_by_county.items(), key=lambda x: -x[1])[:6])
    print(f"{year}: {len(precincts)} results precincts matched to {n} shapes; {placed:,.0f} votes placed, {lost:,.0f} (all races) "
          f"with no matching shape" + (f" (most in {worst})" if worst else ""))
    return keys, geoms, vals


# ============================================================================
# Standard-format layer
# ============================================================================
CHECK_CONTESTS = ("PRS", "USS", "GOV", "ATG", "CFO", "AGR", "CNG", "SEN", "HSE")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "ATG": "ATG", "CFO": "CFO", "AGR": "AGR", "CON": "CNG", "SEN": "SEN", "HSE": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "CON": "Constitution", "REF": "Reform",
              "PSL": "Party for Socialism and Liberation", "ASP": "American Solidarity", "NPA": "No Party Affiliation",
              "IND": "Independent Party", "FFP": "Florida Forward", "MGT": "MGTOW", "OTH": "Other"}
# county code -> (name, FIPS without the state)
COUNTIES = {"ALA": ("Alachua", "001"), "BAK": ("Baker", "003"), "BAY": ("Bay", "005"), "BRA": ("Bradford", "007"), "BRE": ("Brevard", "009"),
            "BRO": ("Broward", "011"), "CAL": ("Calhoun", "013"), "CHA": ("Charlotte", "015"), "CIT": ("Citrus", "017"), "CLA": ("Clay", "019"),
            "CLL": ("Collier", "021"), "CLM": ("Columbia", "023"), "DES": ("Desoto", "027"), "DIX": ("Dixie", "029"), "DUV": ("Duval", "031"),
            "ESC": ("Escambia", "033"), "FLA": ("Flagler", "035"), "FRA": ("Franklin", "037"), "GAD": ("Gadsden", "039"),
            "GIL": ("Gilchrist", "041"), "GLA": ("Glades", "043"), "GUL": ("Gulf", "045"), "HAM": ("Hamilton", "047"), "HAR": ("Hardee", "049"),
            "HEN": ("Hendry", "051"), "HER": ("Hernando", "053"), "HIG": ("Highlands", "055"), "HIL": ("Hillsborough", "057"),
            "HOL": ("Holmes", "059"), "IND": ("Indian River", "061"), "JAC": ("Jackson", "063"), "JEF": ("Jefferson", "065"),
            "LAF": ("Lafayette", "067"), "LAK": ("Lake", "069"), "LEE": ("Lee", "071"), "LEO": ("Leon", "073"), "LEV": ("Levy", "075"),
            "LIB": ("Liberty", "077"), "MAD": ("Madison", "079"), "MAN": ("Manatee", "081"), "MRN": ("Marion", "083"), "MRT": ("Martin", "085"),
            "DAD": ("Miami-Dade", "086"), "MON": ("Monroe", "087"), "NAS": ("Nassau", "089"), "OKA": ("Okaloosa", "091"),
            "OKE": ("Okeechobee", "093"), "ORA": ("Orange", "095"), "OSC": ("Osceola", "097"), "PAL": ("Palm Beach", "099"),
            "PAS": ("Pasco", "101"), "PIN": ("Pinellas", "103"), "POL": ("Polk", "105"), "PUT": ("Putnam", "107"), "STJ": ("St. Johns", "109"),
            "STL": ("St. Lucie", "111"), "SAN": ("Santa Rosa", "113"), "SAR": ("Sarasota", "115"), "SEM": ("Seminole", "117"),
            "SUM": ("Sumter", "119"), "SUW": ("Suwannee", "121"), "TAY": ("Taylor", "123"), "UNI": ("Union", "125"), "VOL": ("Volusia", "127"),
            "WAK": ("Wakulla", "129"), "WAL": ("Walton", "131"), "WAS": ("Washington", "133")}
COUNTY_BY_FIPS = {v[1]: v[0] for v in COUNTIES.values()}
_COUNTY_BY_LOWER = {v[0].lower(): v[0] for v in COUNTIES.values()}
SOV_FILES = {"2024": "11052024Election.txt", "2022": "11082022Election.txt", "2020": "11032020Election.txt", "2018": "11062018Election.txt",
             "2016": "11082016Election.txt"}   # the statement of votes of each year (county totals)
SOV_RACES = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "ATG": "ATG", "CFO": "CFO", "AGR": "AGR", "USR": "CNG", "STS": "SEN", "STR": "HSE"}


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


def _shapes_frame(ids, names, codes, geoms):
    names_of = [COUNTIES[c][0] if c in COUNTIES else c for c in codes]
    return gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": names_of,
                             "countyfp": ["12" + COUNTIES[c][1] if c in COUNTIES else "" for c in codes], "totreg": 0.0},
                            geometry=list(geoms), crs="EPSG:4326")


def shapes_base():
    """The RDH 2026 precinct map (the app's precinct layer): (frame lon/lat, {(county code, precinct id): row}). A key on several shapes
    gets its votes on the first one."""
    gdf = gpd.read_file(_shp_uri(ALL_FOLDER)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    codes = [_clean(c) for c in gdf["CountyCode"]]
    names = [_clean(p) for p in gdf["PREC_CODE"]]
    index = {}
    for i, k in enumerate(zip(codes, [_norm_id(p) for p in names])):
        index.setdefault(k, i)
    return _shapes_frame(_unique([str(u) for u in gdf["UNIQUE_ID"]]), names, codes, gdf.geometry.values), index


def _older_frame(year):
    """An older election's own precinct map with its official votes on it: (frame lon/lat, {field: votes array}); see _load_older."""
    keys, geoms, vals = _load_older(year)
    ll = gpd.GeoSeries(geoms, crs=EQUAL_AREA_CRS).to_crs("EPSG:4326").values
    ids = _unique(["%s %s" % (k[0], k[1].replace("|", " ")) for k in keys])
    return _shapes_frame(ids, [k[1].split("|")[0] for k in keys], [k[0] for k in keys], ll), vals


def read_year(year):
    """(sets, candidate frame, reference county totals) of one election. Each set is {"name", "shapes" (lon/lat), "votes", "direct"}:
    `direct` sets are on the 2026 precincts themselves (their votes are copied to the 2026 map); the others are allocated."""
    t0 = time.time()
    precincts, cands = _year_data(year)[:2]
    reg = Registry()
    cid_of = {}
    order = lambda c: (c[1] == "Write-ins", c[2] != "DEM", c[2] != "REP", c[1])
    for (office, district), lst in sorted(cands.items()):
        contest, dist = OFFICE_CONTEST[office], ("%02d" % int(district) if district else "")
        for fld, name, party in sorted(lst, key=order):
            cid_of[fld] = (contest, dist, reg.cid(contest, dist, name, party))
    cand_frame = reg.frame()
    code_of = lambda k: k[0]
    rows = [(COUNTIES[code_of(k)][0] if code_of(k) in COUNTIES else code_of(k), cid_of[f][0], cid_of[f][2], v)
            for k, vs in precincts.items() for f, v in vs.items() if f in cid_of]
    results_ref = pd.DataFrame(rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()
    ref = sov_reference(year, cand_frame)
    if ref is None:
        say(f"{year}: no statement of votes, so the check compares the layers with the whole results file")
        ref = results_ref

    if year == BASE_YEAR:
        frame, index = shapes_base()
        ids = frame["prec_id"].to_numpy()
        pairs, lost = [], 0.0
        for key, votes in precincts.items():
            i = index.get(key)
            if i is None:
                lost += sum(votes.values())
            else:
                pairs.append((i, votes))
        rows = [(ids[i], cid_of[f][0], cid_of[f][1], cid_of[f][2], v) for i, votes in pairs for f, v in votes.items() if v and f in cid_of]
        long = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"]).groupby(
            ["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
        direct = True
    else:
        frame, vals = _older_frame(year)
        ids = frame["prec_id"].to_numpy()
        parts = []
        for f, arr in vals.items():
            if f not in cid_of:
                continue
            nz = np.flatnonzero(arr)
            if len(nz):
                parts.append(pd.DataFrame({"unit": ids[nz], "contest": cid_of[f][0], "district": cid_of[f][1], "cid": cid_of[f][2],
                                           "votes": arr[nz]}))
        long = pd.concat(parts, ignore_index=True).groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
        lost, direct = 0.0, False
    placed = long["votes"].sum()
    say(f"{year}: {len(precincts):,} results precincts, {len(frame):,} shapes; {placed:,.0f} votes placed"
        + (f", {lost:,.0f} with no matching shape" if direct else "") + f" in {time.time() - t0:.0f}s")
    return [{"name": "", "shapes": frame, "votes": long, "direct": direct}], cand_frame, ref


def _ascii_tokens(*parts):
    text = unicodedata.normalize("NFKD", " ".join(parts)).encode("ascii", "ignore").decode().upper()
    return {t for t in re.findall(r"[A-Z]+", text) if len(t) >= 3}


def sov_reference(year, cand_frame):
    """Official county totals from the year's statement of votes (<mmddyyyy>Election.txt): a frame of county, contest, cid, votes, or None
    when the year has no such file. A line is matched to a candidate of the formatted data by race, party and the names in common."""
    name = SOV_FILES.get(year)
    path = os.path.join(RAW_DIR, name) if name else None
    if not path or not os.path.exists(path):
        return None
    pool = {}
    for r in cand_frame.itertuples(index=False):
        pool.setdefault((r.contest, r.district), []).append((r.cid, r.candidate, r.party, _ascii_tokens(r.candidate)))
    full_party = {v: k for k, v in PARTY_FULL.items()}
    rows, missed = [], {}
    with open(path, encoding="latin-1", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        next(reader, None)
        for r in reader:
            if len(r) < 15:
                continue
            contest = SOV_RACES.get(r[3].strip())
            votes = r[14].strip().replace(",", "")
            if contest is None or not votes.isdigit():
                continue
            district = "%02d" % int(r[7]) if contest in ("CNG", "SEN", "HSE") and r[7].strip().isdigit() else ""
            cands = pool.get((contest, district), [])
            who = " ".join(r[11:14])
            if re.search(r"(?i)write[\s-]*in", who):
                hit = [c for c in cands if c[1] == "Write-ins"]
            else:
                p3 = party3(_PARTY_CODES.get(r[1].strip(), "OTHER"))
                same = [c for c in cands if full_party.get(c[2], "OTH") == p3]
                tokens = _ascii_tokens(*r[11:14])
                hit = [c for c in same if c[3] & tokens] or (same if len(same) == 1 else [])
            if len(hit) != 1:
                missed[(contest, district, who.strip())] = missed.get((contest, district, who.strip()), 0) + int(votes)
                continue
            code = r[5].strip()
            rows.append((COUNTIES[code][0] if code in COUNTIES else code, contest, hit[0][0], int(votes)))
    if missed:
        say(f"{year}: {len(missed)} statement-of-votes lines match no candidate of the results ({sum(missed.values()):,} votes), e.g. "
            + "; ".join("%s %s %s (%s)" % (k[0], k[1], k[2], f"{v:,}") for k, v in sorted(missed.items(), key=lambda x: -x[1])[:5]))
    return pd.DataFrame(rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()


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

    p24_ll = shapes_base()[0]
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
    common.fd_write_report(OUT_DIR, YEARS, "Florida")
    common.fd_ensure_demographics("FloridaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
