"""ColoradoData: turns Colorado's raw election files into Civitas's one standard format (the same one as NevadaData). Run it by itself
whenever the raw files change (it is not part of the build):

    python ColoradoData.py                     every year
    python ColoradoData.py 2024 2018           only those years
    python ColoradoData.py --county=Denver --county="El Paso"   only those counties' CSV files; the others are left as they are

Reads   Election Info/Raw Data/Colorado/...
Writes  Election Info/Formatted Data/Colorado/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   the election's own precinct map, lon/lat (EPSG:4326): prec_id, prec_name, county,
                                                     countyfp, totreg (2024: the Redistricting Data Hub map; 2016-2020: the VEST map of that election; 2022: assembled from several maps, see below; their votes are not used)
            candidates.csv                           contest, district, candidate id, name, party, incumbent, votes (statewide total)
            <County>_precincts.csv                   votes in the election's own precincts
            <County>_precincts_2024map.csv           the same votes on the 2024 precincts, the app's precinct layer (2024: the same file)
            <County>_blockgroups.csv                 the same votes moved onto the 2025 census block groups (GEOID)
Every CSV is long: Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes; rows without votes are left out.
Contests: PRS (president), USS (U.S. Senate), GOV (governor), ATG (attorney general), SOS (secretary of state), TRS (treasurer), RGT (CU
Regent at large), CNG (U.S. House), SEN (State Senate), HSE (State House); district is two digits. Each year has the ones on its ballot:
2016 PRS USS RGT, 2018 GOV ATG SOS TRS RGT, 2020 PRS USS, 2022 USS GOV ATG SOS TRS, 2024 PRS RGT, and CNG/SEN/HSE every year.
Candidate ID = contest + party code + number (CNGDEM01); only unique together with contest and district.
Skipped on purpose: ballot measures, judges, the CU Regent district races, State Board of Education, district attorneys and the regional
transit district.

Where the data comes from:
  results     `<year> Precinct.csv` (one row per candidate and precinct; the precinct's 10-digit number is the map's COLO_PREC / PRECINCT) and
              `<year> County.csv` (the same by county: it is the official total the layers are checked against).
  parties     the `candidate_party_name` column of those files.
  maps        2024: only the shapes of the Redistricting Data Hub zip co_2024_gen_prec.zip. 2016, 2018, 2020: only the shapes of the VEST
              zips co_2016.zip, co_2018.zip, co_2020.zip. No map's own vote columns are read.
              2022 has no map of its own: the 2024 map's shapes serve every county whose 2022 precinct numbers are on it, and Arapahoe
              (where 54 precincts changed their district prefix or were redrawn) is rebuilt from Arapahoe County's own 2022 precinct
              map, the vector PDF `48x24 Precinct Map.pdf` (its lines are read straight out of the file and laid on the county's
              coordinates). Fremont and Prowers merged their precincts before 2024, so their 2022 precincts take the shapes of the VEST 2020 map
              (the same 30 and 13 precincts; see USE_2020_MAP), and so do the 14 Arapahoe precincts that are on neither the January 2022 map nor
              the 2024 map (their 2022 votes are 0.67-0.99 of their 2020 votes, so they are the same precincts). Only a 2022 precinct that is
              on none of these maps gets its whole county as its shape, so its votes are spread over the county in proportion to
              voting-age population.
An older election's votes are moved onto the 2024 precincts: a precinct with the same shape on both maps is copied, the others are
allocated by overlap. Votes are moved to the block groups the way the app always did: in proportion to the voting-age population living in each overlap."""
import os
import sys
import time

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "Colorado")
ELECTION_DIR = RAW_DIR
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "Colorado")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "Colorado")
EQUAL_AREA_CRS = "EPSG:5070"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_08_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_08_tabblock20.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "co_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block
DROP_BGS = ()   # no offshore block groups in Colorado
ZIP_PATH = os.path.join(RAW_DIR, "co_2024_gen_prec.zip")
YEARS = ["2024", "2022", "2020", "2018", "2016"]   # newest first: the order the years are listed in the app
BASE_YEAR = "2024"   # the app's precinct map
ALL_FOLDER = "co_2024_gen_all_prec"
# Counties whose 2022 precinct numbers are not the 2024 map's: they merged their precincts before 2024 (Fremont 30 -> 20, Prowers 13 -> 5), so
# 2024 precinct 001 is not 2022's 001 even though the ids match (Prowers 001 has about 250 votes in 2022 and 1,100 in 2024). Their 2022
# precincts are the ones of the VEST 2020 map instead (same 30 and 13 precincts: 2022 votes are 0.67-0.92 of 2020's in every one; Fremont only
# changed the first digits of the ids), matched by county and the precinct number at the end of the id.
USE_2020_MAP = ("Fremont", "Prowers")
ARAPAHOE_PDF = os.path.join(RAW_DIR, "48x24 Precinct Map.pdf")   # Arapahoe County's 2022 precinct map (Resolution 22-044, Jan. 25, 2022): a vector PDF
EXACT_IOU = 0.98   # an older precinct whose shape overlaps a 2024 precinct by at least this share of their union is the same precinct


def _results_csv(year, kind):
    return os.path.join(RAW_DIR, f"{year} {kind}.csv")   # kind: "Precinct" or "County"

COUNTIES = {
    "001": "Adams", "003": "Alamosa", "005": "Arapahoe", "007": "Archuleta", "009": "Baca", "011": "Bent", "013": "Boulder",
    "014": "Broomfield", "015": "Chaffee", "017": "Cheyenne", "019": "Clear Creek", "021": "Conejos", "023": "Costilla",
    "025": "Crowley", "027": "Custer", "029": "Delta", "031": "Denver", "033": "Dolores", "035": "Douglas", "037": "Eagle",
    "039": "Elbert", "041": "El Paso", "043": "Fremont", "045": "Garfield", "047": "Gilpin", "049": "Grand", "051": "Gunnison",
    "053": "Hinsdale", "055": "Huerfano", "057": "Jackson", "059": "Jefferson", "061": "Kiowa", "063": "Kit Carson", "065": "Lake",
    "067": "La Plata", "069": "Larimer", "071": "Las Animas", "073": "Lincoln", "075": "Logan", "077": "Mesa", "079": "Mineral",
    "081": "Moffat", "083": "Montezuma", "085": "Montrose", "087": "Morgan", "089": "Otero", "091": "Ouray", "093": "Park",
    "095": "Phillips", "097": "Pitkin", "099": "Prowers", "101": "Pueblo", "103": "Rio Blanco", "105": "Rio Grande", "107": "Routt",
    "109": "Saguache", "111": "San Juan", "113": "San Miguel", "115": "Sedgwick", "117": "Summit", "119": "Teller",
    "121": "Washington", "123": "Weld", "125": "Yuma",
}
_COUNTY_BY_LOWER = {v.lower(): v for v in COUNTIES.values()}
CHECK_CONTESTS = ("PRS", "USS", "GOV", "ATG", "SOS", "TRS", "RGT", "CNG", "SEN", "HSE")
DISTRICT_CONTESTS = ("CNG", "SEN", "HSE")
# office name in the results files -> contest code (the Regent of the University of Colorado is a statewide race only when its
# district type is "State"; the Regents of a district are skipped)
OFFICE_CONTEST = {"President": "PRS", "United States Senator": "USS", "Governor": "GOV", "Attorney General": "ATG", "Secretary of State": "SOS",
                  "State Treasurer": "TRS", "United States Congressperson": "CNG", "State Senate": "SEN", "State Representative": "HSE"}
TOTAL_CONTESTS = ("PRS", "USS", "GOV", "RGT")   # the contests whose totals are printed
TICKET_CONTESTS = ("PRS", "GOV")   # the president and the governor run on a ticket ("Jared Polis and Dianne Primavera"): shown by the first name
REGENT_OFFICE = "Regent of the University of Colorado"
TOTAL_ROWS = ("Total Votes Cast", "Total Ballots Cast")
PARTY_FULL = {"DEM": "Democratic", "REP": "Republican", "LBT": "Libertarian", "GRN": "Green", "IND": "Independent", "UNA": "Unaffiliated",
              "NPA": "No Party Affiliation", "UPC": "Unity Party of Colorado", "AVP": "Approval Voting", "ACP": "American Constitution",
              "ASP": "American Solidarity", "SLP": "Socialist Labor", "FWD": "Forward", "CCP": "Colorado Center", "VPA": "Veterans Party of America",
              "IAP": "Independent American", "PRO": "Prohibition", "SWP": "Socialist Workers", "PSL": "Socialism/Liberation", "ALL": "Alliance",
              "PRG": "Progressive", "SEP": "Socialist Equality", "SPU": "Socialist Party USA", "NUT": "Nutrition", "AMP": "America's Party",
              "ADP": "American Delta", "IPC": "Independent People of Colorado", "KFP": "Kotlikoff for President",
              "NRP": "Nonviolent Resistance/Pacifist", "OTH": "Other"}   # the names ColoradoMain knows
# party name in the results files -> party code (the few tickets the state lists under two parties are shown under the first)
_PARTY_CODES = {**{v: k for k, v in PARTY_FULL.items()}, "Unaffiliated/Republican": "UNA", "Unaffiliated/Libertarian": "UNA",
                "Unaffiliated/No Party Affiliation": "UNA", "Green/Democratic": "GRN"}


def say(msg):
    print(msg, flush=True)


def _clean(s):
    return " ".join(str(s).split())


def _district(d):
    d = str(d).strip()
    return "%02d" % int(d) if d.isdigit() else d


def _countyfp(name):
    code = next((k for k, v in COUNTIES.items() if v == name), "")
    return "08" + code if code else ""


def _canonical_county(name):
    c = _clean(name)
    return _COUNTY_BY_LOWER.get(c.lower(), c)


# ---- the results files --------------------------------------------------------------------------------------------------------
def _read_results(path, by_precinct):
    """One results file as a frame (unit, county, contest, district, name, party, votes), the contests this app shows only, summed.
    The unit is the precinct's ten-digit number in the precinct file (its county is in hierarchy_division_name_1) and the county in the
    county file (`by_precinct` False); both name it in division_name."""
    cols = ["office_name", "district_type", "district_name", "candidate_name", "candidate_party_name", "votes", "division_name",
            "hierarchy_division_name_1"]
    df = pd.read_csv(path, usecols=cols, dtype=str, keep_default_na=False)
    office, dtype = df["office_name"], df["district_type"]
    contest = np.select([office.eq(k) for k in OFFICE_CONTEST] + [office.eq(REGENT_OFFICE) & dtype.eq("State")],
                        list(OFFICE_CONTEST.values()) + ["RGT"], default="")
    df["contest"] = contest
    df = df[(df["contest"] != "") & ~df["candidate_name"].isin(TOTAL_ROWS) & (df["candidate_name"].str.strip() != "")].copy()
    df["district"] = np.where(df["contest"].isin(DISTRICT_CONTESTS), df["district_name"].map(_district), "")
    df["name"] = df["candidate_name"].map(_clean)
    tix = df["contest"].isin(TICKET_CONTESTS)
    df.loc[tix, "name"] = df.loc[tix, "name"].str.split(" and ").str[0]   # a ticket is shown by its first name
    df["party"] = df["candidate_party_name"].map(_clean)
    df["votes"] = pd.to_numeric(df["votes"].str.replace(",", ""), errors="coerce").fillna(0)
    df["unit"] = df["division_name"].map(_clean)
    df["county"] = (df["hierarchy_division_name_1"] if by_precinct else df["unit"]).map(_canonical_county)
    return df.groupby(["unit", "county", "contest", "district", "name", "party"], as_index=False)["votes"].sum()


# ---- the standard-format pieces -----------------------------------------------------------------------------------------------
def party3(party):
    return _PARTY_CODES.get(_clean(party or ""), "OTH")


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
            self.rows.append((contest, district, self.ids[key], name, PARTY_FULL[p3], 0))
        return self.ids[key]

    def frame(self):
        return pd.DataFrame(self.rows, columns=["contest", "district", "cid", "candidate", "party", "incumbent"])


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


def _shapes_2024():
    """The RDH 2024 precinct map as (frame lon/lat, the results files' precinct number of each shape). Only its shapes and names are used."""
    gdf = gpd.read_file("zip://%s!%s/%s.shp" % (ZIP_PATH, ALL_FOLDER, ALL_FOLDER)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [_canonical_county(c) for c in gdf["County"]]
    frame = gpd.GeoDataFrame({"prec_id": gdf["UNIQUE_ID"].astype(str).to_numpy(), "prec_name": gdf["PRECINCT"].astype(str).map(_clean).to_numpy(),
                              "county": county, "countyfp": [_countyfp(c) for c in county], "totreg": 0.0},
                             geometry=gdf.geometry.values, crs="EPSG:4326")
    return frame, gdf["COLO_PREC"].astype(str).map(_clean).to_numpy()


def _vest_shapes(year):
    """VEST's precinct map of 2016, 2018 or 2020 as (frame lon/lat, the results files' precinct number of each shape): its PRECINCT field is
    the same ten-digit number the results files use. Only its shapes and names are used."""
    gdf = gpd.read_file("zip://%s!co_%s.shp" % (os.path.join(RAW_DIR, f"co_{year}.zip"), year)).to_crs("EPSG:4326")
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].reset_index(drop=True)
    gdf["geometry"] = gdf.geometry.make_valid()
    county = [COUNTIES.get(str(c).strip()[-3:], "") for c in gdf["COUNTYFP"]]
    frame = gpd.GeoDataFrame({"prec_id": gdf["PRECINCT"].astype(str).map(_clean).to_numpy(), "prec_name": gdf["NAME"].astype(str).map(_clean).to_numpy(),
                              "county": county, "countyfp": [_countyfp(c) for c in county], "totreg": 0.0},
                             geometry=gdf.geometry.values, crs="EPSG:4326")
    return frame, frame["prec_id"].to_numpy()


def _fit_affine(src, dst):
    """Least-squares affine map (3x2) from src points to dst points, dropping the pairs that do not fit, a few rounds."""
    src, dst = np.asarray(src, float), np.asarray(dst, float)
    keep = np.ones(len(src), bool)
    mat = None
    for _ in range(8):
        mat = np.linalg.lstsq(np.c_[src[keep], np.ones(keep.sum())], dst[keep], rcond=None)[0]
        res = np.linalg.norm(np.c_[src, np.ones(len(src))] @ mat - dst, axis=1)
        keep = res < max(np.median(res[keep]) * 3, 50.0)
    return mat, int(keep.sum()), float(np.median(res[keep]))


def _arapahoe_2022_shapes(rdh):
    """Arapahoe County's 2022 precincts from its own PDF map: {three-digit precinct number: polygon in lon/lat}, {} when the PDF is missing.
    `rdh` is the 2024 map (frame lon/lat with county, prec_name): its Arapahoe precincts that kept their number and shape pin the PDF's
    page coordinates to State Plane (EPSG:2232) feet; the precinct lines are the magenta paths of the PDF, polygonised, and each shape is
    named by the magenta number label inside it. The page has the county's main map and a second, smaller-scale panel for the east."""
    if not os.path.exists(ARAPAHOE_PDF):
        say(f"  {ARAPAHOE_PDF} not found: Arapahoe's changed 2022 precincts are spread over the county")
        return {}
    import pymupdf
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import polygonize, unary_union
    page = pymupdf.open(ARAPAHOE_PDF)[0]
    lines = []
    for path in page.get_drawings():
        col = path.get("color")
        if not col or tuple(round(v, 2) for v in col) != (1.0, 0.0, 0.77):   # the precinct lines (width 3)
            continue
        pts = []
        for it in path["items"]:
            if it[0] in ("l", "c"):
                if not pts:
                    pts.append((it[1].x, it[1].y))
                pts.append((it[2].x, it[2].y) if it[0] == "l" else (it[4].x, it[4].y))
        if len(pts) > 1:
            lines.append(LineString(pts))
    polys = list(polygonize(unary_union(lines)))
    labels = [(sp["text"].strip(), ((sp["bbox"][0] + sp["bbox"][2]) / 2, (sp["bbox"][1] + sp["bbox"][3]) / 2))
              for b in page.get_text("dict")["blocks"] if b["type"] == 0 for ln in b["lines"] for sp in ln["spans"]
              if sp["color"] == 0xE600A9 and sp["size"] > 12 and sp["text"].strip().isdigit()]   # the magenta precinct numbers
    owner = {}   # precinct number -> indexes of the polygons holding its label
    for text, (x, y) in labels:
        pt = Point(x, y)
        for i, pl in enumerate(polys):
            if pl.contains(pt):
                owner.setdefault(text.lstrip("0"), set()).add(i)
    arap = rdh[rdh["county"] == "Arapahoe"]
    ref = {str(n).lstrip("0"): g for n, g in zip(arap["prec_name"], arap.to_crs("EPSG:2232").geometry.values)}
    out = {}
    panel_x = page.rect.width * 0.8565   # the east panel is the right-hand strip of the page
    for name, pick in (("main map", lambda x: x < panel_x), ("east panel", lambda x: x >= panel_x)):
        src, dst, mine = [], [], {}
        for num, idx in owner.items():
            for i in idx:
                c = polys[i].centroid
                if pick(c.x):
                    mine.setdefault(num, []).append(i)
                    if num in ref:
                        src.append((c.x, c.y))
                        dst.append((ref[num].centroid.x, ref[num].centroid.y))
        if len(src) < 3:
            continue
        mat, n_ok, med = _fit_affine(src, dst)
        say(f"  Arapahoe 2022 PDF, {name}: {len(mine)} precincts, {n_ok} of {len(src)} anchor points fit (median error {med:.1f} ft)")
        if med > 25:
            say("    the fit is poor: this part of the PDF is not used")
            continue
        for num, idx in mine.items():
            parts = [Polygon(np.c_[np.array(polys[i].exterior.coords), np.ones(len(polys[i].exterior.coords))] @ mat) for i in idx]
            out.setdefault(num, []).extend(parts)
    shapes = gpd.GeoSeries([shapely.union_all(v).buffer(0) for v in out.values()], index=list(out), crs="EPSG:2232").to_crs("EPSG:4326")
    return dict(zip(shapes.index, shapes.values))


def _shapes_2022(units):
    """2022 has no map of its own. `units` is a frame (unit, county) of the precincts in the 2022 results. Each gets the 2024 map's shape of
    the same number, or for Arapahoe the shape in the county's own 2022 PDF map; a precinct with neither gets its whole county."""
    base, colo = _shapes_2024()
    by_id = dict(zip(colo, range(len(base))))
    by_number = {}   # (county, precinct number at the end of the id) -> the 2024 shapes with it; only used when there is exactly one
    for i, (c, cid) in enumerate(zip(base["county"], colo)):
        by_number.setdefault((c, cid[-3:]), []).append(i)
    pdf = _arapahoe_2022_shapes(base)
    v20, _ = _vest_shapes("2020")
    map2020 = {(c, i[-3:].lstrip("0")): g for c, i, g in zip(v20["county"], v20["prec_id"], v20.geometry.values)}   # by county and precinct number
    county_shape = {c: shapely.union_all(list(g.geometry.values)) for c, g in base.groupby("county")}
    rows, geoms, how = [], [], {"2024 map": 0, "Arapahoe PDF": 0, "2020 map": 0, "whole county": 0}
    for unit, county in zip(units["unit"], units["county"]):
        num = unit[-3:].lstrip("0")
        if county == "Arapahoe" and num in pdf:
            geom, kind = pdf[num], "Arapahoe PDF"
        elif county in USE_2020_MAP and (county, num) in map2020:
            geom, kind = map2020[(county, num)], "2020 map"
        elif unit in by_id and county not in USE_2020_MAP:
            geom, kind = base.geometry.values[by_id[unit]], "2024 map"
        elif len(by_number.get((county, unit[-3:]), ())) == 1 and county not in USE_2020_MAP:   # the same number with other district digits in the id (Pueblo's 118)
            geom, kind = base.geometry.values[by_number[(county, unit[-3:])][0]], "2024 map"
        elif (county, num) in map2020:   # a precinct that is on neither the 2022 nor the 2024 map but was on the 2020 one (14 in Arapahoe)
            geom, kind = map2020[(county, num)], "2020 map"
        elif county in county_shape:
            geom, kind = county_shape[county], "whole county"
        else:
            continue
        how[kind] += 1
        rows.append((unit, "Precinct " + unit[-3:], county, _countyfp(county), 0.0))
        geoms.append(geom)
    say("  2022 precinct shapes: " + ", ".join(f"{v:,} from the {k}" for k, v in how.items()))
    frame = gpd.GeoDataFrame(rows, columns=["prec_id", "prec_name", "county", "countyfp", "totreg"], geometry=geoms, crs="EPSG:4326")
    return frame, frame["prec_id"].to_numpy()


def read_year(year):
    """(shapes lon/lat, votes long frame, candidate frame, official county totals) of one election."""
    t0 = time.time()
    prec = _read_results(_results_csv(year, "Precinct"), True)
    cnty = _read_results(_results_csv(year, "County"), False)
    say(f"{year}: {prec['unit'].nunique():,} results precincts, {cnty['unit'].nunique()} results counties")
    reg = Registry()
    both = pd.concat([prec, cnty])
    total = both.groupby(["contest", "district", "name"])["votes"].transform("sum")
    prec, cnty = prec[total.iloc[:len(prec)].to_numpy() > 0], cnty[total.iloc[len(prec):].to_numpy() > 0]   # a candidate with no votes is left out
    keys = pd.concat([prec, cnty])[["contest", "district", "name", "party"]].drop_duplicates(["contest", "district", "name"])
    sums = both.groupby(["contest", "district", "name"])["votes"].sum()   # a party's candidates are numbered by votes, the one with most first
    keys = keys.assign(rank=np.select([keys["party"].eq("Democratic"), keys["party"].eq("Republican")], [0, 1], default=2),
                       votes=[sums[(c, d, n)] for c, d, n in zip(keys["contest"], keys["district"], keys["name"])])
    for r in keys.sort_values(["contest", "district", "rank", "votes", "name"], ascending=[True, True, True, False, True]).itertuples(index=False):
        reg.cid(r.contest, r.district, r.name, r.party)

    def with_cid(df):
        df = df.copy()
        df["cid"] = [reg.ids[(c, d, n)] for c, d, n in zip(df["contest"], df["district"], df["name"])]
        return df
    prec, cnty = with_cid(prec), with_cid(cnty)
    if year == BASE_YEAR:
        shapes, colo_prec = _shapes_2024()
    elif year == "2022":
        shapes, colo_prec = _shapes_2022(prec[["unit", "county"]].drop_duplicates("unit"))
    else:
        shapes, colo_prec = _vest_shapes(year)
    id_of = dict(zip(colo_prec, shapes["prec_id"]))
    prec["unit_id"] = prec["unit"].map(id_of)
    lost = prec[prec["unit_id"].isna()]["votes"].sum()
    missing = prec[prec["unit_id"].isna()]["unit"].nunique()
    prec = prec.dropna(subset=["unit_id"])
    votes = prec.rename(columns={"unit_id": "unit_key"}).groupby(["unit_key", "contest", "district", "cid"], as_index=False)["votes"].sum()
    votes = votes.rename(columns={"unit_key": "unit"})
    votes = votes[votes["votes"] != 0]
    ref = cnty.groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()
    say(f"{year}: {len(shapes):,} shapes, {votes['unit'].nunique():,} with votes; {votes['votes'].sum():,.0f} votes placed, {lost:,.0f} "
        f"(all races) in {missing} results precincts with no shape, in {time.time() - t0:.0f}s")
    return shapes, votes, reg.frame(), ref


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
    county = bg["COUNTYFP"].astype(str).str[-3:].map(COUNTIES)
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

    p24_ll = shapes.reset_index(drop=True) if year == BASE_YEAR else _shapes_2024()[0].reset_index(drop=True)
    ids24 = p24_ll["prec_id"].astype(str).to_numpy()
    geoids, bg_county, b_geoms, drop = bg
    shapes_m = shapes.reset_index(drop=True).to_crs(EQUAL_AREA_CRS)   # this election's own precincts
    src_ids = shapes_m["prec_id"].to_numpy()
    votes = native
    if counties:   # only the chosen counties' precincts need moving (the overlay is the slow part)
        pick = shapes_m["county"].isin(counties).to_numpy()
        shapes_m, src_ids = shapes_m[pick], src_ids[pick]
        votes = votes[votes["unit"].isin(set(src_ids))]
    src_geoms = [_only_polygons(g) for g in shapes_m.geometry.make_valid().values]
    if year == BASE_YEAR:
        m24 = votes   # the 2024 map is the app's precinct layer: the votes sit on it exactly
    else:
        p24_geoms = [_only_polygons(g) for g in p24_ll.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values]
        ov = common.fd_overlay_transfer(src_geoms, p24_geoms, f"{year} precincts -> 2024 precincts", points)
        same = _same_shape_rows(ov, src_geoms, p24_geoms)
        copied = np.zeros(len(src_geoms), dtype=bool)
        copied[ov["pid"][same]] = True
        say(f"  {int(copied.sum()):,} of {len(src_geoms):,} precincts have the same shape as a 2024 precinct and are copied; "
            f"the other {len(src_geoms) - int(copied.sum()):,} are allocated by overlap")
        keep = same | ~copied[ov["pid"]]
        ov = {k: v[keep] for k, v in ov.items()}
        alloc = common.fd_allocate(votes, src_ids, ov, len(src_geoms))
        alloc["unit"] = ids24[alloc["target"].to_numpy()]
        m24 = alloc[VOTE_COLS]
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
    common.fd_validate(year, folder, layers, counties, ref, CHECK_CONTESTS)   # ref: the official county results file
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
    common.fd_write_report(OUT_DIR, YEARS, "Colorado")
    common.fd_ensure_demographics("ColoradoMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
