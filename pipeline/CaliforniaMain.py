"""CaliforniaMain: everything specific to California for the Civitas build: file locations, Census sources, race definitions
and candidate lists, and the code that reads the formatted election data (written separately by CaliforniaData.py) and matches
it to the demographics. build_all.py is the state-independent shell that imports this module; a new state is a module like this
one that provides the same names.""" 
import csv
import glob
import hashlib
import io
import json
import math
import os
import re
import time
import urllib.request
import zipfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common
from civitas_common import *

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "California")
FORMATTED_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "California")   # written by CaliforniaData.py
ZIP_PATH = FORMATTED_DIR   # the build fingerprint's name for "where the election data is"
FORMATTED_VOTES = True
STATE_KEY = "CA"
STATE_KEY_BG = "CA-BG"
BUILD_BLOCK_GROUPS = True
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_06_bg.zip")
EQUAL_AREA_CRS = "EPSG:3310"
POP_STATE_FIPS = "06"

_DEC = "https://api.census.gov/data/%s/dec/%s"
_ACS = "https://api.census.gov/data/%s/acs/acs5"
POP_SOURCES = {
    "acs": {"csv": "ca_bg_pop_acs2024.csv", "url": _ACS % 2024, "var": "B01003_001E"},
    **{key: {"csv": f"ca_bg_{name}_{yr}.csv", "block_csv": f"ca_block_{name}_{yr}.csv", "url": _DEC % (yr, kind), "var": var}
       for key, name, yr, kind, var in (("2020", "pop", 2020, "pl", "P1_001N"), ("vap2020", "vap", 2020, "pl", "P3_001N"),
                                        ("2010", "pop", 2010, "sf1", "P001001"), ("2000", "pop", 2000, "sf1", "P001001"))},
}
POP_FIELDS = {"acs": "pop", "2020": "pop20", "2010": "pop10", "2000": "pop00",
              "vap_acs": "vap", "vap_2020": "vap20", "vap_acs22": "vap22", "vap_acs18": "vap18", "vap_acs16": "vap16",
              "cvap_acs": "cvap", "cvap_acs21": "cvap_20"}


VAP22_CSV, VAP22_URL = "ca_bg_vap_acs2022.csv", _ACS % 2022
VAP18_CSV, VAP18_URL = "ca_bg_vap_acs2018.csv", _ACS % 2018
VAP16_CSV, VAP16_URL = "ca_bg_vap_acs2016.csv", _ACS % 2016
VAP20_CSV, VAP20_URL, VAP20_VAR = "ca_bg_vap_2020.csv", _DEC % (2020, "pl"), "P3_001N"
VAP_ACS_CSV, VAP_ACS_URL = "ca_bg_vap_acs2024.csv", _ACS % 2024
BG10_PATH = os.path.join(DEMO_DIR, "tl_2010_06_bg10.zip")
BG10_URL = "https://www2.census.gov/geo/tiger/TIGER2010/BG/2010/tl_2010_06_bg10.zip"
_CVAP_ZIP = "CVAP_2020-2024_ACS_csv_files.zip"
_CVAP_ZIP21 = "CVAP_2017-2021_ACS_csv_files.zip"
CVAP_SOURCES = {
    "2024": {"csv": "ca_bg_cvap_2024.csv", "zip": _CVAP_ZIP,
             "url": "https://www2.census.gov/programs-surveys/decennial/rdo/datasets/2024/2024-cvap/" + _CVAP_ZIP},
    "2021": {"csv": "ca_bg_cvap_2021.csv", "zip": _CVAP_ZIP21,
             "url": "https://www2.census.gov/programs-surveys/decennial/rdo/datasets/2021/2021-cvap/" + _CVAP_ZIP21},
}
ETH_CSV, ETH_URL = "ca_bg_eth_acs2024.csv", _ACS % 2024
ETH_VARS = {"eth_white": "B03002_003E", "eth_black": "B03002_004E", "eth_hisp": "B03002_012E", "eth_asian": "B03002_006E",
            "eth_native": "B03002_005E", "eth_pacific": "B03002_007E"}
EDU_CSV, EDU_URL, EDU_TOTAL_VAR = "ca_bg_edu_acs2024.csv", _ACS % 2024, "B15003_001E"
EDU_GROUPS = {"edu_lths": list(range(2, 17)), "edu_hs": [17, 18], "edu_somecol": [19, 20, 21], "edu_bach": [22],
              "edu_grad": [23, 24, 25]}
EDU_FIELDS = ["edu_total", "edu_coll", "edu_noncoll"] + list(EDU_GROUPS)
AGE_CSV, AGE_URL, AGE_TOTAL_VAR = "ca_bg_age_acs2024.csv", _ACS % 2024, "B01001_001E"
_age = lambda *rows: [n + o for o in (0, 24) for n in rows]
AGE_GROUPS = {"age_u18": _age(3, 4, 5, 6), "age_18_29": _age(7, 8, 9, 10, 11), "age_30_44": _age(12, 13, 14),
              "age_45_64": _age(15, 16, 17, 18, 19), "age_65": _age(20, 21, 22, 23, 24, 25)}
AGE_MIDPOINTS = {3: 2.5, 4: 7.5, 5: 12.5, 6: 16, 7: 19, 8: 20.5, 9: 21.5, 10: 23.5, 11: 27.5, 12: 32.5, 13: 37.5, 14: 42.5,
                 15: 47.5, 16: 52.5, 17: 57.5, 18: 61, 19: 63.5, 20: 66, 21: 68.5, 22: 72.5, 23: 77.5, 24: 82.5, 25: 90}
AGE_FIELDS = ["age_total", "age_sum"] + list(AGE_GROUPS)
ORIGIN_CSV, ORIGIN_URL = "ca_tract_origin_acs2024.csv", _ACS % 2024
ORIGIN_VARS = {
    "orig_total": ["B05002_001E"], "orig_instate": ["B05002_003E"], "orig_outstate": ["B05002_004E"],
    "orig_foreign": ["B05002_013E"], "cit_total": ["B05001_001E"],
    "cit_yes": ["B05001_002E", "B05001_003E", "B05001_004E", "B05001_005E"],
}
ORIGIN_FIELDS = list(ORIGIN_VARS)
LANG_CSV, LANG_URL, LANG_TOTAL_VAR = "ca_bg_lang_acs2024.csv", _ACS % 2024, "B16004_001E"
_b16 = lambda *rows: [f"B16004_{n:03d}E" for n in rows]
LANG_GROUPS = {
    "eng_vw": _b16(3, 5, 10, 15, 20, 25, 27, 32, 37, 42, 47, 49, 54, 59, 64),
    "eng_lvw": _b16(6, 7, 8, 11, 12, 13, 16, 17, 18, 21, 22, 23, 28, 29, 30, 33, 34, 35,
                    38, 39, 40, 43, 44, 45, 50, 51, 52, 55, 56, 57, 60, 61, 62, 65, 66, 67),
    "lang_english": _b16(3, 25, 47), "lang_spanish": _b16(4, 26, 48), "lang_indo": _b16(9, 31, 53),
    "lang_asian": _b16(14, 36, 58), "lang_other": _b16(19, 41, 63),
}
LANG_FIELDS = ["lang_total"] + list(LANG_GROUPS)
INC_CSV, INC_URL, INC_TOTAL_VAR, INC_MED_VAR = "ca_bg_inc_acs2024.csv", _ACS % 2024, "B19001_001E", "B19013_001E"
INC_GROUPS = {"inc_lt30k": [2, 3, 4, 5, 6], "inc_30_50k": [7, 8, 9, 10], "inc_50_75k": [11, 12], "inc_75_100k": [13],
              "inc_100_200k": [14, 15, 16], "inc_gt200k": [17]}
INC_TOP_GROUPS = {"inc_lt50k": ["inc_lt30k", "inc_30_50k"], "inc_50_100k": ["inc_50_75k", "inc_75_100k"],
                  "inc_gt100k": ["inc_100_200k", "inc_gt200k"]}
INC_FIELDS = ["inc_total", "inc_med"] + list(INC_TOP_GROUPS) + list(INC_GROUPS)
# Housing (ACS 5-year): median home value (B25077, of owner-occupied homes), tenure (B25003), vacancy (B25002) and the year the
# structure was built (B25034, whose bands are turned into an average with YB_MIDS; "2020 or later" is 2020-2021 in the
# 2017-2021 release). hv_med is a median, so it is averaged over a unit's owner-occupied homes (own_occ) like income is.
HOUSING_CSV, HOUSING_URL = "ca_bg_housing_acs2024.csv", _ACS % 2024
HOUSING20_CSV, HOUSING20_URL = "ca_bg_housing_acs2021.csv", _ACS % 2021
YB_MIDS = [2022, 2015, 2005, 1995, 1985, 1975, 1965, 1955, 1945, 1930]
YB_MIDS20 = [2021] + YB_MIDS[1:]
HOUSING_FIELDS = ["hv_med", "own_occ", "rent_occ", "ten_total", "vac", "hu_total", "yb_sum", "yb_total"]
# The 2020 vintage of the demographic layers. The 2020 Census asked about race, Hispanic origin and age, so those come
# from it (PL 94-171 table P2, DHC table P12). It did not ask about education, income, language or where people were
# born, so those are the ACS 5-year ending in 2021 (2017-2021), the first one published on the 2020 block groups.
# Every one of these fields is stored next to its 2024 twin with a "_20" suffix (eth_white_20, edu_coll_20, ...).
ETH20_CSV, ETH20_URL = "ca_bg_eth_2020.csv", _DEC % (2020, "pl")
ETH20_VARS = {"eth_white": "P2_005N", "eth_black": "P2_006N", "eth_hisp": "P2_002N", "eth_asian": "P2_008N",
              "eth_native": "P2_007N", "eth_pacific": "P2_009N"}
AGE20_CSV, AGE20_URL, AGE20_TOTAL_VAR, AGE20_VAR_FMT = "ca_bg_age_dec2020.csv", _DEC % (2020, "dhc"), "P12_001N", "P12_{:03d}N"
EDU20_CSV, EDU20_URL = "ca_bg_edu_acs2021.csv", _ACS % 2021
ORIGIN20_CSV, ORIGIN20_URL = "ca_tract_origin_acs2021.csv", _ACS % 2021
LANG20_CSV, LANG20_URL = "ca_bg_lang_acs2021.csv", _ACS % 2021
INC20_CSV, INC20_URL = "ca_bg_inc_acs2021.csv", _ACS % 2021
DEMO20_FIELDS = [f + "_20" for f in list(ETH_VARS) + EDU_FIELDS + AGE_FIELDS + ORIGIN_FIELDS + LANG_FIELDS + INC_FIELDS + HOUSING_FIELDS]
OLD_BLOCK_SHAPES = {
    "2010": ("tl_2010_06_tabblock10.zip", "https://www2.census.gov/geo/tiger/TIGER2010/TABBLOCK/2010/tl_2010_06_tabblock10.zip"),
    "2000": ("tl_2010_06_tabblock00.zip", "https://www2.census.gov/geo/tiger/TIGER2010/TABBLOCK/2000/tl_2010_06_tabblock00.zip"),
    "2020": ("tl_2020_06_tabblock20.zip", "https://www2.census.gov/geo/tiger/TIGER2020/TABBLOCK20/tl_2020_06_tabblock20.zip"),
}

KEEP_WATER_BGS = ("060179900000", "060619900000")
DROP_BGS = ("060739901000", "060379903000", "060839900000", "060799900000", "060539900000",
            "060819901000", "060019900000", "060759902000", "060419901000", "060139900000")
COUNTY_GEOJSON_PATH = os.path.join(DEMO_DIR, "CACounty.geojson")
COUNTY_CSV_PATH = os.path.join(DEMO_DIR, "CACounty.csv")
COUNTY_TOLERANCE = 0.0005
# City boundaries: the Census TIGER/Line 2020 places file, incorporated cities and towns plus census-designated places.
CITIES_PATH = os.path.join(DEMO_DIR, "tl_2020_06_place.zip")
CITIES_CRS = "EPSG:3310"   # California Albers (meters): the CRS the city pieces are measured in
CITY_NOTE_HTML = ("<li>City borders are from the Census Bureau's 2020 TIGER/Line places file (incorporated cities and towns, plus unincorporated census-designated places trimmed so they never overlap a city), "
                  "simplified together so neighbouring cities share one line. They are drawn for reference only and do not "
                  "change any totals.</li>")


def load_city_shapes():
    return load_tiger_city_shapes(CITIES_PATH, CITIES_CRS)


PRESETS_DIR = os.path.join(CIVITAS_DIR, "Presets", "California")
PRESETS = [
    ("house-2027", os.path.join(PRESETS_DIR, "CAHouse2026.geojson"), "House of Representatives (2027-)"),
    ("house-2023", os.path.join(PRESETS_DIR, "ca_cong_adopted_2021.zip"), "House of Representatives (2023-2026)"),
    ("house-2013", os.path.join(PRESETS_DIR, "ca_cong_2012_to_2021.zip"), "House of Representatives (2013-2022)"),
    ("house-2003", os.path.join(PRESETS_DIR, "CA_CD_2002_2010.zip"), "House of Representatives (2003-2012)"),
    ("senate-2023", os.path.join(PRESETS_DIR, "ca_sldu_adopted_2021.zip"), "State Senate (2023-)"),
    ("senate-2013", os.path.join(PRESETS_DIR, "ca_sldu_2012_to_2021.zip"), "State Senate (2013-2022)"),
    ("senate-2003", os.path.join(PRESETS_DIR, "tl_2010_06_sldu10.zip"), "State Senate (2003-2012)"),
    ("assembly-2023", os.path.join(PRESETS_DIR, "ca_sldl_adopted_2021.zip"), "State Assembly (2023-)"),
    ("assembly-2013", os.path.join(PRESETS_DIR, "ca_sldl_2012_to_2021.zip"), "State Assembly (2013-2022)"),
    ("assembly-2003", os.path.join(PRESETS_DIR, "tl_2010_06_sldl10.zip"), "State Assembly (2003-2012)"),
]
STATE_PROJECTION = {"lat1": 34.0, "lat2": 40.5, "lat0": 37.0, "lon0": -120.0}
STATE_NAME = "California"
STATE_HASH_FUNCS = ()   # state-specific functions whose source belongs in the build fingerprint
STATE_BASE = "CA"   # prefix of district ids in exports (CA-12)
CONG_DISTRICTS = 52
DIRECTION_BANDS = {"north": 0.5, "south": 0.7, "west": 0.2, "east": 0.8}   # where "Northern California" etc. begin (fractions of the state's extent), tuned so the Bay Area and Sacramento count as northern
# Offshore islands that stretch the zoom of a single county or district picture: lon/lat boxes (west, south, east, north), one group per box in
# the screenshot (a shape is an island when its middle lies in one of its boxes). The screenshot leaves them out of the framing and shows them
# in boxes, lower left. Catalina and San Clemente are in Los Angeles County; the Channel Islands are Anacapa and San Nicolas (Ventura) and the one
# multi-piece shape of the Santa Barbara County islands (its middle is in the channel).
SHOT_INSETS = [
    {"name": "Catalina & San Clemente Islands", "boxes": [[-118.72, 33.18, -118.20, 33.60], [-118.70, 32.74, -118.30, 33.12]]},
    {"name": "Channel Islands", "boxes": [[-120.70, 33.60, -119.30, 34.12], [-119.65, 33.15, -119.35, 33.35]]},
]
# Metro insets for statewide screenshots: a column down the left side, top to bottom in this order (Sacramento at the top, Los Angeles at the bottom), filling the picture's height. Each box is
# [west, south, east, north] in lon/lat; the screenshot widens or heightens it to fit its slot. "weight" (optional) sets a box's share of the height.
SHOT_METROS = [
    {"name": "Sacramento", "box": [-121.90, 38.20, -120.95, 39.15]},
    {"name": "Bay Area (San Francisco / San Jose)", "box": [-122.75, 36.85, -121.50, 38.35]},
    {"name": "San Diego", "box": [-117.50, 32.50, -116.60, 33.30]},
    {"name": "Los Angeles / Inland Empire", "box": [-118.75, 33.40, -117.00, 34.40], "weight": 1.3},   # a taller slot than its shape alone would get
]
LOWER_CHAMBER = "State Assembly"   # what this state calls its lower chamber (the upper one is "State Senate")
# JavaScript for the page, filled into build_all.py: the "Data sources" intro, and the ready-made district maps.
SOURCES_JS = r"""'<ul class="sources-list">' +
        '<li><strong>Precinct map:</strong> <a href="https://redistrictingdatahub.org" target="_blank" rel="noopener">Redistricting Data Hub</a> 2024 precinct shapefile, compiled from the California Statewide Database.</li>' +
        '<li><strong>Block group map:</strong> 2025 Census TIGER/Line.</li>' +
        '</ul>' +
        '<h3 class="sources-sub">Election data</h3>' +
        '<ul class="sources-list">' +
        '<li><strong>2024:</strong> precinct results from Redistricting Data Hub, compiled from the California Statewide Database (Madera County was processed separately by RDH and merged in). Retrieved December 2, 2025.</li>' +
        '<li><strong>2016\u20132022:</strong> <a href="https://statewidedatabase.org" target="_blank" rel="noopener">California Statewide Database</a> statement of vote by SR precinct, matched to each year\u2019s precinct map.</li>' +
        '<li><strong>Estimates:</strong> ' + (isBG
          ? 'results were allocated from precincts to block groups by overlapping area.'
          : '2016\u20132022 results were allocated to the 2024 precincts by overlapping area.') + '</li>' +
        '<li><strong>Missing votes:</strong> some vote totals are suppressed by the source for low counts, so totals run slightly under the certified results.</li>' +
        '</ul>' +
        '<h3 class="sources-sub">Demographic data</h3>' +
        '<ul class="sources-list">' +
        '<li>U.S. Census Bureau: the American Community Survey 5-year estimates and the Decennial Census (2020, 2010, 2000).</li>' +
        '<li>' + (isBG
          ? 'Place of origin and citizenship are published only down to Census tracts, so each block group gets the shares of its tract.'
          : 'Block group data was allocated to precincts by overlapping area, so precinct figures are estimates.') + '</li>' +
        '</ul>'"""
PRESETS_JS = r"""    { id: 'house-2027', label: 'House of Representatives (2027-)', outlines: 'data/CA/presets/house-2027-districts.geojson', files: { 'CA': 'data/CA/presets/house-2027.json', 'CA-BG': 'data/CA-BG/presets/house-2027.json' }, districts: { CA: 52 } },
    { id: 'house-2023', label: 'House of Representatives (2023-2026)', outlines: 'data/CA/presets/house-2023-districts.geojson', files: { 'CA': 'data/CA/presets/house-2023.json', 'CA-BG': 'data/CA-BG/presets/house-2023.json' }, districts: { CA: 52 } },
    { id: 'house-2013', label: 'House of Representatives (2013-2022)', outlines: 'data/CA/presets/house-2013-districts.geojson', files: { 'CA': 'data/CA/presets/house-2013.json', 'CA-BG': 'data/CA-BG/presets/house-2013.json' }, districts: { CA: 53 } },
    { id: 'house-2003', label: 'House of Representatives (2003-2012)', outlines: 'data/CA/presets/house-2003-districts.geojson', files: { 'CA': 'data/CA/presets/house-2003.json', 'CA-BG': 'data/CA-BG/presets/house-2003.json' }, districts: { CA: 53 } },
    { id: 'senate-2023', label: 'State Senate (2023-)', outlines: 'data/CA/presets/senate-2023-districts.geojson', files: { 'CA': 'data/CA/presets/senate-2023.json', 'CA-BG': 'data/CA-BG/presets/senate-2023.json' }, districts: { CA: 40 } },
    { id: 'senate-2013', label: 'State Senate (2013-2022)', outlines: 'data/CA/presets/senate-2013-districts.geojson', files: { 'CA': 'data/CA/presets/senate-2013.json', 'CA-BG': 'data/CA-BG/presets/senate-2013.json' }, districts: { CA: 40 } },
    { id: 'senate-2003', label: 'State Senate (2003-2012)', outlines: 'data/CA/presets/senate-2003-districts.geojson', files: { 'CA': 'data/CA/presets/senate-2003.json', 'CA-BG': 'data/CA-BG/presets/senate-2003.json' }, districts: { CA: 40 } },
    { id: 'assembly-2023', label: 'State Assembly (2023-)', outlines: 'data/CA/presets/assembly-2023-districts.geojson', files: { 'CA': 'data/CA/presets/assembly-2023.json', 'CA-BG': 'data/CA-BG/presets/assembly-2023.json' }, districts: { CA: 80 } },
    { id: 'assembly-2013', label: 'State Assembly (2013-2022)', outlines: 'data/CA/presets/assembly-2013-districts.geojson', files: { 'CA': 'data/CA/presets/assembly-2013.json', 'CA-BG': 'data/CA-BG/presets/assembly-2013.json' }, districts: { CA: 80 } },
    { id: 'assembly-2003', label: 'State Assembly (2003-2012)', outlines: 'data/CA/presets/assembly-2003-districts.geojson', files: { 'CA': 'data/CA/presets/assembly-2003.json', 'CA-BG': 'data/CA-BG/presets/assembly-2003.json' }, districts: { CA: 80 } },
"""
RACES = {}   # filled in below, from the candidates of the formatted data


RACE_META = {
    "president-2024": {
        "year": "2024", "label": "President", "legend": "President 2024 \u00b7 margin", "demName": "Harris (D)",
        "repName": "Trump (R)", "demShort": "Harris", "repShort": "Trump", "hasOther": True,
        "blurb": (
            "<strong>President of the United States</strong>, Nov. 5, 2024 general election. "
            "Harris/Walz (D) and Trump/Vance (R) are shown directly; Kennedy (American), Stein (Green), "
            "Oliver (Libertarian), de la Cruz (Peace and Freedom), and write-ins are combined into \u201COther.\u201D"
        ),
    },
    "senate-2024-full": {
        "year": "2024", "label": "Senate (Full Term)", "legend": "Senate 2024 (Full Term) \u00b7 margin",
        "demName": "Schiff (D)", "repName": "Garvey (R)", "demShort": "Schiff", "repShort": "Garvey",
        "hasOther": False,
        "blurb": (
            "<strong>U.S. Senate, full six-year term</strong>, Nov. 5, 2024 general election. California's "
            "top-two primary sends only two candidates to the general, so this race has no \u201COther\u201D "
            "category \u2014 Adam Schiff (D) and Steve Garvey (R) were the only candidates on the ballot."
        ),
    },
    "senate-2024-special": {
        "year": "2024", "label": "Senate (Special)", "legend": "Senate 2024 (Special) \u00b7 margin",
        "demName": "Schiff (D)", "repName": "Garvey (R)", "demShort": "Schiff", "repShort": "Garvey",
        "hasOther": False,
        "blurb": (
            "<strong>U.S. Senate special election</strong>, filling the remainder of the term through "
            "January 2025. Decided on the same Nov. 5, 2024 ballot as the full-term race, with the same "
            "two candidates: Adam Schiff (D) and Steve Garvey (R)."
        ),
    },
    "house-2024": {
        "year": "2024", "label": "U.S. House", "legend": "U.S. House 2024 · margin", "demName": "Democratic",
        "repName": "Republican", "demShort": "Dem", "repShort": "Rep", "hasOther": True,
        "blurb": (
            "<strong>U.S. House of Representatives</strong>, all 52 districts, Nov. 5, 2024 general election. "
            "Votes are summed across districts by party: Democratic vs. Republican, with all other "
            "candidates combined into “Other.” In the few districts where both top-two "
            "candidates were from the same party, both are counted toward that party."
        ),
    },
    "governor-2022": {
        "year": "2022", "label": "Governor", "legend": "Governor 2022 · margin", "demName": "Newsom (D)",
        "repName": "Dahle (R)", "demShort": "Newsom", "repShort": "Dahle", "hasOther": False,
        "blurb": (
            "<strong>Governor of California</strong>, Nov. 8, 2022 general election. California's top-two "
            "primary sends only two candidates to the general, so this race has no “Other” category "
            "— Gavin Newsom (D) and Brian Dahle (R) were the only candidates on the ballot. Results were "
            "reported by 2022 precinct and are allocated to the current map, so individual units are estimates."
        ),
    },
    "senate-2022": {
        "year": "2022", "label": "Senate", "legend": "Senate 2022 · margin", "demName": "Padilla (D)",
        "repName": "Meuser (R)", "demShort": "Padilla", "repShort": "Meuser", "hasOther": False,
        "blurb": (
            "<strong>U.S. Senate</strong>, Nov. 8, 2022 general election. Alex Padilla (D) and Mark Meuser (R) "
            "were the only candidates on the ballot, so this race has no “Other” category. Results were "
            "reported by 2022 precinct and are allocated to the current map, so individual units are estimates."
        ),
    },
    "house-2022": {
        "year": "2022", "label": "U.S. House", "legend": "U.S. House 2022 · margin", "demName": "Democratic",
        "repName": "Republican", "demShort": "Dem", "repShort": "Rep", "hasOther": True,
        "blurb": (
            "<strong>U.S. House of Representatives</strong>, all 52 districts, Nov. 8, 2022 general election. "
            "Votes are summed across districts by party: Democratic vs. Republican, with the few other "
            "candidates combined into “Other.” In districts where both top-two candidates were from the "
            "same party, both are counted toward that party. Results were reported by 2022 precinct and are "
            "allocated to the current map, so individual units are estimates."
        ),
    },
    "president-2020": {
        "year": "2020", "label": "President", "legend": "President 2020 · margin", "demName": "Biden (D)",
        "repName": "Trump (R)", "demShort": "Biden", "repShort": "Trump", "hasOther": True,
        "blurb": (
            "<strong>President of the United States</strong>, Nov. 3, 2020 general election. Biden/Harris (D) and "
            "Trump/Pence (R) are shown directly; Jorgensen (Libertarian), Hawkins (Green), La Riva (Peace and "
            "Freedom), and De La Fuente (American Independent) are combined into “Other.” Results were "
            "reported by 2020 precinct and are allocated to the current map, so individual units are estimates."
        ),
    },
    "house-2020": {
        "year": "2020", "label": "U.S. House", "legend": "U.S. House 2020 · margin", "demName": "Democratic",
        "repName": "Republican", "demShort": "Dem", "repShort": "Rep", "hasOther": False,
        "blurb": (
            "<strong>U.S. House of Representatives</strong>, all 53 districts, Nov. 3, 2020 general election. "
            "Votes are summed across districts by party: Democratic vs. Republican. California's top-two primary "
            "left only those two sides on the ballot in every district, so this race has no “Other” "
            "category; where both top-two candidates were from the same party, both are counted toward that "
            "party. Results were reported by 2020 precinct and are allocated to the current map, so individual "
            "units are estimates."
        ),
    },
    "governor-2018": {
        "year": "2018", "label": "Governor", "legend": "Governor 2018 · margin", "demName": "Newsom (D)",
        "repName": "Cox (R)", "demShort": "Newsom", "repShort": "Cox", "hasOther": False,
        "blurb": (
            "<strong>Governor of California</strong>, Nov. 6, 2018 general election. California's top-two "
            "primary sends only two candidates to the general, so this race has no “Other” category "
            "— Gavin Newsom (D) and John Cox (R) were the only candidates on the ballot. Results were "
            "reported by 2018 precinct and are allocated to the current map, so individual units are estimates."
        ),
    },
    "senate-2018": {
        "year": "2018", "label": "Senate", "legend": "Senate 2018 · margin", "demName": "Feinstein (D)",
        "repName": "de León (D)", "demShort": "Feinstein", "repShort": "de León", "demTag": "Feinstein",
        "repTag": "de León", "demColor": "#1a808e", "repColor": "#6a428f", "hasOther": False,
        "blurb": (
            "<strong>U.S. Senate</strong>, Nov. 6, 2018 general election. Both candidates on the general election "
            "ballot were Democrats — Dianne Feinstein and Kevin de León — so this race is "
            "shown in teal (Feinstein) and purple (de León) instead of the usual blue and red. Results were "
            "reported by 2018 precinct and are allocated to the current map, so individual units are estimates."
        ),
    },
    "house-2018": {
        "year": "2018", "label": "U.S. House", "legend": "U.S. House 2018 · margin", "demName": "Democratic",
        "repName": "Republican", "demShort": "Dem", "repShort": "Rep", "hasOther": True,
        "blurb": (
            "<strong>U.S. House of Representatives</strong>, all 53 districts, Nov. 6, 2018 general election. "
            "Votes are summed across districts by party: Democratic vs. Republican, with the few Green and "
            "independent candidates combined into “Other.” In districts where both top-two candidates "
            "were from the same party, both are counted toward that party. Results were reported by 2018 "
            "precinct and are allocated to the current map, so individual units are estimates."
        ),
    },
    "president-2016": {
        "year": "2016", "label": "President", "legend": "President 2016 · margin", "demName": "Clinton (D)",
        "repName": "Trump (R)", "demShort": "Clinton", "repShort": "Trump", "hasOther": True,
        "blurb": (
            "<strong>President of the United States</strong>, Nov. 8, 2016 general election. Clinton/Kaine (D) and "
            "Trump/Pence (R) are shown directly; Johnson (Libertarian), Stein (Green), and La Riva (Peace and "
            "Freedom) are combined into “Other.” Results were reported by 2016 precinct and are "
            "allocated to the current map, so individual units are estimates."
        ),
    },
    "senate-2016": {
        "year": "2016", "label": "Senate", "legend": "Senate 2016 · margin", "demName": "Harris (D)",
        "repName": "Sanchez (D)", "demShort": "Harris", "repShort": "Sanchez", "demTag": "Harris",
        "repTag": "Sanchez", "demColor": "#1a808e", "repColor": "#6a428f", "hasOther": False,
        "blurb": (
            "<strong>U.S. Senate</strong>, Nov. 8, 2016 general election. Both candidates on the general election "
            "ballot were Democrats — Kamala Harris and Loretta Sanchez — so this race is shown in "
            "teal (Harris) and purple (Sanchez) instead of the usual blue and red. Results were reported by "
            "2016 precinct and are allocated to the current map, so individual units are estimates."
        ),
    },
    "house-2016": {
        "year": "2016", "label": "U.S. House", "legend": "U.S. House 2016 · margin", "demName": "Democratic",
        "repName": "Republican", "demShort": "Dem", "repShort": "Rep", "hasOther": True,
        "blurb": (
            "<strong>U.S. House of Representatives</strong>, all 53 districts, Nov. 8, 2016 general election. "
            "Votes are summed across districts by party: Democratic vs. Republican, with the few independent "
            "candidates combined into “Other.” In districts where both top-two candidates were from "
            "the same party, both are counted toward that party. Results were reported by 2016 precinct and are "
            "allocated to the current map, so individual units are estimates."
        ),
    },
}


def _ordinal(n):
    return "%d%s" % (n, "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


_NAME_FIXES = {"LAMALFA": "LaMalfa", "MCCLINTOCK": "McClintock", "DESAULNIER": "DeSaulnier"}


_CANDS = {}


def _candidates(year):
    """The candidates of one election, as listed in its formatted candidates.csv (cached)."""
    if year not in _CANDS:
        path = os.path.join(FORMATTED_DIR, year, "candidates.csv")
        if not os.path.exists(path):
            raise SystemExit(f"{path} is missing: run CaliforniaData.py first to write California's formatted election data")
        with open(path, newline="", encoding="utf-8") as f:
            _CANDS[year] = [{k.strip().lower().replace(" ", "_"): v for k, v in row.items()} for row in csv.DictReader(f)]
    return _CANDS[year]


_PARTY_LETTER = {"Democratic": "D", "Republican": "R", "Green": "G", "Independent": "I"}


def _party_letter(party):
    return _PARTY_LETTER.get(party, (party or "N")[:1])


def _district_candidates(year, contest):
    """{district number: [(candidate id, name (a * marks the incumbent), party letter)]} for a district contest (CNG, SEN, ASS)."""
    out = {}
    for r in _candidates(year):
        if r["contest"] == contest and r["district"]:
            out.setdefault(int(r["district"]), []).append(
                (r["candidate_id"], r["candidate"] + ("*" if r["incumbent"] == "1" else ""), _party_letter(r["party"])))
    return out


def _contest_ids(year, contest, by_party=False):
    """The candidate ids of one contest in a year, in order; with by_party, {"D": [...], "R": [...], "O": [...]}."""
    ids = []
    parties = {}
    for r in _candidates(year):
        if r["contest"] == contest and r["candidate_id"] not in ids:
            ids.append(r["candidate_id"])
            parties[r["candidate_id"]] = _party_letter(r["party"])
    if not by_party:
        return ids
    return {"D": [i for i in ids if parties[i] == "D"], "R": [i for i in ids if parties[i] == "R"],
            "O": [i for i in ids if parties[i] not in ("D", "R")]}


_NAME_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V", "ESQ", "MD", "PHD"}


def _surname(full_name):
    if full_name.endswith("Underwood Jacobs"):
        return "Underwood Jacobs"
    words = full_name.replace(",", " ").split()
    while len(words) > 1 and words[-1].strip(".").upper() in _NAME_SUFFIXES:
        words.pop()
    return words[-1]


_OTHER_PARTY_COLORS = {"I": "#696969", "G": "#696969"}   # every third party / independent is gray
_INCUMBENTS = {("2022", 16): "Anna G. Eshoo", ("2022", 29): "Tony Cardenas", ("2022", 30): "Adam B. Schiff",
               ("2022", 34): "Jimmy Gomez", ("2024", 20): "Vince Fong", ("2024", 34): "Jimmy Gomez",
               ("2024", 14, "ASS"): "Buffy Wicks", ("2024", 23, "ASS"): "Marc Berman", ("2024", 32, "ASS"): "Vince Fong",
               ("2022", 13, "ASS"): "Carlos Villapudua", ("2022", 17, "ASS"): "Matt Haney", ("2022", 52, "ASS"): "Wendy Carrillo",
               ("2022", 61, "ASS"): "Tina Simone McKinnor", ("2022", 62, "ASS"): "Anthony Rendon",
               ("2022", 65, "ASS"): "Mike Anthony Gipson", ("2022", 80, "ASS"): "David Alvarez"}


def _assign_slots(cands, meta):
    ds = [c for c in cands if c[2] == "D"]
    rs = [c for c in cands if c[2] == "R"]
    others = [c for c in cands if c[2] not in ("D", "R")]
    same = ds if len(ds) == 2 and not rs else rs if len(rs) == 2 and not ds else None
    if same:
        both_dem = same is ds
        inc = [c for c in same if c[3]]
        if len(inc) == 1:
            other = same[1] if inc[0] is same[0] else same[0]
            dem, rep = ([inc[0]], [other]) if both_dem else ([other], [inc[0]])
            meta["repColor" if both_dem else "demColor"] = "#6a428f" if both_dem else "#ff9400"
        else:
            dem, rep = [same[0]], [same[1]]
            meta["demColor"], meta["repColor"] = ("#1a808e", "#6a428f") if both_dem else ("#ff9400", "#f5ed49")
        meta["demTag"], meta["repTag"] = _surname(dem[0][1]), _surname(rep[0][1])
    elif len(ds) == 1 and not rs and len(others) == 1:
        dem, rep, others = ds, others, []
        meta["repColor"] = _OTHER_PARTY_COLORS.get(rep[0][2], "#696969")
        meta["repTag"] = _surname(rep[0][1])
    elif len(rs) == 1 and not ds and len(others) == 1:
        # a Republican against a third-party or independent candidate (no Democrat): the other candidate takes the
        # first side, in gray, so the two main colors are the two candidates (e.g. Chad Mayes, Assembly 42 in 2020)
        dem, rep, others = others, rs, []
        meta["demColor"] = _OTHER_PARTY_COLORS.get(dem[0][2], "#696969")
        meta["demTag"] = _surname(dem[0][1])
    else:
        dem, rep = ds, rs
    sides = {"dem": [c[0] for c in dem], "rep": [c[0] for c in rep], "other": [c[0] for c in others]}

    def side(group, party_label):
        if not group:
            return "No " + party_label, "None"
        sur = _surname(group[0][1])
        return "%s (%s)" % (sur, group[0][2]), sur
    meta["demName"], meta["demShort"] = side(dem, "Democrat")
    meta["repName"], meta["repShort"] = side(rep, "Republican")
    meta["hasOther"] = bool(others)
    return sides, dem, rep, others


_CHAMBERS = {
    "CNG": ("{} Congressional District", "U.S. House of Representatives, California’s {label}", None),
    "SEN": ("{} Senate District", "California State Senate, District {d}", "senate"),
    "ASS": ("{} Assembly District", "California State Assembly, District {d}", "assembly"),
}


def _house_district_race(d, cands, year="2024", election_date="Nov. 5, 2024", old_map=False, chamber="CNG"):
    cands = [(f, n.rstrip("*"), p, n.endswith("*") or _INCUMBENTS.get((year, d) if chamber == "CNG" else (year, d, chamber)) == n) for f, n, p in
             [c[:3] for c in cands or []]]
    label_fmt, title_fmt, more_group = _CHAMBERS[chamber]
    label = label_fmt.format(_ordinal(d))
    title = title_fmt.format(label=label, d=d)
    meta = {
        "year": year, "label": label, "legend": "%s %s · margin" % (label, year),
        "demShort": "Dem", "repShort": "Rep", "demName": "Democratic", "repName": "Republican",
        "hasOther": True, "group": "more", "sparse": True,
    }
    if more_group:
        meta["moreGroup"] = more_group
    allocated = (" Results were reported by %s precinct and are allocated to the current map, so individual units "
                 "are estimates." % year) if old_map else ""
    if not cands:
        meta["blurb"] = ("<strong>%s</strong>, %s general "
                         "election. Only precincts in this district are shown.%s" % (title, election_date, allocated))
        return None, meta
    sides, dem, rep, others = _assign_slots(cands, meta)
    full = lambda c: "%s (%s)" % (c[1], c[2])
    meta["blurb"] = (
        "<strong>%s</strong>, %s general election: %s. "
        "Only precincts in this district are shown.%s%s" % (
            title, election_date, " vs. ".join(full(c) for c in dem + rep),
            (" %s received the remaining votes (“Other”)." % ", ".join(full(c) for c in others)) if others else "",
            allocated))
    return sides, meta


_YEAR_DATES = {"2024": "Nov. 5, 2024", "2022": "Nov. 8, 2022", "2020": "Nov. 3, 2020", "2018": "Nov. 6, 2018", "2016": "Nov. 8, 2016"}
_OLD_YEARS = ("2022", "2020", "2018", "2016")


def _statewide_race(year, contest, dem, rep):
    """A race between named sides; every other candidate of the contest is "other"."""
    return {"year": year, "contest": contest, "dem": list(dem), "rep": list(rep),
            "other": [i for i in _contest_ids(year, contest) if i not in dem and i not in rep]}


def _party_race(year, contest):
    """All districts of a contest together, by party: Democratic vs. Republican, the rest "other"."""
    ids = _contest_ids(year, contest, by_party=True)
    return {"year": year, "contest": contest, "dem": ids["D"], "rep": ids["R"], "other": ids["O"]}


for _key, _year, _contest, _dem, _rep in (
        ("president-2024", "2024", "PRS", ["PRSDEM01"], ["PRSREP01"]),
        ("senate-2024-full", "2024", "USS", ["USSDEM01"], ["USSREP01"]),
        ("senate-2024-special", "2024", "USSSP", ["USSSPDEM01"], ["USSSPREP01"]),
        ("house-2024", "2024", "CNG", None, None),
        ("governor-2022", "2022", "GOV", ["GOVDEM01"], ["GOVREP01"]),
        ("senate-2022", "2022", "USS", ["USSDEM01"], ["USSREP01"]),
        ("house-2022", "2022", "CNG", None, None),
        ("president-2020", "2020", "PRS", ["PRSDEM01"], ["PRSREP01"]),
        ("house-2020", "2020", "CNG", None, None),
        ("governor-2018", "2018", "GOV", ["GOVDEM01"], ["GOVREP01"]),
        ("senate-2018", "2018", "USS", ["USSDEM02"], ["USSDEM01"]),
        ("house-2018", "2018", "CNG", None, None),
        ("president-2016", "2016", "PRS", ["PRSDEM01"], ["PRSREP01"]),
        ("senate-2016", "2016", "USS", ["USSDEM01"], ["USSDEM02"]),
        ("house-2016", "2016", "CNG", None, None)):
    RACES[_key] = _statewide_race(_year, _contest, _dem, _rep) if _dem else _party_race(_year, _contest)


def _district_races(year, contest, key_fmt, chamber):
    """One race per district of a contest in a year, from the candidates the formatted data lists."""
    cands = _district_candidates(year, contest)
    for d in sorted(cands):
        key = key_fmt % d
        sides, RACE_META[key] = _house_district_race(d, cands[d], year, _YEAR_DATES[year], old_map=year != "2024", chamber=chamber)
        RACES[key] = {"year": year, "contest": contest, "district": "%02d" % d, **sides}


_district_races("2024", "CNG", "house-2024-cd%02d", "CNG")
for _year in _OLD_YEARS:
    _district_races(_year, "CNG", "house-" + _year + "-cd%02d", "CNG")
for _chamber, _slug, _abbr in (("SEN", "state-senate", "sd"), ("ASS", "assembly", "ad")):
    for _year in ("2024",) + _OLD_YEARS:
        _district_races(_year, _chamber, "%s-%s-%s%%02d" % (_slug, _year, _abbr), _chamber)

_STATEWIDE_MORE = (
    ("2018", "Nov. 6, 2018", (
        ("lieutenant-governor", "Lieutenant Governor", "LTGDEM01", "Ed Hernandez", "D", "LTGDEM02", "Eleni Kounalakis", "D"),
        ("attorney-general", "Attorney General", "ATGDEM01", "Xavier Becerra", "D", "ATGREP01", "Steven C Bailey", "R"),
        ("secretary-of-state", "Secretary of State", "SOSDEM01", "Alex Padilla", "D", "SOSREP01", "Mark P. Meuser", "R"),
        ("treasurer", "Treasurer", "TRSDEM01", "Fiona Ma", "D", "TRSREP01", "Greg Conlon", "R"),
        ("controller", "Controller", "CONDEM01", "Betty T. Yee", "D", "CONREP01", "Konstantinos Roditis", "R"),
        ("insurance-commissioner", "Insurance Commissioner", "INSDEM01", "Ricardo Lara", "D", "INSIND01", "Steve Poizner", "I"),
    )),
    ("2022", "Nov. 8, 2022", (
        ("lieutenant-governor", "Lieutenant Governor", "LTGDEM01", "Eleni Kounalakis", "D", "LTGREP01", "Angela E. Underwood Jacobs", "R"),
        ("attorney-general", "Attorney General", "ATGDEM01", "Rob Bonta", "D", "ATGREP01", "Nathan Hochman", "R"),
        ("secretary-of-state", "Secretary of State", "SOSDEM01", "Shirley N. Weber", "D", "SOSREP01", "Rob Bernosky", "R"),
        ("treasurer", "Treasurer", "TRSDEM01", "Fiona Ma", "D", "TRSREP01", "Jack M. Guerrero", "R"),
        ("controller", "Controller", "CONDEM01", "Malia M. Cohen", "D", "CONREP01", "Lanhee J. Chen", "R"),
        ("insurance-commissioner", "Insurance Commissioner", "INSDEM01", "Ricardo Lara", "D", "INSREP01", "Robert Howell", "R"),
    )),
)
for _year, _date, _rows in _STATEWIDE_MORE:
    for _slug, _label, _f1, _n1, _p1, _f2, _n2, _p2 in _rows:
        _key = "%s-%s" % (_slug, _year)
        _meta = {"year": _year, "label": _label, "legend": "%s %s · margin" % (_label, _year),
                 "demShort": "Dem", "repShort": "Rep", "demName": "Democratic", "repName": "Republican",
                 "hasOther": False, "group": "more", "moreGroup": "statewide"}
        _sides, _dem, _rep, _others = _assign_slots([(_f1, _n1, _p1, False), (_f2, _n2, _p2, False)], _meta)
        _meta["blurb"] = (
            "<strong>California %s</strong>, %s general election: %s (%s) vs. %s (%s). Results were reported by %s "
            "precinct and are allocated to the current map, so individual units are estimates."
            % (_label, _date, _n1, _p1, _n2, _p2, _year))
        RACE_META[_key] = _meta
        RACES[_key] = {"year": _year, "contest": _f1[:3], **_sides}


def _state_counties():
    return common._state_counties(POP_STATE_FIPS)


def _census_rows(tag, url, var_list, row_fn, tracts=False):
    return common._census_rows(tag, url, var_list, row_fn, POP_STATE_FIPS, tracts)


COUNTY_FILTER = None


CACHE_DIR = os.path.join(CIVITAS_DIR, "data", ".cache")


_DASY = {}


_POP_CACHE = {}


_BLOCKS_RAW = {}


OUTPUT_FORMAT_VERSION = 2   # 2: the statewide margin in races.json is the lead over the second place as a share of all votes


_ZERO_VOTES = {"dem": 0.0, "rep": 0.0, "other": 0.0}


def _read_votes(year, layer):
    """Every county file of one year for one layer, as one frame (unit, contest, district, cid, votes).

    layer: "precincts" (that year's own precincts), "map2024" (allocated onto the 2024 precincts) or "blockgroups"."""
    suffix, unit = {"precincts": ("precincts", "precinct_id"), "map2024": ("precincts_2024map", "precinct_id"),
                    "blockgroups": ("blockgroups", "geoid")}[layer]
    if layer == "map2024" and year == "2024":
        suffix = "precincts"
    paths = sorted(glob.glob(os.path.join(FORMATTED_DIR, year, f"*_{suffix}.csv")))
    if not paths:
        raise SystemExit(f"no *_{suffix}.csv files in {os.path.join(FORMATTED_DIR, year)}: run CaliforniaData.py first")
    norm = lambda c: c.strip().lower().replace(" ", "_")   # the files' headers are capitalized ("Precinct ID", "Candidate ID")
    want = {unit, "contest", "district", "candidate_id", "votes"}
    dtypes = {unit: str, "contest": str, "district": str, "candidate_id": str}
    frames = [pd.read_csv(path, usecols=lambda c: norm(c) in want, keep_default_na=False, dtype=str).rename(columns=norm)
              for path in paths]
    out = pd.concat(frames, ignore_index=True).rename(columns={unit: "unit", "candidate_id": "cid"})
    out["votes"] = pd.to_numeric(out["votes"])
    return out


def _race_arrays(race_keys, frame, row_of, n):
    """{race key: {side: array of n votes}} for the races of one year; a side with no candidate or no votes is left out.

    `row_of` maps a unit id to its position 0..n-1; units not in it are ignored."""
    frame = frame.assign(row=frame["unit"].map(row_of)).dropna(subset=["row"])
    frame["row"] = frame["row"].astype(int)
    by_contest = dict(tuple(frame.groupby("contest")))
    by_district = dict(tuple(frame.groupby(["contest", "district"])))
    out = {}
    for rkey in race_keys:
        spec = RACES[rkey]
        sub = by_district.get((spec["contest"], spec["district"])) if "district" in spec else by_contest.get(spec["contest"])
        res = {}
        if sub is not None:
            for side in ("dem", "rep", "other", "third"):
                ids = spec.get(side)
                if not ids:
                    continue
                sel = sub[sub["cid"].isin(ids)]
                if len(sel):
                    res[side] = np.bincount(sel["row"].to_numpy(), weights=sel["votes"].to_numpy(dtype=float), minlength=n)
        out[rkey] = res
    return out


def extract_records():
    """The 2024 precincts (the app's precinct layer) with every race's votes on them, read from the formatted files.

    Older years' votes were already allocated onto these precincts by CaliforniaData (the *_precincts_2024map.csv files)."""
    t0 = time.time()
    path = os.path.join(FORMATTED_DIR, "2024", "precincts.shp")
    if not os.path.exists(path):
        raise SystemExit(f"{path} is missing: run CaliforniaData.py first")
    gdf = gpd.read_file(path)
    n = len(gdf)
    records = [{"precinct": str(name), "countyfp": str(fp), "unique_id": str(uid), "county": str(county), "totreg": float(reg or 0.0),
                "geom": geom, "races": dict.fromkeys(RACES, _ZERO_VOTES)}
               for name, fp, uid, county, reg, geom in zip(gdf["prec_name"], gdf["countyfp"], gdf["prec_id"], gdf["county"],
                                                           gdf["totreg"], gdf.geometry.values)]
    row_of = {uid: i for i, uid in enumerate(gdf["prec_id"].astype(str))}
    for year in result_years():
        keys = race_keys_for([year])
        arrays = _race_arrays(keys, _read_votes(year, "map2024"), row_of, n)
        for rkey, res in arrays.items():
            if not res:
                continue
            sides = ("dem", "rep", "other") + (("third",) if "third" in res else ())
            cols = {s: res.get(s, np.zeros(n)) for s in sides}
            for k in np.flatnonzero(np.any([cols[s] != 0 for s in sides], axis=0)).tolist():
                records[k]["races"][rkey] = {s: float(cols[s][k]) for s in sides}
        print(f"  {year}: votes read onto the 2024 precincts")
    counts = len({r["county"] for r in records})
    print(f"extract: {len(records)} precincts in {time.time()-t0:.1f}s, {counts} counties")
    return records


def bg_race_votes(geoids, race_keys):
    """{race key: {"dem"/"rep"/"other"/"third": array}} on the given block groups, read from the formatted block-group files."""
    n = len(geoids)
    row_of = {g: i for i, g in enumerate(geoids)}
    out = {}
    for year in sorted({RACE_META[k]["year"] for k in race_keys}):
        keys = [k for k in race_keys if RACE_META[k]["year"] == year]
        arrays = _race_arrays(keys, _read_votes(year, "blockgroups"), row_of, n)
        for rkey, res in arrays.items():
            sides = {s: res.get(s, np.zeros(n)) for s in ("dem", "rep", "other")}
            sides["third"] = res["third"] if "third" in res else sides["other"]
            out[rkey] = sides
    return out


def load_all_sources(race_keys=None):
    """Nothing to load: every year's votes were already allocated onto the 2024 precincts and the block groups by CaliforniaData."""
    return {}


def attach_sources_to_precincts(records, srcs):
    """Nothing to do: extract_records already read every year's votes onto the 2024 precincts."""


def load_bg_population(source, level="block group"):
    """Return {GEOID: total population} for one of POP_SOURCES at `level` ("block group" or "block").

    Reads the cached CSV if present. Otherwise downloads the total-population variable for every
    California unit of that level from the Census API, one county at a time (a county that is too
    big for one response is retried tract by tract), and caches it as a CSV.
    Negative values (the ACS "no data" sentinels, e.g. -666666666) are treated as 0."""
    if (source, level) in _POP_CACHE:
        return _POP_CACHE[(source, level)]
    cfg = POP_SOURCES[source]
    is_block = level == "block"
    csv_path = os.path.join(DEMO_DIR, cfg["block_csv"] if is_block else cfg["csv"])
    tag = f"population[{source}/{level}]"
    if not os.path.exists(csv_path):
        def rows_from(data):
            hdr = data[0]
            out = []
            for row in data[1:]:
                d = dict(zip(hdr, row))
                out.append((d["state"] + d["county"] + d["tract"].ljust(6, "0") + d[level], _num(d, cfg["var"])))
            return out

        qlevel = level.replace(" ", "%20")
        in_county = lambda cfp: f"&in=state:{POP_STATE_FIPS}%20county:{cfp}"
        rows = []
        for cfp in _state_counties():
            data = _census_get(f"{cfg['url']}?get={cfg['var']}&for={qlevel}:*{in_county(cfp)}%20tract:*", required=not is_block)
            if data is None:
                tracts = [t[-1] for t in _census_get(f"{cfg['url']}?get=NAME&for=tract:*{in_county(cfp)}")[1:]]
                got = [r for t in tracts for r in rows_from(_census_get(
                    f"{cfg['url']}?get={cfg['var']}&for={qlevel}:*{in_county(cfp)}%20tract:{t}"))]
                print(f"{tag}: county {cfp} -> {len(got)} (by tract, {len(tracts)} tracts)")
            else:
                got = rows_from(data)
                print(f"{tag}: county {cfp} -> {len(got)}")
            rows.extend(got)
        _write_csv(csv_path, ["GEOID", "pop"], rows, tag, "rows")
    pop = _read_counts(csv_path, ["pop"])["pop"]
    print(f"{tag}: {len(pop)} rows, {sum(pop.values()):,} people")
    _POP_CACHE[(source, level)] = pop  # callers only read it; the block-level files are read several times per run
    return pop


def load_bg_ethnicity(csv_name=ETH_CSV, url=ETH_URL, variables=ETH_VARS):
    """Return {field: {block-group GEOID: count}} for every ETH_VARS field (ACS 5-year, table B03002).

    Reads ETH_CSV if present; otherwise downloads every California block group from the Census API,
    one county at a time, and caches it as a CSV (GEOID plus one column per field). Pass csv_name, url and
    variables for the 2020 Census (ETH20_*), which reports the same six groups from table P2."""
    csv_path = os.path.join(DEMO_DIR, csv_name)
    if not os.path.exists(csv_path):
        rows = _census_rows("ethnicity", url, ",".join(variables.values()),
                            lambda geoid, d: [geoid] + [_num(d, v) for v in variables.values()])
        _write_csv(csv_path, ["GEOID"] + list(variables), rows, "ethnicity")
    out = _read_counts(csv_path, variables)
    _print_totals("ethnicity", out, "block groups", "eth_white", "eth_")
    return out


def load_bg_education(csv_name=EDU_CSV, url=EDU_URL):
    """Return {field: {block-group GEOID: count}} for every EDU_FIELDS field (ACS 5-year, table B15003).

    Reads EDU_CSV (GEOID, edu_total, then one column per EDU_GROUPS bucket) if present; otherwise
    downloads every California block group from the Census API, one county at a time, and caches it
    (a cached CSV that lacks the bucket columns is stale and is re-downloaded). Negative values (the
    ACS "no data" sentinels, e.g. -666666666) are treated as 0. edu_coll is bachelor's + graduate and
    edu_noncoll is edu_total minus edu_coll."""
    csv_path = os.path.join(DEMO_DIR, csv_name)
    _drop_stale_csv(csv_path, "education", "attainment columns", EDU_GROUPS)
    if not os.path.exists(csv_path):
        group_vars = {g: [f"B15003_{n:03d}E" for n in nums] for g, nums in EDU_GROUPS.items()}
        var_list = ",".join([EDU_TOTAL_VAR] + [v for vs in group_vars.values() for v in vs])
        rows = _census_rows("education", url, var_list, lambda geoid, d: [geoid, _num(d, EDU_TOTAL_VAR)]
                            + [sum(_num(d, v) for v in vs) for vs in group_vars.values()])
        _write_csv(csv_path, ["GEOID", "edu_total"] + list(EDU_GROUPS), rows, "education")
    out = {field: {} for field in EDU_FIELDS}
    out.update(_read_counts(csv_path, ["edu_total"] + list(EDU_GROUPS)))
    for gid, total in out["edu_total"].items():
        coll = min(out["edu_bach"][gid] + out["edu_grad"][gid], total)
        out["edu_coll"][gid] = coll
        out["edu_noncoll"][gid] = total - coll
    _print_totals("education", out, "block groups", "edu_total", "edu_")
    return out


def load_bg_age(csv_name=AGE_CSV, url=AGE_URL, total_var=AGE_TOTAL_VAR, var_fmt="B01001_{:03d}E"):
    """Return {field: {block-group GEOID: count}} for every AGE_FIELDS field (ACS 5-year, table B01001).

    Reads AGE_CSV (GEOID, age_total, then one column per AGE_GROUPS bucket, male + female summed) if
    present; otherwise downloads every California block group from the Census API, one county at a time,
    and caches it (a cached CSV that lacks the bucket columns is stale and is re-downloaded). Negative
    values (the ACS "no data" sentinels) are treated as 0."""
    csv_path = os.path.join(DEMO_DIR, csv_name)
    _drop_stale_csv(csv_path, "age", "age columns", ["age_sum"] + list(AGE_GROUPS))
    if not os.path.exists(csv_path):
        group_vars = {g: [var_fmt.format(n) for n in nums] for g, nums in AGE_GROUPS.items()}
        var_list = ",".join([total_var] + [v for vs in group_vars.values() for v in vs])

        def row_fn(geoid, d):
            age_sum = sum(AGE_MIDPOINTS[n] * _num(d, var_fmt.format(n + o)) for n in AGE_MIDPOINTS for o in (0, 24))
            return [geoid, _num(d, total_var), round(age_sum, 1)] + [sum(_num(d, v) for v in vs) for vs in group_vars.values()]
        _write_csv(csv_path, ["GEOID", "age_total", "age_sum"] + list(AGE_GROUPS),
                   _census_rows("age", url, var_list, row_fn), "age")
    out = {field: {} for field in AGE_FIELDS}
    out.update(_read_counts(csv_path, ["age_total"] + list(AGE_GROUPS)))
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            out["age_sum"][row["GEOID"]] = max(float(row["age_sum"]), 0.0)
    _print_totals("age", out, "block groups", "age_total", "age_")
    return out


def load_tract_origin(csv_name=ORIGIN_CSV, url=ORIGIN_URL):
    """Return {field: {tract GEOID: count}} for every ORIGIN_FIELDS field (ACS 5-year, tables B05002 and B05001).

    Place of birth and citizenship are only published down to Census tracts, not block groups, so this is
    tract-level; interpolate_to_block_groups spreads each tract over its block groups by population.
    Reads ORIGIN_CSV (GEOID, then one column per field) if present; otherwise downloads every California
    tract from the Census API, one county at a time, and caches it. Negative values (the ACS "no data"
    sentinels) are treated as 0."""
    csv_path = os.path.join(DEMO_DIR, csv_name)
    _drop_stale_csv(csv_path, "origin", "columns", ORIGIN_FIELDS)
    if not os.path.exists(csv_path):
        rows = _census_rows("origin", url, ",".join(v for vs in ORIGIN_VARS.values() for v in vs),
                            lambda geoid, d: [geoid] + [sum(_num(d, v) for v in vs) for vs in ORIGIN_VARS.values()], tracts=True)
        _write_csv(csv_path, ["GEOID"] + ORIGIN_FIELDS, rows, "origin", "tracts")
    out = _read_counts(csv_path, ORIGIN_FIELDS)
    _print_totals("origin", out, "tracts", "orig_total")
    return out


def load_bg_language(csv_name=LANG_CSV, url=LANG_URL):
    """Return {field: {block-group GEOID: count}} for every LANG_FIELDS field (ACS 5-year, table B16004).

    B16004 is language spoken at home by English-speaking ability for the population 5 and over, split into
    three age brackets; LANG_GROUPS sums the matching rows of each bracket. Reads LANG_CSV (GEOID, lang_total,
    then one column per LANG_GROUPS field) if present; otherwise downloads every California block group from
    the Census API, one county at a time (the table has more variables than one API call allows, so they are
    fetched in chunks), and caches it. Negative values (the ACS "no data" sentinels) are treated as 0."""
    csv_path = os.path.join(DEMO_DIR, csv_name)
    _drop_stale_csv(csv_path, "language", "columns", LANG_GROUPS)
    if not os.path.exists(csv_path):
        all_vars = sorted({LANG_TOTAL_VAR} | {v for vs in LANG_GROUPS.values() for v in vs})
        chunks = [all_vars[i:i + 40] for i in range(0, len(all_vars), 40)]
        rows = []
        for cfp in _state_counties():
            vals = {}
            for chunk in chunks:
                data = _census_get(f"{url}?get={','.join(chunk)}&for=block%20group:*"
                                   f"&in=state:{POP_STATE_FIPS}%20county:{cfp}%20tract:*")
                hdr = data[0]
                for row in data[1:]:
                    d = dict(zip(hdr, row))
                    vals.setdefault(d["state"] + d["county"] + d["tract"] + d["block group"], {}).update(
                        {v: _num(d, v) for v in chunk})
            rows.extend([geoid, d[LANG_TOTAL_VAR]] + [sum(d[v] for v in vs) for vs in LANG_GROUPS.values()]
                        for geoid, d in vals.items())
            print(f"language: county {cfp} -> {len(vals)} block groups")
        _write_csv(csv_path, ["GEOID", "lang_total"] + list(LANG_GROUPS), rows, "language")
    out = _read_counts(csv_path, LANG_FIELDS)
    _print_totals("language", out, "block groups", "lang_total")
    return out


def load_bg_income(csv_name=INC_CSV, url=INC_URL):
    """Return {field: {block-group GEOID: households}} for every INC_FIELDS field (ACS 5-year, table B19001).

    Reads INC_CSV (GEOID, inc_total, then one column per INC_GROUPS bucket) if present; otherwise
    downloads every California block group from the Census API, one county at a time, and caches it.
    Negative values (the ACS "no data" sentinels) are treated as 0. The 3-bucket fields are sums of
    adjacent 6-bucket fields."""
    csv_path = os.path.join(DEMO_DIR, csv_name)
    _drop_stale_csv(csv_path, "income", "bucket columns", list(INC_GROUPS) + ["inc_med"])
    if not os.path.exists(csv_path):
        group_vars = {g: [f"B19001_{n:03d}E" for n in nums] for g, nums in INC_GROUPS.items()}
        var_list = ",".join([INC_TOTAL_VAR, INC_MED_VAR] + [v for vs in group_vars.values() for v in vs])
        rows = _census_rows("income", url, var_list, lambda geoid, d: [geoid, _num(d, INC_TOTAL_VAR), _num(d, INC_MED_VAR)]
                            + [sum(_num(d, v) for v in vs) for vs in group_vars.values()])
        _write_csv(csv_path, ["GEOID", "inc_total", "inc_med"] + list(INC_GROUPS), rows, "income")
    out = {field: {} for field in INC_FIELDS}
    out.update(_read_counts(csv_path, ["inc_total", "inc_med"] + list(INC_GROUPS)))
    for top, parts in INC_TOP_GROUPS.items():
        out[top] = {gid: sum(out[p][gid] for p in parts) for gid in out["inc_total"]}
    _print_totals("income", out, "block groups", "inc_total", "inc_", skip=("inc_med",),
                  tail=f"; {sum(1 for v in out['inc_med'].values() if v > 0):,} with a median")
    return out


def load_bg_housing(csv_name=HOUSING_CSV, url=HOUSING_URL, mids=YB_MIDS):
    """Return {field: {block-group GEOID: value}} for every HOUSING_FIELDS field (ACS 5-year, tables B25077, B25003,
    B25002 and B25034).

    Reads csv_name (GEOID, then one column per field) if present; otherwise downloads every California block group
    from the Census API, one county at a time, and caches it. Negative values (the ACS "no data" sentinels, e.g. a
    median with no owner-occupied homes) are treated as 0. yb_sum is the sum of (band midpoint x homes in the band)
    over the ten B25034 bands, so yb_sum / yb_total is the average year built."""
    csv_path = os.path.join(DEMO_DIR, csv_name)
    _drop_stale_csv(csv_path, "housing", "columns", HOUSING_FIELDS)
    if not os.path.exists(csv_path):
        yb_vars = [f"B25034_{n:03d}E" for n in range(2, 12)]
        var_list = ",".join(["B25077_001E", "B25003_001E", "B25003_002E", "B25003_003E", "B25002_001E", "B25002_003E",
                             "B25034_001E"] + yb_vars)

        def row_fn(geoid, d):
            yb_sum = sum(m * _num(d, v) for m, v in zip(mids, yb_vars))
            return [geoid, _num(d, "B25077_001E"), _num(d, "B25003_002E"), _num(d, "B25003_003E"), _num(d, "B25003_001E"),
                    _num(d, "B25002_003E"), _num(d, "B25002_001E"), round(yb_sum, 1), _num(d, "B25034_001E")]
        _write_csv(csv_path, ["GEOID"] + HOUSING_FIELDS, _census_rows("housing", url, var_list, row_fn), "housing")
    out = _read_counts(csv_path, [f for f in HOUSING_FIELDS if f != "yb_sum"])
    out["yb_sum"] = {}
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            out["yb_sum"][row["GEOID"]] = max(float(row["yb_sum"]), 0.0)
    _print_totals("housing", out, "block groups", "own_occ", skip=("hv_med", "yb_sum"),
                  tail=f"; {sum(1 for v in out['hv_med'].values() if v > 0):,} with a median home value")
    return out


def load_bg_vap_2020():
    """Return {block-group GEOID: population 18 and over} from the 2020 Census (PL 94-171 table P3).

    Cached as VAP20_CSV (GEOID,pop); otherwise downloaded from the Census API one county at a time."""
    csv_path = os.path.join(DEMO_DIR, VAP20_CSV)
    if not os.path.exists(csv_path):
        rows = _census_rows("vap2020", VAP20_URL, VAP20_VAR, lambda geoid, d: [geoid, _num(d, VAP20_VAR)])
        _write_csv(csv_path, ["GEOID", "pop"], rows, "vap2020")
    vap = _read_counts(csv_path, ["pop"])["pop"]
    print(f"vap2020: {len(vap)} rows, {sum(vap.values()):,} people 18+")
    return vap


def load_bg_cvap(vintage):
    """Return {GEOID: citizen voting-age population} for California block groups from the Census CVAP
    Special Tabulation of one CVAP_SOURCES vintage ("2024" = ACS 2020-2024).

    Reads the cached CSV (GEOID,cvap) if present. Otherwise downloads the vintage's zip once (about
    55 MB), streams its BlockGr.csv keeping only California's "Total" rows, and caches those. (This
    release's BlockGr.csv has citizen and CVAP columns only, no 18+ column; see load_bg_vap_acs.)"""
    cfg = CVAP_SOURCES[vintage]
    csv_path = os.path.join(DEMO_DIR, cfg["csv"])
    if not os.path.exists(csv_path):
        zip_path = os.path.join(DEMO_DIR, cfg["zip"])
        if not os.path.exists(zip_path):
            print(f"cvap[{vintage}]: downloading {cfg['url']} ...")
            req = urllib.request.Request(cfg["url"], headers={"User-Agent": "civitas-build/1.0"})
            with urllib.request.urlopen(req, timeout=600) as r, open(zip_path, "wb") as out_f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    out_f.write(chunk)
        rows = []
        with zipfile.ZipFile(zip_path) as z:
            name = next((n for n in z.namelist() if os.path.basename(n).lower() == "blockgr.csv"), None)
            if name is None:
                raise SystemExit(f"cvap[{vintage}]: no BlockGr.csv in {zip_path}; found {z.namelist()[:12]}")
            with z.open(name) as raw:
                reader = csv.reader(io.TextIOWrapper(raw, encoding="latin-1", newline=""))
                header = [h.strip().lower() for h in next(reader)]
                try:
                    i_geo, i_title = header.index("geoid"), header.index("lntitle")
                    i_cvap = header.index("cvap_est")
                except ValueError:
                    raise SystemExit(f"cvap[{vintage}]: unexpected BlockGr.csv columns: {header}")
                prefix = "1500000US" + POP_STATE_FIPS
                for row in reader:
                    if len(row) <= max(i_geo, i_title, i_cvap) or not row[i_geo].startswith(prefix):
                        continue
                    if row[i_title].strip().lower() != "total":
                        continue
                    try:
                        cvap = max(int(float(row[i_cvap])), 0)
                    except ValueError:
                        cvap = 0
                    rows.append([row[i_geo].split("US", 1)[1], cvap])
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["GEOID", "cvap"])
            w.writerows(rows)
        print(f"cvap[{vintage}]: wrote {len(rows)} block groups to {csv_path}")
    cvap = {}
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            cvap[row["GEOID"]] = max(int(float(row["cvap"])), 0)
    print(f"cvap[{vintage}]: {len(cvap)} block groups, {sum(cvap.values()):,} citizen voting age")
    return cvap


def load_bg_vap_acs(csv_name=None, api_url=None, tag="vap_acs"):
    """Return {block-group GEOID: population 18 and over} from the ACS 5-year (table B01001, sex by age):
    the total minus everyone under 18 (male variables 003-006 and female 027-030).

    Cached as VAP_ACS_CSV (GEOID,pop); otherwise downloaded from the Census API one county at a time.
    Pass csv_name/api_url for another vintage (the 2022 ACS 5-year uses the same 2020 block groups)."""
    csv_path = os.path.join(DEMO_DIR, csv_name or VAP_ACS_CSV)
    if not os.path.exists(csv_path):
        under18 = [f"B01001_{n:03d}E" for n in list(range(3, 7)) + list(range(27, 31))]
        rows = _census_rows(tag, api_url or VAP_ACS_URL, ",".join(["B01001_001E"] + under18), lambda geoid, d: [
            geoid, max(_num(d, "B01001_001E") - sum(_num(d, v) for v in under18), 0)])
        _write_csv(csv_path, ["GEOID", "pop"], rows, tag)
    vap = _read_counts(csv_path, ["pop"])["pop"]
    print(f"{tag}: {len(vap)} rows, {sum(vap.values()):,} people 18+")
    return vap


def allocate_old_bg_population(year, bg_ll):
    """Population of a past census (2010 or 2000) on the 2020 block groups, from census BLOCKS.

    Blocks nest almost entirely inside a single 2020 block group, so each block's population is
    assigned to the 2020 block group containing the block's internal point (a point-in-polygon
    lookup; no area splitting). A point on a boundary or outside every block group falls back to
    the nearest one. Statewide totals are conserved. `bg_ll` is the 2020 block-group GeoDataFrame
    in its native lat/lon CRS with a positional integer index; returns one value per row."""
    import pyogrio

    fname, url = OLD_BLOCK_SHAPES[year]
    path = os.path.join(DEMO_DIR, fname)
    if not os.path.exists(path):
        print(f"population[{year}]: downloading {url} (large, setup-only) ...")
        urllib.request.urlretrieve(url, path)
    t0 = time.time()
    attrs = pyogrio.read_dataframe("zip://" + path, read_geometry=False)
    cols = {c.upper(): c for c in attrs.columns}

    def col(prefix):
        return next(c for u, c in cols.items() if u.startswith(prefix))

    block_id = attrs[col("GEOID") if any(u.startswith("GEOID") for u in cols) else col("BLKIDFP")].astype(str)
    lat = attrs[col("INTPTLAT")].astype(float)
    lon = attrs[col("INTPTLON")].astype(float)
    pop_map = load_bg_population("vap" + year, level="block") if year == "2020" else load_bg_population(year, level="block")
    block_pop = np.array([pop_map.get(g, 0) for g in block_id], dtype=float)
    missing = int(sum(1 for g in block_id if g not in pop_map))
    keep = block_pop > 0
    print(f"population[{year}]: {len(attrs):,} blocks ({int(keep.sum()):,} populated), assigning to 2020 block groups ...")

    bg_idx, n_unmatched = points_to_block_group_index(lon[keep].values, lat[keep].values, bg_ll)
    new_pop = np.zeros(len(bg_ll))
    np.add.at(new_pop, bg_idx, block_pop[keep])
    print(f"population[{year}]: {block_pop.sum():,.0f} in blocks -> {new_pop.sum():,.0f} on 2020 block groups "
          f"({n_unmatched} boundary/offshore points matched to the nearest, "
          f"{missing} blocks missing from the CSV) in {time.time()-t0:.1f}s")
    return new_pop


def points_to_block_group_index(lon, lat, bg_ll):
    """Row of `bg_ll` (the 2020 block groups, native lat/lon, positional index) containing each point.

    A point on a boundary or outside every block group falls back to the nearest one.
    Returns (integer array, number of points that needed the nearest-block-group fallback)."""
    pts = gpd.GeoDataFrame(geometry=gpd.points_from_xy(lon, lat), crs=bg_ll.crs)
    joined = gpd.sjoin(pts, bg_ll[["geometry"]], how="left", predicate="within")
    joined = joined[~joined.index.duplicated(keep="first")].reindex(pts.index)
    bg_idx = joined["index_right"].to_numpy(dtype=float)
    unmatched = np.isnan(bg_idx)
    if unmatched.any():
        near = gpd.sjoin_nearest(
            pts[unmatched].to_crs(EQUAL_AREA_CRS), bg_ll[["geometry"]].to_crs(EQUAL_AREA_CRS), how="left"
        )
        near = near[~near.index.duplicated(keep="first")].reindex(pts.index[unmatched])
        bg_idx[unmatched] = near["index_right"].to_numpy(dtype=float)
    return bg_idx.astype(int), int(unmatched.sum())


def old_bg_transfer(b_geoms):
    """How each 2010 block group splits across the 2020 block groups, the same way precincts and block groups
    convert to each other: overlap area (equal-area CRS), with the people living in each overlap (2020 adults at
    census block points, see overlay_transfer) taking priority where there are any.

    `b_geoms` is the 2020 block groups' equal-area geometries in their fixed row order. Returns
    (2010 block-group GEOIDs, {"pid": 2010 row, "tid": 2020 row, "w": share of that 2010 block group})."""
    if not os.path.exists(BG10_PATH):
        print(f"2010 block groups: downloading {BG10_URL} ...")
        urllib.request.urlretrieve(BG10_URL, BG10_PATH)
    key = _hash_inputs((old_bg_transfer, overlay_areas, transfer_weights, overlay_transfer, locate_points,
                        build_dasymetric_points), ("EQUAL_AREA_CRS",),
                       [BG10_PATH, BG_ZIP_PATH, os.path.join(DEMO_DIR, OLD_BLOCK_SHAPES["2020"][0]),
                        os.path.join(DEMO_DIR, POP_SOURCES["vap2020"]["block_csv"])])
    cache_path = os.path.join(CACHE_DIR, "bg10_to_bg20_%s.npz" % STATE_KEY)
    try:
        with np.load(cache_path, allow_pickle=False) as z:
            if str(z["key"]) == key:
                print(f"2010 block groups -> 2020 block groups: using cached overlay ({len(z['pid']):,} overlaps)")
                return z["geoids"], {"pid": z["pid"], "tid": z["tid"], "w": z["w"]}
    except (OSError, ValueError, KeyError):
        pass
    bg10 = gpd.read_file("zip://" + BG10_PATH).reset_index(drop=True)
    geoids = bg10[next(c for c in bg10.columns if c.upper().startswith("GEOID"))].astype(str).to_numpy()
    bg10 = bg10.to_crs(EQUAL_AREA_CRS)
    bg10["geometry"] = bg10.geometry.make_valid()
    ov = overlay_transfer(list(bg10.geometry.values), b_geoms, "2010 block groups -> 2020 block groups")
    w = transfer_weights(ov["pid"], ov["a"], ov["f"], len(bg10))
    os.makedirs(CACHE_DIR, exist_ok=True)
    np.savez_compressed(cache_path, geoids=geoids, pid=ov["pid"], tid=ov["tid"], w=w, key=np.array(key))
    return geoids, {"pid": ov["pid"], "tid": ov["tid"], "w": w}


def allocate_acs_vap_old_bg(csv_name, api_url, tag, transfer, nbg):
    """ACS 5-year voting-age population (18+) of 2016 or 2018 on the 2020 block groups.

    Those ACS releases are published on 2010 block groups, so each one's figure is split across the 2020 block
    groups it overlaps using old_bg_transfer's weights. Statewide totals are conserved (apart from any 2010
    block group with no overlap at all). `transfer` is old_bg_transfer's result and `nbg` the number of 2020
    block groups; returns one value per 2020 row."""
    geoids, ov = transfer
    acs = load_bg_vap_acs(csv_name, api_url, tag)
    acs_bg = np.array([acs.get(g, 0) for g in geoids], dtype=float)
    new_vap = np.zeros(nbg)
    np.add.at(new_vap, ov["tid"], acs_bg[ov["pid"]] * ov["w"])
    covered = np.zeros(len(geoids), dtype=bool)
    covered[ov["pid"]] = True
    print(f"{tag}: {acs_bg.sum():,.0f} in ACS 2010 block groups -> {new_vap.sum():,.0f} on 2020 block groups "
          f"({acs_bg[~covered].sum():,.0f} in 2010 block groups with no overlap)")
    return new_vap


def build_dasymetric_points(year="2020"):
    """Where California's voters live: census block internal points, weighted by voting-age (18+) population.

    Uses the 2020 blocks (the geography the 2022 and 2024 precincts and today's block groups were drawn on), so
    nothing needs scaling or estimating: every block's weight is its real 2020 count of adults. This replaces plain
    area weighting, which spreads people evenly over empty land and misplaces them badly in large rural block
    groups. Returns (x, y, weight) in the equal-area CRS."""
    import pyogrio

    fname, url = OLD_BLOCK_SHAPES[year]
    path = os.path.join(DEMO_DIR, fname)
    if not os.path.exists(path):
        print(f"dasymetric: downloading {url} (large, setup-only) ...")
        urllib.request.urlretrieve(url, path)
    attrs = pyogrio.read_dataframe("zip://" + path, read_geometry=False)
    cols = {c.upper(): c for c in attrs.columns}

    def col(prefix):
        return next(c for u, c in cols.items() if u.startswith(prefix))

    block_id = attrs[col("GEOID") if any(u.startswith("GEOID") for u in cols) else col("BLKIDFP")].astype(str)
    lat = attrs[col("INTPTLAT")].astype(float).to_numpy()
    lon = attrs[col("INTPTLON")].astype(float).to_numpy()
    pop_map = load_bg_population("vap" + year, level="block") if year == "2020" else load_bg_population(year, level="block")
    pop = np.array([pop_map.get(g, 0) for g in block_id], dtype=float)
    keep = pop > 0
    pts = gpd.GeoDataFrame({"pop": pop[keep]}, geometry=gpd.points_from_xy(lon[keep], lat[keep]), crs="EPSG:4269").to_crs(EQUAL_AREA_CRS)
    x, y = pts.geometry.x.to_numpy(), pts.geometry.y.to_numpy()
    w = pts["pop"].to_numpy()
    print(f"dasymetric: {len(pts):,} populated {year} blocks of {len(attrs):,}, {w.sum():,.0f} {'adults' if year == '2020' else 'people'} "
          f"({sum(1 for g in block_id if g not in pop_map)} blocks missing from the population CSV)")
    return x, y, w


def get_dasymetric_points():
    """Population points (shapely Points array, weights), cached on disk until their inputs change."""
    if "pts" in _DASY:
        return _DASY["pts"]
    key = _hash_inputs((build_dasymetric_points,), ("EQUAL_AREA_CRS",),
                       [os.path.join(DEMO_DIR, OLD_BLOCK_SHAPES["2020"][0]),
                        os.path.join(DEMO_DIR, POP_SOURCES["vap2020"]["block_csv"])])
    path = os.path.join(CACHE_DIR, "dasymetric_%s.npz" % STATE_KEY)
    try:
        with np.load(path, allow_pickle=False) as z:
            if str(z["key"]) == key:
                x, y, w = z["x"], z["y"], z["w"]
                print(f"dasymetric: using cached population points ({len(w):,})")
                _DASY["pts"] = (shapely.points(x, y), w)
                return _DASY["pts"]
    except (OSError, ValueError, KeyError):
        pass
    x, y, w = build_dasymetric_points("2020")
    os.makedirs(CACHE_DIR, exist_ok=True)
    np.savez_compressed(path, x=x, y=y, w=w, key=np.array(key))
    _DASY["pts"] = (shapely.points(x, y), w)
    return _DASY["pts"]


def overlay_transfer(src_geoms, tgt_geoms, label):
    """overlay_areas plus the population living in each overlap: {"pid", "tid", "a" (area), "f" (people)}.
    Feed it to transfer_weights, which prefers `f` and falls back to `a`."""
    import pandas as pd

    inter = overlay_areas(src_geoms, tgt_geoms, label)
    points, pw = get_dasymetric_points()
    s_idx = locate_points(points, src_geoms)
    t_idx = locate_points(points, tgt_geoms)
    ok = (s_idx >= 0) & (t_idx >= 0)
    flows = pd.DataFrame({"pid": s_idx[ok], "tid": t_idx[ok], "f": pw[ok]}).groupby(["pid", "tid"], as_index=False)["f"].sum()
    area = pd.DataFrame({"pid": inter["pid"], "tid": inter["tid"], "a": inter["a"]})
    m = area.merge(flows, on=["pid", "tid"], how="outer")
    m["a"] = m["a"].fillna(0.0)
    m["f"] = m["f"].fillna(0.0)
    has_pop = np.zeros(len(src_geoms), dtype=bool)
    has_pop[m["pid"].to_numpy(dtype=int)[m["f"].to_numpy() > 0]] = True
    print(f"overlay[{label}]: {int(has_pop.sum())} of {len(src_geoms)} source units weighted by population, "
          f"{len(src_geoms) - int(has_pop.sum())} by area (no populated block inside); "
          f"{pw[~ok].sum() / pw.sum() * 100:.3f}% of population points fell outside a unit")
    return {"pid": m["pid"].to_numpy(dtype=int), "tid": m["tid"].to_numpy(dtype=int),
            "a": m["a"].to_numpy(dtype=float), "f": m["f"].to_numpy(dtype=float)}


def load_block_groups():
    """2025 TIGER block groups: (lat/lon frame, valid equal-area copy), in a fixed row order."""
    bg_ll = gpd.read_file("zip://" + BG_ZIP_PATH)
    bg_ll = bg_ll.reset_index(drop=True)
    bg_ll["bgi"] = np.arange(len(bg_ll))
    bg_m = bg_ll.to_crs(EQUAL_AREA_CRS)
    bg_m["geometry"] = bg_m.geometry.make_valid()
    return bg_ll, bg_m


def overlay_cache_path():
    return os.path.join(CACHE_DIR, "overlay_%s.npz" % STATE_KEY)


def records_shape_hash(records):
    """Hash of the precinct shapes, ids, counties and registration. If it is unchanged, results-only updates
    can reuse the cached precinct->block-group overlay instead of redoing the geometry work."""
    h = hashlib.sha256()
    for wkb in shapely.to_wkb(np.array([r["geom"] for r in records], dtype=object)):
        h.update(wkb)
    for r in records:
        h.update(f"{r['county']}|{r['precinct']}|{r['totreg']}".encode("utf-8"))
    return h.hexdigest()


def save_overlay_cache(records, inter, nbg, keep_idx, out, base_fp):
    """Keep the precinct->block-group overlap table and which block groups were kept, so a results-only
    rebuild can allocate new votes to block groups without recomputing the overlay or the demographics."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    np.savez_compressed(
        overlay_cache_path(), pid=inter["pid"], bgi=inter["bgi"], a=inter["a"], f=inter["f"], nbg=np.array(nbg),
        keep_idx=np.array(keep_idx, dtype=int), geoid=np.array([o["precinct"] for o in out]),
        county=np.array([o["county"] for o in out]), geom_hash=np.array(records_shape_hash(records)),
        base_fp=np.array(base_fp))


def load_overlay_cache():
    try:
        with np.load(overlay_cache_path(), allow_pickle=False) as z:
            return {k: z[k] for k in z.files}
    except (OSError, ValueError):
        return None


def interpolate_to_block_groups(records, srcs=None, base_fp=None):
    """Area-weighted allocation of precinct votes onto 2025 TIGER block groups.

    Each precinct's votes are split across the block groups it overlaps in proportion to
    overlapping land area (in an equal-area projection). Weights are normalised per precinct
    so total votes are conserved. This is an estimate: votes are assumed evenly spread
    across each precinct."""
    t0 = time.time()
    n = len(records)
    pg = gpd.GeoDataFrame({"pid": np.arange(n)}, geometry=[r["geom"] for r in records], crs="EPSG:4326").to_crs(EQUAL_AREA_CRS)
    pg["geometry"] = pg.geometry.make_valid()

    bg_ll, bg_m = load_block_groups()
    print(f"interpolate: {n} precincts -> {len(bg_ll)} block groups, overlaying...")

    p_geoms = list(pg.geometry.values)
    b_geoms = list(bg_m.geometry.values)
    drop_bgi = np.array([i for i, g in enumerate(bg_ll["GEOID"]) if g in DROP_BGS], dtype=int)

    def without_dropped(ov):
        if not len(drop_bgi):
            return ov
        keep_rows = ~np.isin(ov["tid"], drop_bgi)
        return {k: v[keep_rows] for k, v in ov.items()}

    ov = without_dropped(overlay_transfer(p_geoms, b_geoms, "precincts -> block groups"))
    inter = {"pid": ov["pid"], "bgi": ov["tid"], "a": ov["a"], "f": ov["f"]}
    pid = inter["pid"]
    bgi = inter["bgi"]
    w = transfer_weights(pid, inter["a"], inter["f"], n)
    covered = np.zeros(n, dtype=bool)
    covered[pid] = True
    print(f"interpolate: overlay done in {time.time()-t0:.1f}s, {int((~covered).sum())} precincts had no overlap")

    nbg = len(bg_ll)
    has_area = np.zeros(nbg, dtype=bool)
    has_area[bgi] = True

    totreg_p = np.array([r["totreg"] for r in records])
    totreg_bg = np.zeros(nbg)
    np.add.at(totreg_bg, bgi, totreg_p[pid] * w)

    bg_geoids = list(bg_ll["GEOID"])
    bg_array = lambda m: np.array([m.get(g, 0) for g in bg_geoids], dtype=float)
    pop_bg = {}
    for src in ("acs", "2020"):
        m = load_bg_population(src)
        pop_bg[src] = bg_array(m)
        miss = sum(1 for g in bg_geoids if g not in m)
        print(f"population[{src}]: {pop_bg[src].sum():,.0f} on 2020 block groups ({miss} block groups missing from the CSV)")
    for src in ("2010", "2000"):
        pop_bg[src] = allocate_old_bg_population(src, bg_ll)
    vap20_map = load_bg_vap_2020()
    extra_pop = {
        "vap_2020": vap20_map,
        "vap_acs": load_bg_vap_acs(),
        "vap_acs22": load_bg_vap_acs(VAP22_CSV, VAP22_URL, "vap_acs22"),
        "cvap_acs": load_bg_cvap("2024"),
        "cvap_acs21": load_bg_cvap("2021"),
    }
    for src, m in extra_pop.items():
        pop_bg[src] = bg_array(m)
        miss = sum(1 for g in bg_geoids if g not in m)
        print(f"population[{src}]: {pop_bg[src].sum():,.0f} on 2020 block groups ({miss} block groups missing)")
    old_bg = old_bg_transfer(b_geoms)
    pop_bg["vap_acs18"] = allocate_acs_vap_old_bg(VAP18_CSV, VAP18_URL, "vap_acs18", old_bg, nbg)
    pop_bg["vap_acs16"] = allocate_acs_vap_old_bg(VAP16_CSV, VAP16_URL, "vap_acs16", old_bg, nbg)

    eth_map = load_bg_ethnicity()
    eth_bg = {field: bg_array(m) for field, m in eth_map.items()}
    edu_map = load_bg_education()
    edu_bg = {field: bg_array(m) for field, m in edu_map.items()}
    age_map = load_bg_age()
    age_bg = {field: bg_array(m) for field, m in age_map.items()}
    origin_map = load_tract_origin()
    tract_of = [g[:11] for g in bg_geoids]
    tract_pop, tract_n = {}, {}
    for t, p in zip(tract_of, pop_bg["acs"]):
        tract_pop[t] = tract_pop.get(t, 0.0) + p
        tract_n[t] = tract_n.get(t, 0) + 1
    tract_share = np.array([(p / tract_pop[t]) if tract_pop[t] > 0 else 1.0 / tract_n[t] for t, p in zip(tract_of, pop_bg["acs"])])
    origin_bg = {field: np.array([m.get(t, 0) for t in tract_of], dtype=float) * tract_share for field, m in origin_map.items()}
    lang_map = load_bg_language()
    lang_bg = {field: bg_array(m) for field, m in lang_map.items()}
    inc_map = load_bg_income()
    inc_bg = {field: bg_array(m) for field, m in inc_map.items()}

    # The 2020 vintage of the same layers (see ETH20_*): each field is kept as "<field>_20".
    eth20_bg = {field: bg_array(m) for field, m in load_bg_ethnicity(ETH20_CSV, ETH20_URL, ETH20_VARS).items()}
    edu20_bg = {field: bg_array(m) for field, m in load_bg_education(EDU20_CSV, EDU20_URL).items()}
    age20_bg = {field: bg_array(m) for field, m in load_bg_age(AGE20_CSV, AGE20_URL, AGE20_TOTAL_VAR, AGE20_VAR_FMT).items()}
    tract_pop20 = {}
    for t, p in zip(tract_of, pop_bg["2020"]):
        tract_pop20[t] = tract_pop20.get(t, 0.0) + p
    tract_share20 = np.array([(p / tract_pop20[t]) if tract_pop20[t] > 0 else 1.0 / tract_n[t] for t, p in zip(tract_of, pop_bg["2020"])])
    origin20_map = load_tract_origin(ORIGIN20_CSV, ORIGIN20_URL)
    origin20_bg = {field: np.array([m.get(t, 0) for t in tract_of], dtype=float) * tract_share20 for field, m in origin20_map.items()}
    lang20_bg = {field: bg_array(m) for field, m in load_bg_language(LANG20_CSV, LANG20_URL).items()}
    inc20_bg = {field: bg_array(m) for field, m in load_bg_income(INC20_CSV, INC20_URL).items()}
    housing_bg = {field: bg_array(m) for field, m in load_bg_housing().items()}
    housing20_bg = {field: bg_array(m) for field, m in load_bg_housing(HOUSING20_CSV, HOUSING20_URL, YB_MIDS20).items()}

    w_rev = transfer_weights(bgi, inter["a"], inter["f"], len(bg_ll))

    def spread(label, field, arr, note=""):
        """Move a block-group quantity onto the precincts by the overlap weights and store it on each record."""
        pop_p = np.bincount(pid, weights=arr[bgi] * w_rev, minlength=n)
        for r, v in zip(records, pop_p.tolist()):
            r[field] = v
        print(f"{label}: {arr.sum():,.0f} in block groups -> {pop_p.sum():,.0f} in precincts{note}")

    for src, field in POP_FIELDS.items():
        spread(f"population[{src}]", field, pop_bg[src],
               f" ({pop_bg[src][~has_area].sum():,.0f} in block groups with no precinct overlap)")
    for label, arrs in (("ethnicity", eth_bg), ("education", edu_bg), ("origin", origin_bg), ("language", lang_bg),
                        ("age", age_bg), ("income", {f: a for f, a in inc_bg.items() if f != "inc_med"})):
        for field, arr in arrs.items():
            spread(f"{label}[{field}]", field, arr)
    for label, arrs in (("ethnicity", eth20_bg), ("education", edu20_bg), ("origin", origin20_bg), ("language", lang20_bg),
                        ("age", age20_bg), ("income", {f: a for f, a in inc20_bg.items() if f != "inc_med"}),
                        ("housing", {f: a for f, a in housing20_bg.items() if f != "hv_med"})):
        for field, arr in arrs.items():
            spread(f"{label}20[{field}]", field + "_20", arr)
    for field, arr in housing_bg.items():
        if field != "hv_med":
            spread(f"housing[{field}]", field, arr)

    def spread_median(med, weight, field):
        """A median per block group becomes a precinct's average of those medians, weighted by households (or homes)."""
        has_med = med > 0
        med_w = np.zeros(n)
        med_hh = np.zeros(n)
        np.add.at(med_w, pid, (med * weight)[bgi] * w_rev)
        np.add.at(med_hh, pid, np.where(has_med, weight, 0.0)[bgi] * w_rev)
        for k, r in enumerate(records):
            r[field] = float(med_w[k] / med_hh[k]) if med_hh[k] > 0 else 0.0
        print(f"median[{field}]: {int((med_hh > 0).sum()):,} of {n:,} precincts got a median")
    spread_median(inc_bg["inc_med"], inc_bg["inc_total"], "inc_med")
    spread_median(inc20_bg["inc_med"], inc20_bg["inc_total"], "inc_med_20")
    spread_median(housing_bg["hv_med"], housing_bg["own_occ"], "hv_med")
    spread_median(housing20_bg["hv_med"], housing20_bg["own_occ"], "hv_med_20")

    race_bg = bg_race_votes(bg_geoids, list(RACES))   # the votes were allocated onto the block groups by CaliforniaData

    fips_to_county = {r["countyfp"][-3:]: r["county"] for r in records}
    geoids, county_fps, geoms = bg_ll["GEOID"].tolist(), bg_ll["COUNTYFP"].tolist(), bg_ll.geometry.values
    totreg_l = np.rint(totreg_bg).tolist()
    cols = {}
    for fields, source in ((dict(zip(POP_FIELDS.values(), (pop_bg[s] for s in POP_FIELDS))), None), (eth_bg, ETH_VARS),
                           (edu_bg, EDU_FIELDS), (age_bg, AGE_FIELDS), (lang_bg, LANG_FIELDS),
                           (origin_bg, ORIGIN_FIELDS), (inc_bg, INC_FIELDS), (housing_bg, HOUSING_FIELDS)):
        cols.update({f: fields[f].tolist() for f in (source or fields)})
    for arrs in (eth20_bg, edu20_bg, age20_bg, lang20_bg, origin20_bg, inc20_bg, housing20_bg):
        cols.update({f + "_20": a.tolist() for f, a in arrs.items()})
    race_l = {rk: {f: race_bg[rk][f].tolist() for f in ("dem", "rep", "other")} for rk in RACES}
    out = []
    keep_idx = []
    for i, geoid in enumerate(geoids):
        if geoid in DROP_BGS or (not has_area[i] and geoid not in KEEP_WATER_BGS):
            continue
        county = fips_to_county.get(county_fps[i])
        if county is None:
            continue
        keep_idx.append(i)
        out.append({"precinct": geoid, "unique_id": geoid, "county": county, "totreg": totreg_l[i],
                    **{f: c[i] for f, c in cols.items()}, "geom": geoms[i],
                    "races": {rk: {f: v[i] for f, v in sides.items()} for rk, sides in race_l.items()}})
    print(f"interpolate: {len(out)} block groups kept in {time.time()-t0:.1f}s")
    save_overlay_cache(records, inter, nbg, keep_idx, out, base_fp)
    return out


def load_raw_blocks():
    """The 2020 census block outlines (lon/lat) and their GEOIDs, read once per run."""
    if "geoms" in _BLOCKS_RAW:
        return _BLOCKS_RAW["ids"], _BLOCKS_RAW["geoms"]
    import pyogrio

    fname, url = OLD_BLOCK_SHAPES["2020"]
    path = os.path.join(DEMO_DIR, fname)
    if not os.path.exists(path):
        print(f"blocks: downloading {url} (large, setup-only) ...")
        urllib.request.urlretrieve(url, path)
    t0 = time.time()
    df = pyogrio.read_dataframe("zip://" + path)
    cols = {c.upper(): c for c in df.columns}
    id_col = next(c for u, c in cols.items() if u.startswith("GEOID"))
    ids = df[id_col].astype(str).to_numpy()
    geoms = np.asarray(df.geometry.values, dtype=object)
    print(f"blocks: read {len(ids):,} 2020 census blocks in {time.time()-t0:.0f}s")
    _BLOCKS_RAW["ids"], _BLOCKS_RAW["geoms"] = ids, geoms
    return ids, geoms


def result_years():
    """Race groups, in display order: each election year is rebuilt as one unit."""
    years = []
    for meta in RACE_META.values():
        if meta["year"] not in years:
            years.append(meta["year"])
    return years


def race_keys_for(years):
    return [k for k, m in RACE_META.items() if m["year"] in years]


def group_fingerprint(year):
    """Hash of one year's results: its formatted files, the code that reads them, and its race settings."""
    keys = race_keys_for([year])
    files = sorted(glob.glob(os.path.join(FORMATTED_DIR, year, "*")))
    h = hashlib.sha256()
    h.update(_hash_inputs((extract_records, bg_race_votes, _read_votes, _race_arrays),
                          ("STATE_KEY", "STATE_KEY_BG", "BUILD_BLOCK_GROUPS", "OUTPUT_FORMAT_VERSION"), files).encode("utf-8"))
    h.update(json.dumps({k: [RACES[k], RACE_META[k]] for k in keys}, sort_keys=True, default=str).encode("utf-8"))
    return h.hexdigest()


# OMB statistical areas (July 2023 delineation) listed at https://en.wikipedia.org/wiki/California_statistical_areas ;
# a county is wholly inside one. JavaScript for the page: county -> [metro or micro area, 'm' metropolitan / 'u' micropolitan ('' for neither)].
STATE_AREAS_JS = r"""(function() {
    var SFO = 'San Francisco-Oakland-Fremont';
    return {
      'Alameda': [SFO, 'm'], 'Alpine': ['Gardnerville Ranchos', 'u'], 'Amador': ['', ''],
      'Butte': ['Chico', 'm'], 'Calaveras': ['', ''], 'Colusa': ['', ''],
      'Contra Costa': [SFO, 'm'], 'Del Norte': ['Crescent City', 'u'], 'El Dorado': ['Sacramento-Roseville-Folsom', 'm'],
      'Fresno': ['Fresno', 'm'], 'Glenn': ['', ''], 'Humboldt': ['Eureka-Arcata', 'u'],
      'Imperial': ['El Centro', 'm'], 'Inyo': ['Bishop', 'u'], 'Kern': ['Bakersfield-Delano', 'm'],
      'Kings': ['Hanford-Corcoran', 'm'], 'Lake': ['Clearlake', 'u'], 'Lassen': ['Susanville', 'u'],
      'Los Angeles': ['Los Angeles-Long Beach-Anaheim', 'm'], 'Madera': ['Fresno', 'm'], 'Marin': [SFO, 'm'],
      'Mariposa': ['', ''], 'Mendocino': ['Ukiah', 'u'], 'Merced': ['Merced', 'm'],
      'Modoc': ['', ''], 'Mono': ['', ''], 'Monterey': ['Salinas', 'm'],
      'Napa': ['Napa', 'm'], 'Nevada': ['Truckee-Grass Valley', 'u'], 'Orange': ['Los Angeles-Long Beach-Anaheim', 'm'],
      'Placer': ['Sacramento-Roseville-Folsom', 'm'], 'Plumas': ['', ''], 'Riverside': ['Riverside-San Bernardino-Ontario', 'm'],
      'Sacramento': ['Sacramento-Roseville-Folsom', 'm'], 'San Benito': ['San Jose-Sunnyvale-Santa Clara', 'm'],
      'San Bernardino': ['Riverside-San Bernardino-Ontario', 'm'], 'San Diego': ['San Diego-Chula Vista-Carlsbad', 'm'],
      'San Francisco': [SFO, 'm'], 'San Joaquin': ['Stockton', 'm'], 'San Luis Obispo': ['San Luis Obispo-Paso Robles', 'm'],
      'San Mateo': [SFO, 'm'], 'Santa Barbara': ['Santa Maria-Santa Barbara', 'm'], 'Santa Clara': ['San Jose-Sunnyvale-Santa Clara', 'm'],
      'Santa Cruz': ['Santa Cruz-Watsonville', 'm'], 'Shasta': ['Redding', 'm'], 'Sierra': ['', ''],
      'Siskiyou': ['', ''], 'Solano': ['Vallejo', 'm'], 'Sonoma': ['Santa Rosa-Petaluma', 'm'],
      'Stanislaus': ['Modesto', 'm'], 'Sutter': ['Yuba City', 'm'], 'Tehama': ['Red Bluff', 'u'],
      'Trinity': ['', ''], 'Tulare': ['Visalia', 'm'], 'Tuolumne': ['Sonora', 'u'],
      'Ventura': ['Oxnard-Thousand Oaks-Ventura', 'm'], 'Yolo': ['Sacramento-Roseville-Folsom', 'm'], 'Yuba': ['Yuba City', 'm']
    };
  })()"""
