"""IdahoData: turns Idaho's raw election files into Civitas's one standard format (the same one as CaliforniaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python IdahoData.py                      every year
    python IdahoData.py 2026 2024            only those years (2026 first if the 2026 map has never been written)
    python IdahoData.py --county=Ada --county="Nez Perce"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Idaho/...
Writes  Election Info/Formatted Data/Idaho/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2026map.csv           the same votes moved onto the 2026 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV, LTG, SOS, CNT (controller), TRS (treasurer), ATG, SPI (public instruction), CNG (U.S. House), SEN (State
Senate), HSA and HSB (State House, seats A and B); district is two digits. Candidate ID = contest + party code + number (CNGDEM01);
only unique together with contest and district.

Where the votes come from (the same sources the old idaho.py used):
  2026        the Secretary of State's results workbook (Results_*.xlsx) on the Secretary of State's 2026 precinct GeoJSON (the base map).
  2024        the Secretary of State's 2024 workbook on the Redistricting Data Hub's 2024 shapes.
  2022        the counties' abstracts (2022/<County>.xlsx) on 2022 map (a partial map: some counties are missing, as in the old build).
  2020-2016   the counties' abstracts on the Redistricting Data Hub's shapes of the year (six 2020 counties were typed in from scans).
County-wide absentee counts that belong to no precinct are spread over their county's precincts (see _spread_absentee).
Votes are moved between maps the way the app always did: in proportion to the voting-age population living in each overlap.
The check compares the layers with the whole results file of each year (the absentee counts included)."""
import csv
import difflib
import io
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
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Idaho")
ELECTION_DIR = RAW_DIR   # (the pasted-in code below calls it that)
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Idaho")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Idaho")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_16_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_16_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "id_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()
RDH_2024_ZIP = os.path.join(RAW_DIR, "id_2024_gen_prec.zip")
ZIP_PATH = os.path.join(RAW_DIR, "Idaho_Voting_Precincts_Boundaries.geojson")   # the base map: the 2026 precincts

common.FD_LAYER_NAMES["map2026"] = "2026 Map"


def say(msg):
    print(msg, flush=True)


# ---- code carried over from the old idaho.py: the workbook readers, abstracts, precinct-name matching, absentee spreading ----
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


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


def _classify(race):
    """(office code, district) of a race title, or None for a race Civitas does not map. Offices: PRE (president), USH (U.S. House,
    district "1"), SEN (State Senate, district "12") and HSE (State House; the district and the seat, "12A")."""
    if race == "United States President":
        return "PRE", ""
    m = re.fullmatch(r"United States Representative District (\d+)", race)
    if m:
        return "USH", str(int(m.group(1)))
    m = re.fullmatch(r"State Senator District (\d+)", race)
    if m:
        return "SEN", str(int(m.group(1)))
    m = re.fullmatch(r"State Representative District (\d+) Seat ([AB])", race)
    if m:
        return "HSE", "%d%s" % (int(m.group(1)), m.group(2))
    return None


_PARTY_CODES = {"Democratic": "DEM", "Republican": "REP", "Constitution": "CON", "Libertarian": "LBT", "Independent": "IND"}


def read_sos(path):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) from the Secretary of State's workbook.
    A candidate's field is "OFFICE|district|name". The Overvotes and Undervotes lines are not candidates and are left out. A candidate
    whose party is blank (a write-in) is in the party "OTHER"."""
    precincts, cands = {}, {}
    with zipfile.ZipFile(path) as z:
        for _sheet, shared, part in _sheets(z):
            rows = _rows(z, shared, part)
            for rn in sorted(rows):
                row = rows[rn]
                race = _classify(_clean(row.get(4, "")))
                name = _clean(row.get(6, ""))
                if race is None or name in ("", "Overvotes", "Undervotes"):
                    continue
                county = _clean(row.get(1, ""))
                if county.endswith(" County"):
                    county = county[:-7]
                field = "%s|%s|%s" % (race[0], race[1], name)
                votes = precincts.setdefault((county, str(row.get(2, "")).strip()), {})
                votes[field] = votes.get(field, 0.0) + _votes(row.get(7, ""))
                lst = cands.setdefault(race, [])
                if field not in [c[0] for c in lst]:
                    lst.append((field, name, _PARTY_CODES.get(_clean(row.get(5, "")), "OTHER")))
    return precincts, cands


# ---- The county abstracts of 2020, 2018 and 2016 ------------------------------------------------------------------------------
# The Secretary of State has no precinct file before 2024, so the older years come from the counties' own abstracts: one workbook per
# county with a sheet for each contest, in one template: titles in the rows above the header row ("UNITED STATES / SENATOR",
# "LEGISLATIVE DIST 9" over "ST SEN", "ST REP A", "ST REP B"), the party in the row above the candidate names, and one row per precinct.
# 2020 is one zip (2020_General_Abstracts.zip); six of its counties (Butte, Camas, Custer, Gem, Idaho and Owyhee) sent scanned pages
# instead, which were typed into abstracts_2020_pdf/<County>.csv (office, district, party, candidate, precinct, votes) and every column's
# sum was checked against the county total printed on the page. 2018 and 2016 are a folder of workbooks each (<year>/<County>.xlsx);
# the counties that sent old-format .xls files were saved as .xlsx into <year>/converted/. The precincts are matched to the RDH
# precinct shapes of the year (id_<year>.zip), whose votes for the statewide races are also used to check the match.
ABSTRACTS_ZIP = os.path.join(ELECTION_DIR, "2020_General_Abstracts.zip")
ABSTRACT_PDF_DIR = os.path.join(ELECTION_DIR, "abstracts_2020_pdf")
SHAPES_2020_ZIP = os.path.join(ELECTION_DIR, "id_2020.zip")
OLD_YEARS = ("2022", "2020", "2018", "2016")   # the years read from county abstracts
ABSTRACT_DIRS = {"2022": os.path.join(ELECTION_DIR, "2022"), "2018": os.path.join(ELECTION_DIR, "2018"),
                 "2016": os.path.join(ELECTION_DIR, "2016")}
# 2022 has no precinct map of its own yet. MAP_2022 is a GeoJSON of the precincts of the counties whose 2022 precincts could be matched
# (one by one, by name and by vote share) to the 2024 shapes (the 2026 ones for Elmore and Idaho): each feature has COUNTY and
# PRECINCT_2022, the precinct's name in the county's 2022 abstract. 2022/ holds one workbook (<County>.xlsx) for each county in the map;
# the counties that are not in it yet (Adams, Canyon, Clark, Fremont, Shoshone and Twin Falls) are left out of 2022. To add one, put
# its workbook in 2022/ and its precincts (with the county's precinct names) in the map.
MAP_2022 = os.path.join(ELECTION_DIR, "2022 map", "Idaho_2022_Precincts_partial.geojson")
SHAPE_ZIPS = {"2020": SHAPES_2020_ZIP, "2018": os.path.join(ELECTION_DIR, "id_2018.zip"),
              "2016": os.path.join(ELECTION_DIR, "id_2016.zip")}
# The RDH file's vote columns for the statewide races: {(office, candidate's surname): column}.
_RDH_COLUMNS = {
    "2020": {("PRE", "biden"): "G20PREDBID", ("PRE", "trump"): "G20PRERTRU", ("PRE", "jorgensen"): "G20PRELJOR",
             ("PRE", "west"): "G20PREIWES", ("PRE", "pierce"): "G20PREIPIE", ("PRE", "blankenship"): "G20PREIBLA",
             ("PRE", "fuente"): "G20PREIFUE", ("USS", "risch"): "G20USSRRIS", ("USS", "jordan"): "G20USSDJOR",
             ("USS", "fleming"): "G20USSIFLE", ("USS", "writz"): "G20USSCWRI"},
    "2018": {("GOV", "little"): "G18GOVRLIT", ("GOV", "jordan"): "G18GOVDJOR", ("GOV", "boeck"): "G18GOVLBOE",
             ("GOV", "bayes"): "G18GOVCBAY", ("GOV", "marie"): "G18GOVOWRI", ("LTG", "mcgeachin"): "G18LTGRMCG",
             ("LTG", "collum"): "G18LTGDCOL", ("SOS", "denney"): "G18SOSRDEN", ("SOS", "humble"): "G18SOSDHUM",
             ("CON", "woolf"): "G18CONRWOO", ("TRE", "ellsworth"): "G18TRERELL", ("ATG", "wasden"): "G18ATGRWAS",
             ("ATG", "bistline"): "G18ATGDBIS", ("SPI", "ybarra"): "G18SPIRYBA", ("SPI", "wilson"): "G18SPIDWIL"},
    "2016": {("PRE", "trump"): "G16PRERTRU", ("PRE", "clinton"): "G16PREDCLI", ("PRE", "johnson"): "G16PRELJOH",
             ("PRE", "copeland"): "G16PRECCOP", ("PRE", "mcmullin"): "G16PREIMCM", ("PRE", "stein"): "G16PREISTE",
             ("PRE", "castle"): "G16PREICAS", ("PRE", "fuente"): "G16PREIFUE", ("USS", "crapo"): "G16USSRCRA",
             ("USS", "sturgill"): "G16USSDSTU", ("USS", "writz"): "G16USSCWRI"},
}
_RDH_FIELDS = {y: list(cols.values()) for y, cols in _RDH_COLUMNS.items()}
_ABSTRACT_PARTIES = {"DEM": "DEM", "REP": "REP", "CON": "CON", "LIB": "LBT", "IND": "IND"}
_TOTAL_ROW = re.compile(r"^(co\.?|county|grand|absentee)?\s*total|^total", re.I)


def _abstract_race(title, ctx):
    """(office, district) of a column's title text (upper case), or None for a contest Civitas does not map. `ctx` keeps the
    legislative district named by the last "LEGISLATIVE DIST n" title, which the State Senate and House columns after it belong to."""
    m = re.search(r"LEGISLATIVE DIST\.?\s*(\d+)", title)
    if m:
        ctx["leg"] = int(m.group(1))
    if "PRESIDENT" in title:
        return "PRE", ""
    if "UNITED STATES" in title and "SENATOR" in title:
        return "USS", ""
    if "GOVERNOR" in title:   # 2018's statewide offices: the Governor's and Lieutenant Governor's columns have their own titles
        return ("LTG", "") if re.search(r"LIEUTENANT|\bLT\b", title) else ("GOV", "")
    if "COUNTY" not in title:
        if "SECRETARY" in title and "STATE" in title:
            return "SOS", ""
        if "STATE" in title and "CONTROLLER" in title:
            return "CON", ""
        if "STATE" in title and "TREASURER" in title:
            return "TRE", ""
        if "ATTORNEY" in title and "GENERAL" in title:
            return "ATG", ""
        if "SUPERINTENDENT" in title and "PUBLIC INSTRUCTION" in title:
            return "SPI", ""
    m = re.search(r"REPRESENTATIVE.*DISTRICT (\d)|DISTRICT (\d).*REPRESENTATIVE", title)
    if m and "ST REP" not in title and "ST SEN" not in title:
        return "USH", m.group(1) or m.group(2)
    if "UNITED STATES" in title and "REPRESENTATIVE" in title and "ST REP" not in title:   # no district in the title: see read_abstracts
        return "USH", ""
    if re.search(r"\bST SEN", title) and ctx.get("leg"):
        return "SEN", str(ctx["leg"])
    m = re.search(r"\b(?:ST )?REP\.?\s*([AB])\b", title)
    if m and ctx.get("leg"):
        return "HSE", "%d%s" % (ctx["leg"], m.group(1))
    return None


def _abstract_book(county, z):
    """[(county, precinct, office, district, candidate, party, votes)] of one county's workbook. A header row can hold several tables side
    by side (Ada County's sheets for two legislative districts), each with its own "Precinct" column and its own precinct names."""
    out = []
    for sheet, shared, part in _sheets(z):
        if sheet.strip().lower() == "tenexreport":   # Power County's unofficial election-night export
            continue
        rows = _rows(z, shared, part)
        for h in sorted(rn for rn in rows if any(_clean(v).lower() == "precinct" for v in rows[rn].values())):
            labels = sorted(k for k, v in rows[h].items() if _clean(v).lower() == "precinct")
            for label_col, next_col in zip(labels, labels[1:] + [10 ** 6]):
                ctx, cur, cols = {}, None, {}
                for c in sorted(k for k in rows[h] if label_col < k < next_col):
                    # (a number in the rows above is the previous table's total row, when two tables are stacked in one sheet)
                    title = " / ".join(t for t in (_clean(rows.get(rn, {}).get(c, "")) for rn in range(max(1, h - 5), h - 1))
                                       if t and not re.fullmatch(r"[\d.,%\s]+", t))
                    if title:
                        cur = _abstract_race(title.upper(), ctx)
                    name = _clean(re.sub(r"(?i)\(?\s*\b(?:write[- ]?in|w/i)\b\s*\)?", " ", str(rows[h][c])))   # "Write In Lisa Marie", "Lisa Marie W/I"
                    if cur and name:
                        cols[c] = (cur, name, _ABSTRACT_PARTIES.get(_clean(rows.get(h - 1, {}).get(c, "")).upper(), "OTHER"))
                started = False
                for rn in sorted(r for r in rows if r > h):
                    label = _clean(rows[rn].get(label_col, ""))
                    if not label:
                        if started:
                            break
                        continue
                    if re.fullmatch(r"precincts?(\s*(name|number|no\.?|#))?", label.lower()) or _TOTAL_ROW.match(label):   # (a header; not Clark's "PRECINCT #1")
                        break
                    started = True
                    for c, ((office, district), name, party) in cols.items():
                        out.append((county, label, office, district, name, party, _votes(rows[rn].get(c, ""))))
    return out


def _abstract_pdf_rows(path):
    """[(county, precinct, office, district, candidate, party, votes)] of a county typed in from its scanned abstract."""
    county = os.path.splitext(os.path.basename(path))[0]
    out = []
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            out.append((county, _clean(r["precinct"]), r["office"], r["district"], _clean(r["candidate"]),
                        _ABSTRACT_PARTIES.get(r["party"].strip().upper(), "OTHER"), float(r["votes"])))
    return out


def _abstract_files(year):
    """{county: path of its workbook} of a year kept as a folder (2018, 2016): the .xlsx files there, and the .xlsx copies of the
    old-format .xls files in the folder's "converted" subfolder."""
    folder = ABSTRACT_DIRS[year]
    paths = {}
    for sub in (folder, os.path.join(folder, "converted")):
        if os.path.isdir(sub):
            for name in sorted(os.listdir(sub)):
                if name.lower().endswith(".xlsx") and not name.startswith("~"):
                    paths.setdefault(os.path.splitext(name)[0], os.path.join(sub, name))
    missing = sorted(os.path.splitext(n)[0] for n in os.listdir(folder) if n.lower().endswith(".xls")
                     and os.path.splitext(n)[0] not in paths) if os.path.isdir(folder) else []
    if missing:
        raise SystemExit("%s: %s are old-format .xls files; save them as .xlsx into %s" % (year, ", ".join(missing),
                                                                                         os.path.join(folder, "converted")))
    return paths


def read_abstracts(year="2020"):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) of a general election (2020, 2018 or 2016)
    from the county abstracts. A field is "OFFICE|district|name". Counties spell a candidate differently ("Jim Risch", "James E.
    Risch"), so the candidates of a race are told apart by surname: the spelling used most is the name, and the party most often given
    is the party. A congressional race whose title has no district is given the district its candidates ran in elsewhere. A precinct
    name is kept as the county wrote it; the matching to the shapes is in _match_precincts."""
    raw = []
    if year == "2020":
        with zipfile.ZipFile(ABSTRACTS_ZIP) as outer:
            for entry in sorted(outer.namelist()):
                if entry.lower().endswith(".xlsx") and not os.path.basename(entry).startswith("~"):
                    county = os.path.splitext(os.path.basename(entry))[0]
                    with zipfile.ZipFile(io.BytesIO(outer.read(entry))) as z:
                        raw.extend(_abstract_book(county, z))
        if os.path.isdir(ABSTRACT_PDF_DIR):
            for name in sorted(os.listdir(ABSTRACT_PDF_DIR)):
                if name.lower().endswith(".csv"):
                    raw.extend(_abstract_pdf_rows(os.path.join(ABSTRACT_PDF_DIR, name)))
    else:
        for county, path in _abstract_files(year).items():
            with zipfile.ZipFile(path) as z:
                raw.extend(_abstract_book(county, z))
    seen = {}   # a congressional candidate's district, from the counties whose titles say it (none for one who ran in both)
    for county, precinct, office, district, name, party, votes in raw:
        if office == "USH" and district:
            seen.setdefault(_surname(name).lower(), set()).add(district)
    district_of = {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}
    raw = [(c, p, o, (district_of.get(_surname(n).lower(), "") if o == "USH" and not d else d), n, pt, v)
           for c, p, o, d, n, pt, v in raw]
    raw = [r for r in raw if not (r[2] == "USH" and not r[3])]
    # A misspelled surname ("Beck" for "Boeck") is the same candidate when the race, the party and most of the letters agree.
    seen = {}
    for county, precinct, office, district, name, party, votes in raw:
        e = seen.setdefault((office, district, _surname(name).lower()), {"n": 0, "parties": {}})
        e["n"] += 1
        e["parties"][party] = e["parties"].get(party, 0) + 1
    same_as = {}
    for k in sorted(seen, key=lambda k: -seen[k]["n"]):
        pk = max(seen[k]["parties"], key=seen[k]["parties"].get)
        for big in sorted((b for b in seen if b[:2] == k[:2] and seen[b]["n"] > seen[k]["n"] and b not in same_as),
                          key=lambda b: -seen[b]["n"]):
            pb = max(seen[big]["parties"], key=seen[big]["parties"].get)
            ratio = difflib.SequenceMatcher(None, k[2], big[2]).ratio()
            if (pk == pb and pk != "OTHER" and ratio >= 0.66) or (ratio >= 0.9 and "OTHER" in (pk, pb)):
                same_as[k] = big
                break

    def candidate_key(office, district, name):
        k = (office, district, _surname(name).lower())
        return same_as.get(k, k)
    spellings, parties = {}, {}
    for county, precinct, office, district, name, party, votes in raw:
        key = candidate_key(office, district, name)
        spellings.setdefault(key, {}).setdefault(name, 0)
        spellings[key][name] += 1
        parties.setdefault(key, {}).setdefault(party, 0)
        parties[key][party] += 1
    canon = {}
    for key, names in spellings.items():
        name = max(names, key=lambda n: (names[n], len(n)))
        counted = {p: n for p, n in parties[key].items() if p != "OTHER"}
        canon[key] = (name, max(counted, key=counted.get) if counted else "OTHER")
    precincts, cands = {}, {}
    for county, precinct, office, district, name, party, votes in raw:
        cname, cparty = canon[candidate_key(office, district, name)]
        field = "%s|%s|%s" % (office, district, cname)
        cell = precincts.setdefault((county, precinct), {})
        cell[field] = cell.get(field, 0.0) + votes
        lst = cands.setdefault((office, district), [])
        if field not in [c[0] for c in lst]:
            lst.append((field, cname, cparty))
    for county in {c for c, _p in precincts}:   # a row that repeats the county's totals (Clark County's "320") is not a precinct
        rows = {p: v for (c, p), v in precincts.items() if c == county}
        for name, cell in rows.items():
            rest = [v for p, v in rows.items() if p != name]
            same = [f for f, x in cell.items() if x > 0 and abs(sum(r.get(f, 0.0) for r in rest) - x) < 0.5]
            if len(same) >= 2 and len(same) == sum(1 for x in cell.values() if x > 0):
                del precincts[(county, name)]
    fixes = {c: f for (y, c), f in _ABSTRACT_NAME_FIXES.items() if y == year}
    if fixes:
        renamed = {}
        for (c, p), v in precincts.items():   # two names that become one (a precinct's split lines) have their votes added
            cell = renamed.setdefault((c, fixes.get(c, {}).get(p, p)), {})
            for f, x in v.items():
                cell[f] = cell.get(f, 0.0) + x
        precincts = renamed
    return precincts, cands


def _norm_name(s):
    """A precinct name to compare: lower case, without punctuation or leading zeros ("Buhl 04" is "buhl4"), "No." as north."""
    s = s.lower().replace("no.", "north").replace("so.", "south")
    return re.sub(r"[^a-z0-9]", "", re.sub(r"(?<!\d)0+(?=\d)", "", s))


# Bonneville County's 2018 abstract numbers its precincts 55 to 59 one place off the RDH shapes' numbers (found by comparing their votes:
# each abstract precinct has the votes of the shape it is mapped to, plus the same 17-18% for the absentee ballots counted together).
_ABSTRACT_NAME_FIXES = {("2018", "Bonneville"): {"55": "56", "56": "57", "57": "58", "58": "59", "59": "55"},
                        # Canyon County's 2022 abstract has five extra lines for parts of precincts (a ballot style within the precinct:
                        # "0409 - GEN-HOL" is part of 0409). The county's 2022 precinct map draws 51 precincts and none of these, so each
                        # line is added to its precinct's "- GEN" line (the two lines together vote like the precinct's 2024 shape).
                        # Adams County's 2022 abstract has a small Bear precinct (37 votes) that the 2024 and 2026 maps no longer have (its
                        # five precincts are Indian Valley, Council, North Council, New Meadows and Little Salmon River). Bear is in the
                        # west of the county, which the Council precinct covers, so its votes are added to Council's.
                        ("2022", "Adams"): {"BEAR": "COUNCIL"},
                        ("2022", "Canyon"): {"0409 - GEN-HOL": "0409 - GEN", "0810 - GEN-IM": "0810 - GEN", "3813 - GEN-KUF": "3813 - GEN",
                                             "4923 - GEN-KUF": "4923 - GEN", "5023 - GEN-KUF": "5023 - GEN"}}


# Twin Falls County's shapes call the city's precincts "TF 01"; its abstract calls them "Twin Falls 1".
_SHAPE_NAME_ALIASES = {"Twin Falls": (("TF ", "Twin Falls "),)}


def _core_name(s):
    return _norm_name(re.sub(r"^[#\d\s\-\.]+", "", s))


def _lead_number(s):
    m = re.match(r"[#\s]*0*(\d+)\b", s)
    return int(m.group(1)) if m else None


def _tail_number(s):
    m = re.search(r"(\d+)\s*$", s)
    return int(m.group(1)) if m else None


def _rdh_vector(votes, year):
    """The statewide races' votes of a precinct (president and U.S. Senate in 2020 and 2016, the Governor and the other executive
    offices in 2018), in the order of _RDH_FIELDS[year]: what the RDH file of that year has."""
    if year not in _RDH_COLUMNS:   # 2026's map has no votes to compare with
        return ()
    cols = _RDH_COLUMNS[year]
    vec = dict.fromkeys(_RDH_FIELDS[year], 0.0)
    for field, v in votes.items():
        office, _district, name = field.split("|", 2)
        col = cols.get((office, _surname(name).lower()))
        if col:
            vec[col] += v
    return tuple(vec[f] for f in _RDH_FIELDS[year])


def _match_precincts(year, county, names, votes, shapes):
    """Matches one county's abstract precinct names to its RDH shapes of that year. `names` are the abstract's precinct names,
    `votes[name]` is that precinct's {field: votes}, `shapes` is a list of (shape number, name, voting district code, statewide vote
    vector).
    Returns ({name: shape number}, [names with votes that found no shape: absentee counts and the like]).
    Counties write names their own way ("1 Annis", "#1 Plano", "Buhl 1" for the shape "Buhl 04"), so the names that have votes are
    compared in rounds, each only for what is still unmatched and only where the match is the only one on both sides: the same
    president and senate votes, the same name, the same name without its number, the same number, a name that continues the other, a
    close spelling. Then the names with no votes of their own (a precinct's other spellings in the legislative sheets) join the shape
    they look like."""
    renames = _SHAPE_NAME_ALIASES.get(county, ())
    shapes = [(s[0], next((new + s[1][len(old):] for old, new in renames if s[1].startswith(old)), s[1]), s[2], s[3]) for s in shapes]
    total = {n: sum(votes[n].values()) for n in names}
    vec = {n: _rdh_vector(votes[n], year) for n in names}
    has_votes = (lambda n: sum(vec[n]) > 0) if year in _RDH_COLUMNS else (lambda n: total[n] > 0)   # (no vectors to compare in 2026)
    left_a, left_s, result = [n for n in names if has_votes(n)], list(shapes), {}

    def one_to_one(key_a, key_s):
        by_a, by_s = {}, {}
        for n in left_a:
            k = key_a(n)
            if k is not None:
                by_a.setdefault(k, []).append(n)
        for s in left_s:
            k = key_s(s)
            if k is not None:
                by_s.setdefault(k, []).append(s)
        for k, ns in by_a.items():
            if len(ns) == 1 and len(by_s.get(k, [])) == 1:
                result[ns[0]] = by_s[k][0][0]
                left_a.remove(ns[0])
                left_s.remove(by_s[k][0])

    def shape_number(s):
        return int(s[1][-3:]) if s[1].isdigit() and len(s[1]) >= 5 else _lead_number(s[1])

    def apart(name):   # a name without its trailing number: "Challis 1" and "Challis"
        return re.sub(r"\d+$", "", _norm_name(name)) or None

    def near(a, b):
        return len(a) >= 4 and len(b) >= 4 and (a in b or b in a)

    if year in _RDH_COLUMNS:
        one_to_one(lambda n: vec[n] if sum(vec[n]) > 0 else None, lambda s: s[3] if sum(s[3]) > 0 else None)
    one_to_one(_norm_name, lambda s: _norm_name(s[1]))
    one_to_one(_core_name, lambda s: _core_name(s[1]) or None)
    one_to_one(_lead_number, shape_number)
    one_to_one(_tail_number, lambda s: _tail_number(s[1]))
    one_to_one(apart, lambda s: apart(s[1]))
    one_to_one(lambda n: _lead_number(n) if _lead_number(n) is not None else _tail_number(n),
               lambda s: int(s[2][-3:]) if s[2].strip().isdigit() else None)
    for n in list(left_a):   # one shape's name continues this name (or this name continues the shape's), and no other does
        if re.search(r"abs", n, re.I):
            continue
        hits = [s for s in left_s if near(_core_name(n), _core_name(s[1]))]
        if len(hits) == 1 and sum(1 for m in left_a if near(_core_name(m), _core_name(hits[0][1]))) == 1:
            result[n] = hits[0][0]
            left_a.remove(n)
            left_s.remove(hits[0])
    for n in list(left_a):   # a misspelling
        if re.search(r"abs", n, re.I):
            continue
        close = difflib.get_close_matches(_norm_name(n), [_norm_name(s[1]) for s in left_s], 1, 0.85)
        hits = [s for s in left_s if close and _norm_name(s[1]) == close[0]]
        if len(hits) == 1:
            result[n] = hits[0][0]
            left_a.remove(n)
            left_s.remove(hits[0])
    by_norm, by_core = {}, {}
    for s in shapes:
        by_norm.setdefault(_norm_name(s[1]), set()).add(s[0])
        by_core.setdefault(_core_name(s[1]), set()).add(s[0])

    def alias(n):   # the shape another spelling of this name belongs to: a matched name, or a shape's name, it equals or looks like
        key, core = _norm_name(n), _core_name(n)
        found = {result[m] for m in result if _norm_name(m) == key or (core and _core_name(m) == core)}
        found = found or by_norm.get(key, set()) or (by_core.get(core, set()) if core else set())
        if len(found) == 1:
            return next(iter(found))
        known = {_core_name(m): {result[m]} for m in result}
        for k, v in by_core.items():
            known.setdefault(k, set()).update(v)
        pick = [k for k in known if near(core, k)]
        if len(pick) != 1 and re.search(r"[a-z]{4}", core):
            pick = difflib.get_close_matches(core, list(known), 1, 0.8)
        return next(iter(known[pick[0]])) if len(pick) == 1 and len(known[pick[0]]) == 1 else None

    pools = []
    for n in names:   # the other spellings, and what is left: absentee counts and the like
        if n in result:
            continue
        place = re.sub(r"(?i)absentee|\babs\b|[:#\d]", " ", n).strip() if re.search(r"abs", n, re.I) else None
        shape = alias(place) if place and len(_norm_name(place)) >= 4 else None if place is not None else alias(n)
        if shape is not None:
            result[n] = shape
        elif total[n] > 0:
            pools.append(n)
    return result, pools


# ---- 2026: the Secretary of State's results and precinct map -------------------------------------------------------------------
# The newest election is the base map, as in South Carolina: the Secretary of State's "Idaho Voting Precincts Boundaries" GeoJSON
# (the 2024 precincts, 104 of them changed on 2026-01-01) holds the precincts every older year is allocated onto, and the results of
# the 2026 general are the statewide results workbook (Results_*.xlsx, its "Precinct Results" sheet: Precinct, County, Office Name,
# Contest ID, Ballot Name, Choice ID, Party, Total), matched to the map's precincts by county and precinct name.
BASE_YEAR = "2026"
GEOJSON_2026 = ZIP_PATH
_RESULTS_2026 = sorted(f for f in (os.listdir(ELECTION_DIR) if os.path.isdir(ELECTION_DIR) else []) if re.fullmatch(r"Results_.*\.xlsx", f))
RESULTS_2026_XLSX = os.path.join(ELECTION_DIR, _RESULTS_2026[0] if _RESULTS_2026 else "Results.xlsx")
_CONTESTS_2026 = {"ussen": ("USS", ""), "gov": ("GOV", ""), "ltgov": ("LTG", ""), "sos": ("SOS", ""), "sco": ("CON", ""),
                  "sto": ("TRE", ""), "ag": ("ATG", ""), "spi": ("SPI", "")}
# Bonner County's results call ten of its precincts by their four-letter codes; the other twenty are the first letters of the map's names
# (checked against the legislative district: Careywood, Spirit Valley and Clagstone are the three in District 2).
_RESULT_NAME_FIXES_2026 = {"Bonner": {"CARW": "Careywood", "CKFK": "Clark Fork", "EAPR": "East Priest River", "EDGM": "Edgemere",
                                      "GRCK": "Grouse Creek", "PRLK": "Priest Lake", "SOSD": "South Side", "SPVY": "Spirit Valley",
                                      "WMND": "Westmond", "WPRV": "West Priest River"}}
_PARTIES_2026 = {"Republican": "REP", "Republican Party": "REP", "Democratic": "DEM", "Democratic Party": "DEM",
                 "Constitution": "CON", "Constitution Party": "CON", "Libertarian": "LBT", "Libertarian Party": "LBT",
                 "Independent": "IND", "Independent Party": "IND"}


def _contest_2026(contest_id):
    """(office, district) of a contest id of the results workbook ("usrep1", "sen10", "rep10a", "gov"), or None for any other contest."""
    if contest_id in _CONTESTS_2026:
        return _CONTESTS_2026[contest_id]
    m = re.fullmatch(r"usrep(\d)", contest_id)
    if m:
        return "USH", m.group(1)
    m = re.fullmatch(r"sen(\d+)", contest_id)
    if m:
        return "SEN", str(int(m.group(1)))
    m = re.fullmatch(r"rep(\d+)([ab])", contest_id)
    if m:
        return "HSE", "%d%s" % (int(m.group(1)), m.group(2).upper())
    return None


def read_results_2026(path=None):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}) of the 2026 general election from the
    results workbook. A field is "OFFICE|district|name". The Ballots Cast, Under Votes and Over Votes lines are not candidates. The
    certified write-ins keep their names ("(Write-in)" is dropped); the uncertified ones are one candidate, "Write-ins"."""
    precincts, cands = {}, {}
    with zipfile.ZipFile(path or RESULTS_2026_XLSX) as z:
        for sheet, shared, part in _sheets(z):
            if sheet.strip() != "Precinct Results":
                continue
            rows = _rows(z, shared, part)
            party_votes = {}
            for rn in sorted(rows):
                if rn == 1:
                    continue
                r = rows[rn]
                race = _contest_2026(_clean(r.get(4, "")))
                name = _clean(r.get(5, ""))
                if race is None or name in ("", "Ballots Cast", "Under Votes", "Over Votes"):
                    continue
                name = "Write-ins" if re.search(r"(?i)uncertified write", name) else _clean(re.sub(r"(?i)\(\s*write[- ]?in\s*\)", " ", name))
                county = _clean(r.get(2, ""))
                county = county[:-7] if county.endswith(" County") else county
                field = "%s|%s|%s" % (race[0], race[1], name)
                cell = precincts.setdefault((county, _clean(r.get(1, ""))), {})
                cell[field] = cell.get(field, 0.0) + _votes(r.get(8, ""))
                party = _PARTIES_2026.get(_clean(r.get(7, "")), "OTHER")
                party_votes.setdefault(field, {}).setdefault(party, 0)
                party_votes[field][party] += 1
                lst = cands.setdefault(race, [])
                if field not in [c[0] for c in lst]:
                    lst.append([field, name, party])
            for lst in cands.values():   # the party most often given (the workbook says "Republican" in some counties, "Republican Party" in others)
                for c in lst:
                    counted = {p: n for p, n in party_votes[c[0]].items() if p != "OTHER"}
                    c[2] = max(counted, key=counted.get) if counted else "OTHER"
    precincts = {(c, _RESULT_NAME_FIXES_2026.get(c, {}).get(p, p)): v for (c, p), v in precincts.items()}
    return precincts, {k: [tuple(c) for c in v] for k, v in cands.items()}


SOS_XLSX = os.path.join(ELECTION_DIR, "sos_2024_general", "raw_races_general.xlsx")
YEARS = ("2026", "2024", "2022", "2020", "2018", "2016")
ELECTION_DATES = {"2026": "Nov. 3, 2026", "2024": "Nov. 5, 2024", "2022": "Nov. 8, 2022", "2020": "Nov. 3, 2020", "2018": "Nov. 6, 2018",
                  "2016": "Nov. 8, 2016"}
ALL_FOLDER = "id_2024_gen_all_prec"   # the 2024 shapes inside the RDH zip
COUNTY_BY_FIPS = {"001": "Ada", "003": "Adams", "005": "Bannock", "007": "Bear Lake", "009": "Benewah", "011": "Bingham",
                  "013": "Blaine", "015": "Boise", "017": "Bonner", "019": "Bonneville", "021": "Boundary", "023": "Butte",
                  "025": "Camas", "027": "Canyon", "029": "Caribou", "031": "Cassia", "033": "Clark", "035": "Clearwater",
                  "037": "Custer", "039": "Elmore", "041": "Franklin", "043": "Fremont", "045": "Gem", "047": "Gooding",
                  "049": "Idaho", "051": "Jefferson", "053": "Jerome", "055": "Kootenai", "057": "Latah", "059": "Lemhi",
                  "061": "Lewis", "063": "Lincoln", "065": "Madison", "067": "Minidoka", "069": "Nez Perce", "071": "Oneida",
                  "073": "Owyhee", "075": "Payette", "077": "Power", "079": "Shoshone", "081": "Teton", "083": "Twin Falls",
                  "085": "Valley", "087": "Washington"}
_PARTY_NAMES = {"DEM": "Democratic", "REP": "Republican", "CON": "Constitution", "LBT": "Libertarian", "IND": "Independent",
                "OTHER": "other"}
_PARTY_LETTERS = {"DEM": "D", "REP": "R", "CON": "C", "LBT": "L", "IND": "I", "OTHER": "O"}
_SOS = {}


def _year_data(year):
    """({(county, precinct): {field: votes}}, {(office, district): [(field, name, party)]}, {field: votes in the whole state}) of the
    election, read once. The precincts include the county-wide absentee counts (see _spread_absentee)."""
    if year in _SOS:
        return _SOS[year]
    if year == "2026":
        precincts, cands = read_results_2026()
    elif year in OLD_YEARS:
        precincts, cands = read_abstracts(year)
    else:
        precincts, cands = read_sos(SOS_XLSX)
    totals = {}
    for votes in precincts.values():
        for fld, v in votes.items():
            totals[fld] = totals.get(fld, 0.0) + v
    _SOS[year] = (precincts, cands, totals)
    return _SOS[year]

_NAME_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V", "ESQ", "MD", "PHD"}


def _surname(full_name):
    words = full_name.replace(",", " ").split()
    while len(words) > 1 and words[-1].strip(".").upper() in _NAME_SUFFIXES:
        words.pop()
    return words[-1]



def _shp_uri(folder):
    return "zip://%s!%s/%s.shp" % (RDH_2024_ZIP, folder, folder)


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


def _spread_absentee(out, pools):
    """Adds the county-wide absentee counts to the precincts. Eleven of the Secretary of State's "precincts" are not places
    ("Absentee", "ABS 25", "ABSENTEE LEGISLATIVE 6"): they hold the absentee ballots a county counted together, so no shape matches
    them (about 4.8% of the president's votes). They are spread the way South Carolina's county-wide lines are (and the way VEST does
    it): each candidate's pool votes go to the same county's precincts in proportion to that candidate's own votes in those precincts,
    counted before any pool is added (so two pools in one county do not depend on their order). A pool that is for one legislative
    district (Nez Perce's "ABSENTEE LEGISLATIVE 6", Twin Falls's "ABS 25") only goes to precincts of that district. A candidate with no
    votes in any eligible precinct keeps nothing (there is nobody to give them to). The totals otherwise add up exactly; the shares are
    estimates."""
    by_county = {}
    for key in out:
        by_county.setdefault(key[0], []).append(key)
    base = {key: dict(votes) for key, votes in out.items()}   # the precincts' own votes: the weights
    placed = lost = 0.0
    for (county, name), pool in sorted(pools.items()):
        peers = by_county.get(county, [])
        race_tot = {}   # precinct -> {race: its own votes}
        for peer in peers:
            tot = race_tot[peer] = {}
            for fld, v in base[peer].items():
                race = _race_of(fld)
                tot[race] = tot.get(race, 0.0) + v
        pool_races = {}
        for fld in pool:
            pool_races.setdefault(_race_of(fld), []).append(fld)
        legislative = [r for r in pool_races if r[0] in ("SEN", "HSE")]
        for race, fields in pool_races.items():
            if race in legislative or not legislative:
                eligible = [p for p in peers if race_tot[p].get(race, 0.0) > 0]
            else:   # a county-wide race: the precincts of the legislative district(s) this pool is for
                eligible = [p for p in peers if any(race_tot[p].get(r, 0.0) > 0 for r in legislative)]
            if not eligible:
                eligible = [p for p in peers if race_tot[p].get(race, 0.0) > 0]
            if not eligible:
                lost += sum(pool[f] for f in fields)
                continue
            for fld in fields:
                weights = [base[p].get(fld, 0.0) for p in eligible]
                if sum(weights) <= 0:
                    lost += pool[fld]
                    continue
                for p, share in zip(eligible, _apportion(pool[fld], weights)):
                    if share:
                        out[p][fld] = out[p].get(fld, 0.0) + share
                placed += pool[fld]
    print(f"absentee: {len(pools)} county-wide absentee counts spread over their counties' precincts "
          f"({placed:,.0f} candidate votes placed, {lost:,.0f} with nowhere to go)")


def _shape_votes(year, shape_keys):
    """{(county, precinct): {field: votes}} of the 2024 election on the 2024 precinct shapes, matched by county and precinct name, with
    the county-wide absentee counts spread over their counties' precincts (_spread_absentee)."""
    precincts = _year_data(year)[0]
    out = {key: dict(votes) for key, votes in precincts.items() if key in shape_keys}
    _spread_absentee(out, {key: votes for key, votes in precincts.items() if key not in shape_keys})
    return out


def _votes_on_shapes(year, shapes):
    """{(county, shape number): {field: votes}} of one election on a map's shapes. `shapes` lists the shapes as dicts with "county",
    "name" and "code" (the county's own precinct number) and, for the years whose RDH file has the statewide votes, those columns
    (_RDH_FIELDS). The 2024 results use the same precinct names as the RDH 2024 shapes. Every other year's names are matched by
    _match_precincts, and the absentee counts that belong to no precinct are spread over their counties' precincts."""
    precincts = _year_data(year)[0]
    if year == "2024":
        index = {(s["county"], s["name"]): i for i, s in enumerate(shapes)}
        return {(county, index[(county, name)]): votes for (county, name), votes in _shape_votes(year, set(index)).items()}
    shapes_by_county = {}
    for i, s in enumerate(shapes):
        shapes_by_county.setdefault(s["county"], []).append(
            (i, s["name"], s["code"], tuple(float(s.get(f) or 0) for f in _RDH_FIELDS.get(year, ()))))
    names_by_county = {}
    for (county, name), votes in precincts.items():
        names_by_county.setdefault(county, {})[name] = votes
    out, pools = {}, {}
    for county, names in names_by_county.items():
        matched, unmatched = _match_precincts(year, county, list(names), names, shapes_by_county.get(county, []))
        for name, i in matched.items():
            cell = out.setdefault((county, i), {})
            for field, v in names[name].items():
                cell[field] = cell.get(field, 0.0) + v
        for name in unmatched:
            pools[(county, name)] = names[name]
    print(f"{year}: {len(names_by_county)} counties' precincts matched to {len(shapes)} shapes; {len(pools)} county-wide absentee counts "
          f"and unmatched precincts: " + ", ".join(sorted({"%s %s" % (c, n) for (c, n) in pools if not re.search(r"abs", n, re.I)})))
    _spread_absentee(out, pools)
    return out


# ============================================================================
# The standard-format pieces
# ============================================================================
CHECK_CONTESTS = ("PRS", "USS", "GOV", "LTG", "SOS", "CNT", "TRS", "ATG", "SPI", "CNG", "SEN", "HSA", "HSB")
OFFICE_CONTEST = {"PRE": "PRS", "USS": "USS", "GOV": "GOV", "LTG": "LTG", "SOS": "SOS", "CON": "CNT", "TRE": "TRS", "ATG": "ATG",
                  "SPI": "SPI", "USH": "CNG", "SEN": "SEN"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "CON": "Constitution", "LBT": "Libertarian", "IND": "Independent", "OTH": "Other"}
FIPS_OF = {county: fips for fips, county in COUNTY_BY_FIPS.items()}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTY_BY_FIPS.values()}


def party3(p):
    return "OTH" if p == "OTHER" or p not in PARTY_FULL else p


def _canon_county(name):
    c = _clean(name)
    c = c[:-7] if c.endswith(" County") else c
    return _COUNTY_BY_LOWER.get(c.lower(), c)


def _contest_of(office, district):
    """(contest, two-digit district) of an office code and district of the old code ("12A" for the State House)."""
    if office == "HSE":
        m = re.fullmatch(r"(\d+)([AB])", district)
        return "HS" + m.group(2), "%02d" % int(m.group(1))
    return OFFICE_CONTEST[office], ("%02d" % int(district) if district else "")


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


def _unique(ids):
    """Make a list of unit ids unique: a repeated id gets a counter."""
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


def _read_shapes(year):
    """(GeoDataFrame in lon/lat with every row of the map, [shape dicts for _votes_on_shapes], [unit ids])."""
    if year == "2026":
        gdf = gpd.read_file(ZIP_PATH).to_crs("EPSG:4326").reset_index(drop=True)
        props = gdf.drop(columns="geometry").to_dict("records")
        shapes = [{"county": _canon_county(p["COUNTY"]), "name": str(p["PCNCT_NME"]).strip(), "code": str(p["CNTY_PR_ID"])} for p in props]
        ids = [str(p["STATE_PR_ID"]) for p in props]
    elif year == "2024":
        gdf = gpd.read_file("zip://%s!%s/%s.shp" % (RDH_2024_ZIP, ALL_FOLDER, ALL_FOLDER)).to_crs("EPSG:4326").reset_index(drop=True)
        props = gdf.drop(columns="geometry").to_dict("records")
        shapes = [{"county": COUNTY_BY_FIPS[str(p["COUNTYFP"])[-3:]], "name": str(p["Precinct"]).strip(), "code": ""} for p in props]
        ids = [str(p["UNIQUE_ID"]) for p in props]
    elif year == "2022":
        gdf = gpd.read_file(MAP_2022).reset_index(drop=True)
        if gdf.crs is None:
            gdf = gdf.set_crs("EPSG:4326")
        gdf = gdf.to_crs("EPSG:4326")
        props = gdf.drop(columns="geometry").to_dict("records")
        shapes = [{"county": _canon_county(p["COUNTY"]), "name": str(p["PRECINCT_2022"]).strip(), "code": ""} for p in props]
        ids = ["%s %s" % (s["county"], s["name"]) for s in shapes]
    else:
        gdf = gpd.read_file("zip://" + SHAPE_ZIPS[year]).to_crs("EPSG:4326").reset_index(drop=True)
        props = gdf.drop(columns="geometry").to_dict("records")
        shapes = [dict({"county": COUNTY_BY_FIPS[str(p["COUNTYFP"])[-3:]], "name": str(p["NAME"]), "code": str(p["VTDST"])},
                       **{f: p.get(f) for f in _RDH_FIELDS[year]}) for p in props]
        ids = [str(p["UNIQUE_ID"]) if "UNIQUE_ID" in p else "%s-%s" % (s["county"], s["name"]) for p, s in zip(props, shapes)]
    return gdf, shapes, list(_unique(ids))


def read_year(year):
    """(shapes lon/lat, votes long frame, candidate frame, reference county totals) of one election."""
    t0 = time.time()
    precincts, cands = _year_data(year)[:2]
    reg = Registry()
    cid_of = {}
    order = lambda c: (c[1] == "Write-ins", c[2] != "DEM", c[2] != "REP", c[1])
    for (office, district), lst in sorted(cands.items()):
        contest, dist = _contest_of(office, district)
        for fld, name, party in sorted(lst, key=order):
            cid_of[fld] = (contest, dist, reg.cid(contest, dist, name, party))
    gdf, shapes, ids = _read_shapes(year)
    out = _votes_on_shapes(year, shapes)   # {(county, shape row): {field: votes}}
    valid = np.array([g is not None and not g.is_empty for g in gdf.geometry.values])
    rows, placed, lost = [], 0.0, 0.0
    for (county, i), votes in out.items():
        for fld, v in votes.items():
            if v and valid[i]:
                contest, dist, cid = cid_of[fld]
                rows.append((ids[i], contest, dist, cid, v))
                placed += v
            else:
                lost += v
    votes = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
    votes = votes.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    ref_rows = [(_canon_county(k[0]), cid_of[f][0], cid_of[f][2], v) for k, vs in precincts.items() for f, v in vs.items()]
    ref = pd.DataFrame(ref_rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()
    names = [s["name"] for s in shapes]
    counties = [s["county"] for s in shapes]
    frame = gpd.GeoDataFrame({"prec_id": ids, "prec_name": names, "county": counties,
                              "countyfp": ["16" + FIPS_OF.get(c, "") if c in FIPS_OF else "" for c in counties], "totreg": 0.0},
                             geometry=list(gdf.geometry.values), crs="EPSG:4326")
    frame = frame[valid].reset_index(drop=True)
    say(f"{year}: {len(precincts):,} results precincts, {len(frame):,} shapes; {placed:,.0f} votes placed, {lost:,.0f} not placed "
        f"(all races) in {time.time() - t0:.0f}s")
    return frame, votes, reg.frame(), ref


# ============================================================================
# Writing
# ============================================================================
def write_shapes(shapes_ll, folder):
    shapes_ll = shapes_ll.copy()
    shapes_ll["geometry"] = [_only_polygons(g) for g in shapes_ll.geometry.values]
    path = os.path.join(folder, "precincts.shp")
    shapes_ll[["prec_id", "prec_name", "county", "countyfp", "totreg", "geometry"]].to_file(path, driver="ESRI Shapefile", encoding="utf-8")
    say(f"  wrote {path} ({len(shapes_ll):,} precincts)")


def load_base_shapes():
    path = os.path.join(OUT_DIR, "2026", "precincts.shp")
    if not os.path.exists(path):
        raise SystemExit("the 2026 precinct map is not there yet: run `python IdahoData.py 2026` first (older years are allocated onto it)")
    return gpd.read_file(path)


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
    shapes, native, cands, ref = read_year(year)
    common.fd_contest_totals(native, "reported", ("PRS", "USS", "GOV"))
    totals = native.groupby(["contest", "district", "cid"], as_index=False)["votes"].sum()
    cands = cands.merge(totals, on=["contest", "district", "cid"], how="left").fillna({"votes": 0})
    cands["votes"] = cands["votes"].round().astype(int)
    cands = cands.sort_values(["contest", "district", "cid"]).reset_index(drop=True)
    cands.to_csv(os.path.join(folder, "candidates.csv"), index=False,
                 header=["Contest", "District", "Candidate ID", "Candidate", "Party", "Incumbent", "Votes"])

    write_shapes(shapes, folder)
    county_of = dict(zip(shapes["prec_id"], shapes["county"]))
    layers = {"precincts": common.fd_write_county_csvs(native, "Precinct ID", county_of, cands, folder, "precincts", counties)}

    p26_ll = shapes.reset_index(drop=True) if year == "2026" else load_base_shapes()
    ids26 = p26_ll["prec_id"].astype(str).to_numpy()
    geoids, bg_county, b_geoms, drop = bg
    shapes_m = shapes.reset_index(drop=True).to_crs(EQUAL_AREA_CRS)
    src_ids = shapes_m["prec_id"].to_numpy()
    votes = native
    if counties:   # only the chosen counties' precincts need moving (the overlay is the slow part)
        pick = shapes_m["county"].isin(counties).to_numpy()
        shapes_m, src_ids = shapes_m[pick], src_ids[pick]
        votes = votes[votes["unit"].isin(set(src_ids))]
    src_geoms = [_only_polygons(g) for g in shapes_m.geometry.make_valid().values]
    if year == "2026":
        m26 = votes   # the 2026 map is the app's precinct layer
    else:
        p26_geoms = [_only_polygons(g) for g in p26_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values]
        ov = common.fd_overlay_transfer(src_geoms, p26_geoms, f"{year} precincts -> 2026 precincts", points)
        alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
        alloc["unit"] = ids26[alloc["target"].to_numpy()]
        m26 = alloc[VOTE_COLS]
    ov = common.fd_overlay_transfer(src_geoms, b_geoms, f"{year} precincts -> block groups", points)
    keep = ~drop[ov["tid"]]
    ov = {k: v[keep] for k, v in ov.items()}
    alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
    alloc["unit"] = geoids[alloc["target"].to_numpy()]
    b = alloc[VOTE_COLS]
    common.fd_contest_totals(m26, "on 2026 precincts", ("PRS", "USS", "GOV"))
    layers["map2026"] = common.fd_write_county_csvs(m26, "Precinct ID", dict(zip(ids26, p26_ll["county"])), cands, folder, "precincts_2026map", counties)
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
        raise SystemExit(f"unknown year(s) {unknown}; choose from {list(YEARS)}")
    years = [y for y in YEARS if y in argv] or list(YEARS)
    t0 = time.time()
    os.makedirs(OUT_DIR, exist_ok=True)
    common.fd_ensure_blocks(os.path.basename(BG_ZIP_PATH).split("_")[2], BG_ZIP_PATH, BLOCK20_ZIP, BLOCK_VAP20_CSV)
    points = common.fd_dasymetric_points(BLOCK20_ZIP, BLOCK_VAP20_CSV, EQUAL_AREA_CRS)
    bg = load_bg_shapes()
    for year in years:
        build_year(year, bg, points, counties or None)
    common.fd_write_report(OUT_DIR, list(YEARS), "Idaho")
    common.fd_ensure_demographics("IdahoMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
