"""SouthCarolinaData: turns South Carolina's raw election files into Civitas's one standard format (the same one as CaliforniaData).
Run it by itself whenever the raw files change (it is not part of the build):

    python SouthCarolinaData.py                      every year
    python SouthCarolinaData.py 2026 2024            only those years (2026 first if the 2026 map has never been written)
    python SouthCarolinaData.py --county=Richland --county="Horry"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/South Carolina/<year>/   one <County>_detailxml.zip (the results site's "Detail XML" report: every
                                                         contest by precinct and vote type; 2022 Clarendon is a Detail TXT zip) and one
                                                         <County>_precinct_map.json (the site's map file: Google encoded polylines, one
                                                         entry per precinct polygon) for each of the 46 counties. 2016's shapes are
                                                         VEST's sc_2016.zip instead.
Writes  Election Info/Formatted Data/South Carolina/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id (county FIPS|name),
                                                     prec_name, county, countyfp, totreg (registered voters from the results file)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2026map.csv           the same votes moved onto the 2026 precincts, the app's precinct layer
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS, USS, GOV (the governor's ticket), SOS, TRS (treasurer), ATG, CMP (comptroller general), SPI (superintendent of education),
AGR (commissioner of agriculture), CNG (U.S. House), SEN (State Senate), HSE (State House); district is two digits. Candidate ID =
contest + party code + number (CNGDEM01); only unique together with contest and district. A candidate on two parties' lines (a
Democrat also on the Working Families line) is one candidate with all the lines' votes, in the Democratic party.

Notes carried over from the old south_carolina.py:
  * The votes of every vote type (election day, early, absentee, ...) are added together.
  * The "Failsafe", "Provisional", "Absentee", "Emergency" lines are not precincts. 2016 and 2018 report roughly a quarter of their votes
    that way, so those lines are spread over the county's precincts in proportion to each precinct's own votes (candidate by candidate);
    for the other years the lines have no shape and their votes are left out (the check against the results file shows them).
  * A map and a results file spell a precinct differently now and then: names are matched ignoring case and extra spaces, plus the
    aliases in NAME_ALIASES; a precinct with votes whose year's map has no shape borrows it from another year's map of the county.
Votes are moved between maps the way the app always did: in proportion to the voting-age population living in each overlap."""
import csv
import gzip
import io
import json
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
from shapely.geometry import Polygon
from shapely.ops import unary_union

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "South Carolina")
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "South Carolina")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "South Carolina")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_45_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_45_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "sc_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ("450539901000", "450139901000", "450299901000", "450199901000", "450439901000", "450519901000")   # offshore water-only block groups
BASE_YEAR = "2026"
YEARS = ["2026", "2024", "2022", "2020", "2018", "2016"]
SHAPE_FILES = {"2016": os.path.join(RAW_DIR, "2016", "sc_2016.zip")}   # VEST, "2016 Precinct-Level Election Results" (Harvard Dataverse)
TEXT_COUNTIES = {"2022": ("Clarendon",)}   # counties whose results file is the Detail TXT report instead of the Detail XML
ABSENTEE_PRORATA_YEARS = ("2016", "2018")
COUNTIES = {"Abbeville": "001", "Aiken": "003", "Allendale": "005", "Anderson": "007", "Bamberg": "009", "Barnwell": "011",
            "Beaufort": "013", "Berkeley": "015", "Calhoun": "017", "Charleston": "019", "Cherokee": "021", "Chester": "023",
            "Chesterfield": "025", "Clarendon": "027", "Colleton": "029", "Darlington": "031", "Dillon": "033", "Dorchester": "035",
            "Edgefield": "037", "Fairfield": "039", "Florence": "041", "Georgetown": "043", "Greenville": "045", "Greenwood": "047",
            "Hampton": "049", "Horry": "051", "Jasper": "053", "Kershaw": "055", "Lancaster": "057", "Laurens": "059", "Lee": "061",
            "Lexington": "063", "McCormick": "065", "Marion": "067", "Marlboro": "069", "Newberry": "071", "Oconee": "073",
            "Orangeburg": "075", "Pickens": "077", "Richland": "079", "Saluda": "081", "Spartanburg": "083", "Sumter": "085",
            "Union": "087", "Williamsburg": "089", "York": "091"}
NON_PRECINCT_LINES = ("Failsafe", "Provisional", "Failsafe Provisional", "Failsafe Provision", "Failsafe Provisioal",
                      "Absentee", "Emergency", "Failsafe / Provisional 1", "Failsafe Pr", "Failsafe Prov 1", "Failsafe Provisonal", "Failsafe/Provisional",
                      *["%s %d" % (w, i) for w in ("Absentee", "Emergency", "Failsafe", "Provisional") for i in (1, 2, 3, 4)])
_NON_PRECINCT_RE = re.compile(r"^(absentee|emergency|failsafe|provisional)\b")


def _is_non_precinct(key):
    """True for a results line that is a kind of ballot, not a precinct: one of NON_PRECINCT_LINES, or any other line that starts with
    Absentee, Emergency, Failsafe or Provisional (Florence 2018's "Absentee 5", Greenwood 2018's "Absentee - B" and the like, which the
    list missed: their votes were left out, 735 in Florence and 1,229 in Greenwood). `key` is a name as _name_key makes it."""
    return bool(_NON_PRECINCT_RE.match(key))   # (this covers every line of NON_PRECINCT_LINES too)


common.FD_LAYER_NAMES["map2026"] = "2026 Map"


def say(msg):
    print(msg, flush=True)


def _county_paths(county, year):
    """(results file, precinct map json) of a county, in that year's raw folder."""
    ext = "_detailtxt.zip" if county in TEXT_COUNTIES.get(year, ()) else "_detailxml.zip"
    return (os.path.join(RAW_DIR, year, county + ext),
            SHAPE_FILES.get(year) or os.path.join(RAW_DIR, year, county + "_precinct_map.json"))


# ---- code carried over from the old south_carolina.py: map files, Detail TXT, name matching, absentee lines ----
def _decode_polyline(s):
    """Google encoded polyline -> [(lon, lat)] (the map files of the results site use precision 5)."""
    i, lat, lng, pts = 0, 0, 0, []
    while i < len(s):
        for k in (0, 1):
            result, shift = 0, 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                result |= (b & 31) << shift
                shift += 5
                if b < 32:
                    break
            d = ~(result >> 1) if result & 1 else result >> 1
            if k == 0:
                lat += d
            else:
                lng += d
        pts.append((lng / 1e5, lat / 1e5))
    return pts


_SHAPEFILES = {}


def _vest_shapes(county, year):
    """{precinct name: shapely geometry (lon/lat)} of one county from the year's shapefile (SHAPE_FILES). Read once per run; a
    precinct drawn in several polygons is merged into one shape."""
    if year not in _SHAPEFILES:
        gdf = gpd.read_file("zip://" + SHAPE_FILES[year]).to_crs("EPSG:4326")
        gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty]
        by_county = {}
        for cname, pname, geom in zip(gdf["COUNTYNAME"], gdf["NAME"], gdf.geometry.values):
            by_county.setdefault(cname.strip(), {}).setdefault(pname.strip(), []).append(shapely.make_valid(geom))
        _SHAPEFILES[year] = by_county
    return {name: shapely.make_valid(unary_union(geoms)) if len(geoms) > 1 else geoms[0]
            for name, geoms in _SHAPEFILES[year].get(county, {}).items()}


def _load_precinct_shapes(county, year=BASE_YEAR):
    """{precinct name: shapely geometry (lon/lat)} from the county's map file. A precinct drawn in several pieces has several
    entries with the same name (Charleston 3 and 4): they are merged into one shape.
    A year in SHAPE_FILES takes its shapes from that shapefile instead (see _vest_shapes)."""
    if year in SHAPE_FILES:
        return _vest_shapes(county, year)
    map_path = _county_paths(county, year)[1]
    with open(map_path, "rb") as f:
        raw = f.read()
    if raw[:2] == b"\x1f\x8b":   # the site serves its map files gzip-compressed even when the request does not ask for it
        import gzip
        raw = gzip.decompress(raw)
    entries = json.loads(raw.decode("utf-8"))
    if isinstance(entries, dict):
        entries = list(entries.values())
    parts = {}
    for e in entries:
        pts = _decode_polyline(e["GCords"])
        if len(pts) >= 4:
            parts.setdefault(e["Name"].strip(), []).append(Polygon(pts))
    return {name: shapely.make_valid(unary_union([shapely.make_valid(p) for p in polys])) for name, polys in parts.items()}


def _read_detail_txt(path):
    """A Detail TXT report: ({precinct: registered voters}, [(contest title, [(party, name)], {precinct: [votes of each choice]})]).
    Each contest is one table: its choices side by side, every choice with one column per vote type and then its "Choice Total"."""
    with zipfile.ZipFile(path) as z:
        lines = z.read(z.namelist()[0]).decode("utf-8", "replace").split("\n")
    reg, out, title, i = {}, [], None, 0
    while i < len(lines):
        line = lines[i].strip()
        if "(Vote For" in line:
            title = re.sub(r"\s*\(Vote For \d+\)\s*$", "", line)
        elif line and title and i + 1 < len(lines) and lines[i + 1].startswith("County"):
            choices = []
            for part in re.split(r"\s{2,}", line):
                m = re.match(r"^([A-Z]{3}) (.+)$", part.strip())
                choices.append((m.group(1), m.group(2)) if m else ("NON", part.strip()))
            head = re.split(r"\s{2,}", lines[i + 1].strip())
            k = head.index("Choice Total") - 2   # vote-type columns before each choice's total
            rows, j = {}, i + 2
            while j < len(lines) and not lines[j].startswith("Totals"):
                ln = lines[j].rstrip().ljust(30)
                if ln.strip():
                    nums = [float(x) for x in ln[30:].split()]
                    name = ln[:30].strip()
                    reg[name] = nums[0]
                    rows[name] = [nums[1 + c * (k + 1) + k] for c in range(len(choices))]
                j += 1
            out.append((title, choices, rows))
            i = j
        i += 1
    return reg, out


def _spread_county_lines(votes):
    """{precinct: {field: votes}} with the lines of NON_PRECINCT_LINES (absentee, emergency, failsafe, provisional) removed and their votes
    added to the real precincts: field by field, every precinct gets its share of the lines' votes in proportion to its own votes in that
    field. A field with no precinct votes at all keeps nothing (there is nobody to give it to)."""
    extra, base, out = {}, {}, {}
    for name, d in votes.items():
        if _is_non_precinct(_name_key(name)):
            for field, v in d.items():
                extra[field] = extra.get(field, 0.0) + v
        else:
            out[name] = dict(d)
            for field, v in d.items():
                base[field] = base.get(field, 0.0) + v
    for d in out.values():
        for field, v in d.items():
            if base.get(field):
                d[field] = v * (1.0 + extra.get(field, 0.0) / base[field])
    return out


# Precinct names the results file misspells (compared as _name_key does): (year, county) -> {results name: map name}.
# 2016: the results file and the VEST shapefile spell some precincts differently (SC's "Florence No. 1" is VEST's "Florence Ward 1"): results name -> shape name.
NAME_ALIASES = {
    ("2020", "Jasper"): {"oakatie": "okatie"},
    ("2016", 'Abbeville'): {'donalds': "donald's"},
    ("2016", 'Anderson'): {'fork no.1': 'fork no 1', 'fork no.2': 'fork no 2'},
    ("2016", 'Bamberg'): {'hightowers mill': "hightower's mill"},
    ("2016", 'Beaufort'): {'saint helena 1a': 'st. helena 1a', 'saint helena 1b': 'st. helena 1b', 'saint helena 1c': 'st. helena 1c', 'saint helena 2a': 'st. helena 2a', 'saint helena 2b': 'st. helena 2b', 'saint helena 2c': 'st. helena 2c'},
    ("2016", 'Berkeley'): {'carnes cross road 1': 'carnes cross roads 1', 'carnes cross road 2': 'carnes cross roads 2'},
    ("2016", 'Chesterfield'): {'angelus-cararrh': 'angelus-catarrh', 'mt. groghan': 'mt. croghan'},
    ("2016", 'Clarendon'): {'sardina-gable': 'sardinia-gable', 'wilson foreston': 'wilson-foreston'},
    ("2016", 'Colleton'): {'wolf creek': 'wolfe creek'},
    ("2016", 'Edgefield'): {'edgefield no.1': 'edgefield no. 1', 'edgefield no.2': 'edgefield no. 2', 'johnston no.1': 'johnston no. 1', 'johnston no.2': 'johnston no. 2', 'merriweather no.1': 'merriweather no. 1', 'merriweather no.2': 'merriweather no. 2', 'trenton no.1': 'trenton no. 1', 'trenton no.2': 'trenton no. 2'},
    ("2016", 'Fairfield'): {'dutchmans creek': 'dutchman creek', 'gladde3n grove': 'gladden grove', 'woodard': 'woodward'},
    ("2016", 'Florence'): {'coles cr roads': 'coles crossroads', 'florence no. 1': 'florence ward 1', 'florence no. 10': 'florence ward 10', 'florence no. 11': 'florence ward 11', 'florence no. 12': 'florence ward 12', 'florence no. 14': 'florence ward 14', 'florence no. 15': 'florence ward 15', 'florence no. 2': 'florence ward 2', 'florence no. 3': 'florence ward 3', 'florence no. 4': 'florence ward 4', 'florence no. 5': 'florence ward 5', 'florence no. 6': 'florence ward 6', 'florence no. 7': 'florence ward 7', 'florence no. 8': 'florence ward 8', 'florence no. 9': 'florence ward 9', 'south florence no. 1': 'south florence 1', 'south florence no. 2': 'south florence 2', 'timmonsville no. 1': 'timmonsville 1', 'timmonsville no. 2': 'timmonsville 2', 'west florence no. 1': 'west florence 1', 'west florence no. 2': 'west florence 2'},
    ("2016", 'Georgetown'): {"murrell's inlet no. 1": 'murrells inlet no. 1', "murrell's inlet no. 2": 'murrells inlet no. 2', "murrell's inlet no. 3": 'murrells inlet no. 3', "murrell's inlet no. 4": 'murrells inlet no. 4', "pawley's island no. 1": 'pawleys island no. 1', "pawley's island no. 2": 'pawleys island no. 2', "pawley's island no. 3": 'pawleys island no. 3', "pawley's island no. 4": 'pawleys island no. 4', "pawley's island no. 5": 'pawleys island no. 5', 'penny royal': 'pennyroyal', 'spring gully': 'spring gulley'},
    ("2016", 'Hampton'): {'crocket-miley': 'crocketville-miley', 'hampton courthouse no.1': 'hampton no. 1', 'hampton courthouse no.2': 'hampton no. 2'},
    ("2016", 'Horry'): {'cresent': 'crescent', 'dogbluff': 'dog bluff', 'gallivants ferry': 'galivants ferry', 'jerigans crossroads': 'jernigans x roads', 'nixons xroads #1': 'nixons x roads #1', 'nixons xroads #2': 'nixons x roads #2', 'nixons xroads #3': 'nixons x roads #3'},
    ("2016", 'Jasper'): {'oakatie': 'okatie'},
    ("2016", 'Kershaw'): {'camden no. 2 & 3': 'camden no. 2', "rabon's x roads": "rabon's crossroads", 'whites gardens': "white's gardens"},
    ("2016", 'Lancaster'): {"gooch's cross roads": "gooch's cross road"},
    ("2016", 'Laurens'): {'barksdale-narine': 'barksdale-narnie'},
    ("2016", 'Lexington'): {'barr road #1': 'barr road 1', 'barr road #2': 'barr road 2', 'cayce ward 2-a': 'cayce 2a', 'cayce ward no.1': 'cayce no. 1', 'cayce ward no.2': 'cayce no. 2', 'cayce ward no.3': 'cayce no. 3', 'congaree #1': 'congaree 1', 'congaree #2': 'congaree 2', 'edmund #1': 'edmund 1', 'edmund #2': 'edmund 2', 'gaston #1': 'gaston 1', 'gaston #2': 'gaston 2', 'lake murray #1': 'lake murray 1', 'lake murray #2': 'lake murray 2', 'lexington #3': 'lexington no. 3', 'lexington #4': 'lexington no. 4', 'mt hebron': 'mt. hebron', 'park road #1': 'park road 1', 'park road #2': 'park road 2', 'pelion #1': 'pelion 1', 'pelion #2': 'pelion 2', 'pineridge #1': 'pine ridge 1', 'pineridge #2': 'pine ridge 2', 'red bank south #1': 'red bank south 1', 'redbank south #2': 'red bank south 2', 'st davids': 'st. davids', 'swansea #1': 'swansea 1', 'swansea #2': 'swansea 2', 'w columbia no 1': 'west columbia no. 1', 'w columbia no 2': 'west columbia no. 2', 'w columbia no 3': 'west columbia no. 3', 'w columbia no 4': 'west columbia no. 4'},
    ("2016", 'Newberry'): {'consolidated #5': 'consolidated number 5', 'kinards jalapa': 'kinards-jalapa', 'mt. betherl garmany': 'mt. bethel-garmany', 'newberry wd 1': 'newberry ward 1', 'newberry wd 2': 'newberry ward 2', 'newberry wd 3': 'newberry ward 3', 'newberry wd 4': 'newberry ward 4', 'newberry wd 5': 'newberry ward 5', 'newberry wd 6': 'newberry ward 6', 'ponaria': 'pomaria', 'st phillips jolly st.': 'st. phillips-jolly street'},
    ("2016", 'Orangeburg'): {'ornageburg wd 7': 'orangeburg wd 7'},
    ("2016", 'Pickens'): {'lenhart': 'lenhardt', 'mcallister': 'mcalister'},
    ("2016", 'Saluda'): {'higgins-zoar': 'higgins/zoar', 'ridge spring - monetta': 'ridge spring/monetta'},
    ("2016", 'Spartanburg'): {'dayton fire station': 'drayton fire station'},
    ("2016", 'Sumter'): {'bunrs-downs': 'burns-downs', 'green swamp': 'green swamp 1', 'st.john': 'st. john'},
    ("2016", 'Union'): {'putman': 'putnam'},
    ("2016", 'Williamsburg'): {'kingstree no.1': 'kingstree no. 1', 'kingstree no.2': 'kingstree no. 2', 'kingstree no.3': 'kingstree no. 3', 'kingstree no.4': 'kingstree no. 4'},
}


def _name_key(name):
    """A precinct name as compared between a map file and a results file: case and runs of spaces do not matter."""
    return re.sub(r"\s+", " ", name).strip().casefold()


def _borrowed_shapes(county, year, wanted):
    """{name key: (name, shape, year)} for the precinct names in `wanted` (keys), taken from the same county's map of the nearest
    other election year that has them."""
    found = {}
    for other in sorted(YEARS, key=lambda y: abs(int(y) - int(year))):
        if other == year or not (wanted - set(found)):
            continue
        try:
            others = _load_precinct_shapes(county, other)
        except OSError:
            continue
        for name, geom in others.items():
            k = _name_key(name)
            if k in wanted and k not in found:
                found[k] = (name, geom, other)
    return found



# ============================================================================
# Reading a year
# ============================================================================
CHECK_CONTESTS = ("PRS", "USS", "GOV", "SOS", "TRS", "ATG", "CMP", "SPI", "AGR", "CNG", "SEN", "HSE")
STATEWIDE = {"President and Vice President": "PRS", "U.S. Senate": "USS", "Governor and Lieutenant Governor": "GOV",
             "Secretary of State": "SOS", "State Treasurer": "TRS", "Attorney General": "ATG", "Comptroller General": "CMP",
             "State Superintendent of Education": "SPI", "Commissioner of Agriculture": "AGR"}
_CONTEST_RE = re.compile(r"^(U\.S\. House of Representatives|State Senate|State House of Representatives), District (\d+)$")
_CONTEST_CODES = {"U.S. House of Representatives": "CNG", "State Senate": "SEN", "State House of Representatives": "HSE"}
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LIB": "Libertarian", "UNC": "United Citizens", "ALN": "Alliance",
              "WRK": "Workers", "WFM": "Working Families", "AMR": "American", "CON": "Constitution", "GRN": "Green", "IND": "Independent",
              "LAB": "Labor", "OTH": "Other"}
_PARTY_ALIAS = {"WF": "WFM", "WFW": "WFM", "AMC": "AMR", "AME": "AMR", "NON": "OTH", "": "OTH"}


def party3(p):
    p = _PARTY_ALIAS.get(p, p)
    return p if p in PARTY_FULL else "OTH"


def _contest_of(text):
    """(contest, two-digit district) of a contest's text (spaces collapsed), or None for a contest the app does not show."""
    code = STATEWIDE.get(text)
    if code:
        return code, ""
    m = _CONTEST_RE.match(text)
    if m:
        return _CONTEST_CODES[m.group(1)], "%02d" % int(m.group(2))
    return None


def _candidate_name(raw):
    name = re.sub(r"\s+", " ", raw).strip()
    if re.fullmatch(r"(?i)write[- ]?in", name):
        return "Write-ins"
    return re.sub(r"\s*/\s*", " / ", name)   # a ticket is "Governor / Lieutenant Governor"


def _load_county_results(county, year, parties):
    """(registered voters by precinct, {precinct: {(contest, district, name): votes}}) of one county from its Detail XML (or TXT) report,
    every vote type added. `parties` collects {(contest, district, name): [party codes seen]}."""
    xml_path = _county_paths(county, year)[0]
    votes, reg = {}, {}

    def add(precinct, key, v):
        d = votes.setdefault(precinct, {})
        d[key] = d.get(key, 0.0) + v

    if county in TEXT_COUNTIES.get(year, ()):
        reg, contests = _read_detail_txt(xml_path)
        for title, choices, rows in contests:
            c = _contest_of(re.sub(r"\s+", " ", title).strip())
            if c is None:
                continue
            for ci, (party, name) in enumerate(choices):
                key = (c[0], c[1], _candidate_name(name))
                parties.setdefault(key, [])
                if party not in parties[key]:
                    parties[key].append(party)
                for precinct, vals in rows.items():
                    add(precinct, key, vals[ci])
        return reg, votes
    with zipfile.ZipFile(xml_path) as z:
        root = ET.fromstring(z.read("detail.xml"))
    for p in root.findall("./VoterTurnout/Precincts/Precinct"):
        reg[p.get("name").strip()] = float(p.get("totalVoters") or 0)
    for contest in root.findall("Contest"):
        c = _contest_of(re.sub(r"\s+", " ", contest.get("text") or "").strip())
        if c is None:
            continue
        for choice in contest.findall("Choice"):
            party = (choice.get("party") or "").strip().upper()
            name = _candidate_name(re.sub(r"^[A-Z]{3}\s+", "", re.sub(r"\s+", " ", choice.get("text") or "").strip()))
            key = (c[0], c[1], name)
            parties.setdefault(key, [])
            if party not in parties[key]:
                parties[key].append(party)
            for vt in choice.findall("VoteType"):
                for p in vt.findall("Precinct"):
                    add(p.get("name").strip(), key, float(p.get("votes") or 0))
    return reg, votes


class Registry:
    """Hands out the candidate ids (CNGDEM01) and keeps the candidate table."""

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


def _pick_party(seen, name):
    """The party of a candidate who may have run on several lines: Democratic first (the old build counted every line of such a
    candidate for the Democrat), then Republican, else the first line."""
    if name == "Write-ins":
        return "OTH"
    seen = [_PARTY_ALIAS.get(p, p) for p in seen]
    return "DEM" if "DEM" in seen else "REP" if "REP" in seen else seen[0]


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


def read_year(year):
    """(shapes lon/lat, votes long frame, candidate frame, reference county totals) of one election, all 46 counties."""
    t0 = time.time()
    parties, units, ref_raw = {}, [], []   # units: (county, precinct name, geometry, registered, {key: votes})
    for county in COUNTIES:
        shapes = _load_precinct_shapes(county, year)
        reg, votes = _load_county_results(county, year, parties)
        reg = {_name_key(n): v for n, v in reg.items()}
        votes = {_name_key(n): v for n, v in votes.items()}
        alias = NAME_ALIASES.get((year, county), {})
        reg = {alias.get(n, n): v for n, v in reg.items()}
        votes = {alias.get(n, n): v for n, v in votes.items()}
        for d in votes.values():   # the county's own totals (every line, precincts or not): what the check compares with
            for key, v in d.items():
                ref_raw.append((county, key, v))
        if year in ABSENTEE_PRORATA_YEARS:
            votes = _spread_county_lines(votes)
        shape_keys = {_name_key(n) for n in shapes}
        wanted = {n for n, v in votes.items() if n not in shape_keys and not _is_non_precinct(n) and sum(v.values()) > 0}
        if wanted:   # a precinct with votes whose map has no shape borrows it from the county's map of another year
            borrowed = _borrowed_shapes(county, year, wanted)
            for k, (name, geom, other) in borrowed.items():
                shapes[name] = geom
                shape_keys.add(k)
            if borrowed:
                say(f"  {year} {county}: no shape in this year's map, borrowed from another year's: "
                    + ", ".join(f"{name} ({other})" for name, _g, other in borrowed.values()))
        no_shape = sorted(n for n in votes if n not in shape_keys and not _is_non_precinct(n))
        no_votes = sorted(n for n in shapes if _name_key(n) not in votes)
        if no_shape:
            say(f"  {year} {county}: results with no precinct shape (left out): {', '.join(no_shape)}")
        if no_votes:
            say(f"  {year} {county}: precinct shapes with no results (zero votes): {', '.join(no_votes)}")
        for name in sorted(shapes):
            k = _name_key(name)
            units.append((county, name, shapes[name], reg.get(k, 0.0), votes.get(k, {})))
    reg_ids = Registry()
    cid_of = {}
    for key in sorted(parties, key=lambda k: (k[0], k[1], k[2] == "Write-ins", _pick_party(parties[k], k[2]) != "DEM",
                                              _pick_party(parties[k], k[2]) != "REP", k[2])):
        cid_of[key] = reg_ids.cid(key[0], key[1], key[2], _pick_party(parties[key], key[2]))
    ids = _unique(["45%s|%s" % (COUNTIES[u[0]], u[1]) for u in units])
    rows = []
    for uid, (county, name, geom, reg, votes) in zip(ids, units):
        for key, v in votes.items():
            if v:
                rows.append((uid, key[0], key[1], cid_of[key], v))
    votes = pd.DataFrame(rows, columns=["unit", "contest", "district", "cid", "votes"])
    votes = votes.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    ref = pd.DataFrame([(c, k[0], cid_of[k], v) for c, k, v in ref_raw], columns=["county", "contest", "cid", "votes"])
    ref = ref.groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()
    frame = gpd.GeoDataFrame({"prec_id": ids, "prec_name": [u[1] for u in units], "county": [u[0] for u in units],
                              "countyfp": ["45" + COUNTIES[u[0]] for u in units], "totreg": [u[3] for u in units]},
                             geometry=[u[2] for u in units], crs="EPSG:4326")
    say(f"{year}: {len(frame):,} precincts in {len(COUNTIES)} counties, {votes['votes'].sum():,.0f} votes read in {time.time() - t0:.0f}s")
    return frame, votes, reg_ids.frame(), ref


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
    path = os.path.join(OUT_DIR, BASE_YEAR, "precincts.shp")
    if not os.path.exists(path):
        raise SystemExit(f"the {BASE_YEAR} precinct map is not there yet: run `python SouthCarolinaData.py {BASE_YEAR}` first (older years are allocated onto it)")
    return gpd.read_file(path)


def load_bg_shapes():
    bg = gpd.read_file("zip://" + BG_ZIP_PATH).reset_index(drop=True)
    by_fp = {"45" + v: k for k, v in COUNTIES.items()}
    county = bg["COUNTYFP"].astype(str).map(lambda x: by_fp.get(x if len(x) == 5 else "45" + x[-3:]))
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

    base_ll = shapes.reset_index(drop=True) if year == BASE_YEAR else load_base_shapes()
    ids_base = base_ll["prec_id"].astype(str).to_numpy()
    geoids, bg_county, b_geoms, drop = bg
    shapes_m = shapes.reset_index(drop=True).to_crs(EQUAL_AREA_CRS)
    src_ids = shapes_m["prec_id"].to_numpy()
    votes = native
    if counties:   # only the chosen counties' precincts need moving (the overlay is the slow part)
        pick = shapes_m["county"].isin(counties).to_numpy()
        shapes_m, src_ids = shapes_m[pick], src_ids[pick]
        votes = votes[votes["unit"].isin(set(src_ids))]
    src_geoms = [_only_polygons(g) for g in shapes_m.geometry.make_valid().values]
    if year == BASE_YEAR:
        mb = votes   # the base map is the app's precinct layer
    else:
        base_geoms = [_only_polygons(g) for g in base_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values]
        ov = common.fd_overlay_transfer(src_geoms, base_geoms, f"{year} precincts -> {BASE_YEAR} precincts", points)
        alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
        alloc["unit"] = ids_base[alloc["target"].to_numpy()]
        mb = alloc[VOTE_COLS]
    ov = common.fd_overlay_transfer(src_geoms, b_geoms, f"{year} precincts -> block groups", points)
    keep = ~drop[ov["tid"]]
    ov = {k: v[keep] for k, v in ov.items()}
    alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
    alloc["unit"] = geoids[alloc["target"].to_numpy()]
    b = alloc[VOTE_COLS]
    common.fd_contest_totals(mb, f"on {BASE_YEAR} precincts", ("PRS", "USS", "GOV"))
    layers["map2026"] = common.fd_write_county_csvs(mb, "Precinct ID", dict(zip(ids_base, base_ll["county"])), cands, folder, "precincts_2026map", counties)
    common.fd_contest_totals(b, "on block groups", ("PRS", "USS", "GOV"))
    layers["blockgroups"] = common.fd_write_county_csvs(b, "GEOID", dict(zip(geoids, bg_county)), cands, folder, "blockgroups", counties)
    common.fd_validate(year, folder, layers, counties, ref, CHECK_CONTESTS)
    say(f"{year} done in {time.time() - t0:.0f}s")


def main(argv):
    by_lower = {name.lower(): name for name in COUNTIES}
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
    common.fd_write_report(OUT_DIR, YEARS, "South Carolina")
    common.fd_ensure_demographics("SouthCarolinaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
