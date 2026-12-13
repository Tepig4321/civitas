"""CaliforniaData: turns California's raw election files into Civitas's one standard format. Run it by itself, whenever the raw
files change (it is not part of the build):

    python CaliforniaData.py                 every year
    python CaliforniaData.py 2024 2022       only those years (2024 first if the 2024 map has never been written)
    python CaliforniaData.py --county=Alameda --county="San Diego"   only those counties' CSV files (any year choice still applies);
                                             the other counties' files are left as they are, and only their votes are allocated

Reads   Election Info/Raw Data/California/...
Writes  Election Info/Formatted Data/California/<year>/
            precincts.shp (+ .dbf/.shx/.prj/.cpg)   that election's precinct map, lon/lat (EPSG:4326). Attributes: prec_id (the
                                                     id used in every CSV), prec_name (the precinct's own name/number), county,
                                                     countyfp (5 digits), totreg (registered voters)
            candidates.csv                           every candidate: contest, district, candidate_id, candidate, party, incumbent
            <County>_precincts.csv                   that county's votes in that election's own precincts
            <County>_blockgroups.csv                 the same votes allocated onto the 2025 census block groups (geoid)
            <County>_precincts_2024map.csv           (years before 2024 only) the same votes allocated onto the 2024 precincts,
                                                     which is the precinct layer of the app
Every CSV is long: one row per unit and candidate with votes, rows with no votes left out. Columns:
    Precinct ID (or GEOID), Contest, District, Candidate ID, Candidate, Party, Votes
contest   PRS president, USS U.S. Senate (USSSP the 2024 special election), GOV, LTG, ATG, SOS, TRS, CON (controller), INS,
          CNG U.S. House, SEN State Senate, ASS State Assembly
district  two digits for CNG/SEN/ASS, empty for statewide contests
candidate_id  contest + party code + number (PRSDEM01, CNGREP02): the Statewide Database's own field names, and the same names
          are made up for 2024 so every year reads alike. Only unique together with contest and district.
Older votes are moved between maps the way the app always did: split in proportion to the voting-age population living in each
overlap (area where nobody lives), so totals are kept."""
import csv
import glob
import io
import json
import os
import re
import sys
import time
import zipfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

import civitas_common as common

CIVITAS_DIR = r"C:\Users\danny\Desktop\100K Project\Civitas"
RAW_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Raw Data", "California")
OUT_DIR = os.path.join(CIVITAS_DIR, "Election Info", "Formatted Data", "California")
DEMO_DIR = os.path.join(CIVITAS_DIR, "Demographic Info", "California")
EQUAL_AREA_CRS = "EPSG:3310"
BG_ZIP_PATH = os.path.join(DEMO_DIR, "tl_2025_06_bg.zip")
BLOCK20_ZIP = os.path.join(DEMO_DIR, "tl_2020_06_tabblock20.zip")
BLOCK10_ZIP = os.path.join(DEMO_DIR, "tl_2010_06_tabblock10.zip")
BLOCK_VAP20_CSV = os.path.join(DEMO_DIR, "ca_block_vap_2020.csv")   # GEOID,pop: adults per 2020 block (made by the first build)
DROP_BGS = ("060739901000", "060379903000", "060839900000", "060799900000", "060539900000",
            "060819901000", "060019900000", "060759902000", "060419901000", "060139900000")   # offshore/water block groups
ZIP_2024 = os.path.join(RAW_DIR, "ca_2024_gen_prec.zip")
YEARS = ["2024", "2022", "2020", "2018", "2016"]

COUNTIES = {
    "001": "Alameda", "003": "Alpine", "005": "Amador", "007": "Butte", "009": "Calaveras", "011": "Colusa",
    "013": "Contra Costa", "015": "Del Norte", "017": "El Dorado", "019": "Fresno", "021": "Glenn", "023": "Humboldt",
    "025": "Imperial", "027": "Inyo", "029": "Kern", "031": "Kings", "033": "Lake", "035": "Lassen", "037": "Los Angeles",
    "039": "Madera", "041": "Marin", "043": "Mariposa", "045": "Mendocino", "047": "Merced", "049": "Modoc", "051": "Mono",
    "053": "Monterey", "055": "Napa", "057": "Nevada", "059": "Orange", "061": "Placer", "063": "Plumas", "065": "Riverside",
    "067": "Sacramento", "069": "San Benito", "071": "San Bernardino", "073": "San Diego", "075": "San Francisco",
    "077": "San Joaquin", "079": "San Luis Obispo", "081": "San Mateo", "083": "Santa Barbara", "085": "Santa Clara",
    "087": "Santa Cruz", "089": "Shasta", "091": "Sierra", "093": "Siskiyou", "095": "Solano", "097": "Sonoma",
    "099": "Stanislaus", "101": "Sutter", "103": "Tehama", "105": "Trinity", "107": "Tulare", "109": "Tuolumne",
    "111": "Ventura", "113": "Yolo", "115": "Yuba",
}

PARTY_NAMES = {"DEM": "Democratic", "REP": "Republican", "GRN": "Green", "LIB": "Libertarian", "AIP": "American Independent",
               "PAF": "Peace and Freedom", "IND": "Independent", "NOP": "Nonpartisan", "NPP": "No Party Preference"}
RDH_PARTY = {"D": "DEM", "R": "REP", "G": "GRN", "L": "LIB", "I": "AIP", "N": "NOP", "P": "PAF"}
STATEWIDE = ("PRS", "USS", "GOV", "LTG", "ATG", "SOS", "TRS", "CON", "INS")
DISTRICT_COL = {"CNG": "CDDIST", "SEN": "SDDIST", "ASS": "ADDIST"}
SWDB_FIELD = re.compile(r"^(PRS|USS|GOV|LTG|ATG|SOS|TRS|CON|INS|CNG|SEN|ASS)(DEM|REP|GRN|LIB|AIP|PAF|IND|NOP|NPP)(\d\d)$")
NAME_FIXES = {"LAMALFA": "LaMalfa", "MCCLINTOCK": "McClintock", "DESAULNIER": "DeSaulnier"}


def _swdb(yy, xwalk, **keys):
    """One Statewide Database vintage: where its inputs are and which columns build the join keys."""
    raw = lambda name: os.path.join(RAW_DIR, name)
    return {"sr_zip": raw(f"state_g{yy}_sov_data_by_g{yy}_srprec.zip"), "sr_csv": f"state_g{yy}_sov_data_by_g{yy}_srprec.csv",
            "mprec_zip": raw(f"mprec_state_g{yy}_v01_shp.zip"), "xwalk": raw(xwalk), "yy": yy, **keys}


SWDB_SETS = {
    "2016": _swdb("16", "mprec_srprec_state_g16.csv", shape_key=["PREC_KEY"], xw_mkey=["MPREC_KEY"], xw_skey=["SRPREC_KEY"],
                  crs="EPSG:4269", sr_blk=os.path.join(RAW_DIR, "state_g16_sr_blk_map.zip"),
                  books=["G16_SOV_congressional_candidates.csv", "G16_SOV_legislative_candidates.csv"]),
    "2018": _swdb("18", "mprec_srprec_state_g18_v01.csv", shape_key=["PRECINCT_K"], xw_headerless=True,
                  books=["G18_SOV_congressional_candidates.csv", "G18_SOV_legislative_candidates.csv"]),
    "2020": _swdb("20", "mprec_srprec_state_g20_v01.csv", shape_key=["PRECINCT_K"], xw_mkey=["MPREC_KEY"], xw_skey=["SRPREC_KEY"],
                  books=["G20_SOV_congressional_candidates.csv", "G20_SOV_legislative_candidates.csv"]),
    "2022": _swdb("22", "state_g22_mprec_srprec.csv", shape_key=["FIPS_CODE", "PRECINCT"], xw_mkey=["FIPS", "MPREC"],
                  xw_skey=["FIPS", "SRPREC"], books=["G22_SOV_statewide_codebook.csv"]),
}

VOTE_COLS = ["contest", "district", "cid", "votes"]


def say(msg):
    print(msg, flush=True)


# ============================================================================
# 2024: the Redistricting Data Hub precinct file
# ============================================================================
def _clean_name(raw):
    words = [NAME_FIXES.get(w, w.title()) for w in raw.strip().split()]
    return " ".join(words)


def read_2024():
    """The 2024 precincts: (shapes in lon/lat with prec_id/prec_name/county/countyfp/totreg, votes, candidates)."""
    t0 = time.time()
    with zipfile.ZipFile(ZIP_2024) as z:
        readme = z.read("README.txt").decode("utf-8", "replace")
        props, geom_text = [], []
        with io.TextIOWrapper(z.open("ca_gen_2024_prec.geojson"), encoding="utf-8") as tf:
            for line in tf:
                if '"type": "Feature"' not in line:
                    continue
                s = line.strip()
                if s.endswith(","):
                    s = s[:-1]
                g_at, p_at = s.find('"geometry":'), s.find('"properties":')
                try:
                    if not 0 <= p_at < g_at:
                        raise ValueError
                    p = json.loads(s[p_at + 13:g_at].rstrip().rstrip(","))
                    gt = s[g_at + 11:s.rindex("}")]
                except ValueError:
                    feat = json.loads(s)
                    p, gt = feat["properties"], json.dumps(feat["geometry"])
                props.append(p)
                geom_text.append(gt)
                if len(props) % 5000 == 0:
                    say(f"  2024: read {len(props):,} precincts ...")
    geoms = np.concatenate([shapely.from_geojson(np.array(geom_text[i:i + 2000], dtype=object))
                            for i in range(0, len(geom_text), 2000)])
    df = pd.DataFrame(props)
    say(f"2024: {len(df):,} precincts read in {time.time() - t0:.0f}s")
    ids = df["UNIQUE_ID"].astype(str)
    if ids.duplicated().any():
        say(f"  WARNING: {int(ids.duplicated().sum())} duplicate UNIQUE_IDs in the 2024 file; their votes are summed together")
    shapes = gpd.GeoDataFrame({
        "prec_id": ids.to_numpy(), "prec_name": df["PRECINCT"].astype(str).to_numpy(), "county": df["COUNTY"].astype(str).to_numpy(),
        "countyfp": df["COUNTYFP"].astype(str).to_numpy(), "totreg": pd.to_numeric(df.get("TOTREG", 0), errors="coerce").fillna(0).to_numpy()},
        geometry=geoms, crs="EPSG:4326")

    # candidates, from the README's field list; the ids made up here follow the Statewide Database's pattern
    cands = []
    kinds = (("GCON", "CONGRESSIONAL", "CNG"), ("GSL", "ASSEMBLY", "ASS"), ("GSU", "STATE SENATE", "SEN"))
    for line in readme.splitlines():
        m = re.match(r"^([GS]24)(PRE|USS)([A-Z])([A-Z]{3})\s+(.+?)\s+-:-", line)
        if m and df.columns.isin([m.group(0).split()[0]]).any():
            field = line.split()[0]
            name = m.group(5)
            if name.upper().startswith("NON-CANDIDATE"):
                continue
            contest = "PRS" if m.group(2) == "PRE" else ("USS" if m.group(1) == "G24" else "USSSP")
            cands.append((field, contest, "", RDH_PARTY.get(m.group(3), "NOP"), _clean_name(name)))
            continue
        for prefix, kind, contest in kinds:
            m = re.match(rf"^({prefix}(\d\d)([A-Z])[A-Z]+)\s+(.+?)\s+-:-\s+.+?\s+-:-\s+{kind}", line)
            if m and m.group(1) in df.columns:
                cands.append((m.group(1), contest, m.group(2), RDH_PARTY.get(m.group(3), "NOP"), _clean_name(m.group(4))))
                break
    meta = pd.DataFrame(cands, columns=["field", "contest", "district", "p3", "candidate"])
    meta["n"] = meta.sort_values("field").groupby(["contest", "district", "p3"]).cumcount() + 1
    meta["cid"] = meta["contest"] + meta["p3"] + meta["n"].astype(str).str.zfill(2)
    meta["party"] = meta["p3"].map(PARTY_NAMES)
    meta["incumbent"] = 0
    say(f"2024: {len(meta)} candidates in the README ({meta['contest'].value_counts().to_dict()})")

    X = df[meta["field"].tolist()].apply(pd.to_numeric, errors="coerce").fillna(0.0).to_numpy(dtype=float)
    r, c = np.nonzero(X)
    votes = pd.DataFrame({"unit": ids.to_numpy()[r], "contest": meta["contest"].to_numpy()[c], "district": meta["district"].to_numpy()[c],
                          "cid": meta["cid"].to_numpy()[c], "votes": X[r, c]})
    votes = votes.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()
    return shapes, votes, meta[["contest", "district", "cid", "candidate", "party", "incumbent"]]


# ============================================================================
# 2016-2022: the Statewide Database
# ============================================================================
def _infer_headerless_xwalk(path, mp, sr):
    """MPREC->SRPREC pairs from a headerless two-column file with no county, as a frame of mkey/skey (FIPS-prefixed).

    A pair is attributed to every county that has BOTH the map precinct (in the shapefile) and the SR precinct (in the
    results). Pairs that fit only one county are certain. Pairs that fit several counties are used only for (county, map
    precinct) combinations that no certain pair covers."""
    x = pd.read_csv(path, header=None, names=["m", "s"], dtype=str).reset_index()
    shapes = mp[["FIPS_CODE", "PRECINCT"]].astype(str).drop_duplicates().rename(columns={"FIPS_CODE": "fips", "PRECINCT": "m"})
    srs = sr.reset_index()[["FIPS", "SRPREC"]].astype(str).drop_duplicates().rename(columns={"FIPS": "fips", "SRPREC": "s"})
    cand = x.merge(shapes, on="m").merge(srs, on=["fips", "s"])
    n_counties = cand.groupby("index")["fips"].transform("nunique")
    certain = cand[n_counties == 1]
    maybe = cand[n_counties > 1]
    covered = certain[["fips", "m"]].drop_duplicates().assign(_covered=1)
    maybe = maybe.merge(covered, on=["fips", "m"], how="left")
    maybe = maybe[maybe["_covered"].isna()]
    both = pd.concat([certain[["fips", "m", "s"]], maybe[["fips", "m", "s"]]]).drop_duplicates()
    say(f"headerless MPREC->SRPREC table: {len(x)} rows, {len(certain)} placed in one county for certain, "
        f"{len(maybe)} placed by elimination, {len(x) - cand['index'].nunique()} unplaceable")
    return pd.DataFrame({"mkey": both["fips"] + both["m"], "skey": both["fips"] + both["s"]})


def _shapes_from_blocks(blk_zip, sr, vote_cols, have):
    """Shapes for SR precincts that have votes but no map shape, built from 2010 census blocks (see the old california.py):
    the union of the blocks that mostly (50%+) belong to the precinct, or its single biggest block if none do."""
    import pyogrio

    votes = sr[vote_cols].sum(axis=1)
    need = votes[(votes > 0) & ~votes.index.isin(have)].index
    if len(need) == 0:
        return None
    with zipfile.ZipFile(blk_zip) as z:
        blk = pd.read_csv(z.open(z.namelist()[0]), dtype={"SRPREC_KEY": str, "BLOCK_KEY": str},
                          usecols=["SRPREC_KEY", "BLOCK_KEY", "BLKREG", "PCTBLK"])
    blk = blk[blk["SRPREC_KEY"].isin(need)]
    keep = blk[blk["PCTBLK"] >= 50]
    top = blk.sort_values("BLKREG", ascending=False).drop_duplicates("SRPREC_KEY")
    keep = pd.concat([keep, top[~top["SRPREC_KEY"].isin(keep["SRPREC_KEY"])]])
    counties = sorted({k[2:5] for k in keep["BLOCK_KEY"]})
    quoted = ",".join("'%s'" % c for c in counties)
    blocks = pyogrio.read_dataframe("zip://" + BLOCK10_ZIP, where=f"COUNTYFP10 IN ({quoted})")
    id_col = next(c for c in blocks.columns if c.upper().startswith("GEOID"))
    blocks = blocks[blocks[id_col].isin(set(keep["BLOCK_KEY"]))].to_crs(EQUAL_AREA_CRS)
    geom_by_block = dict(zip(blocks[id_col], blocks.geometry.make_valid()))
    keys, geoms = [], []
    for key, grp in keep.groupby("SRPREC_KEY"):
        polys = [geom_by_block[b] for b in grp["BLOCK_KEY"] if b in geom_by_block]
        if polys:
            keys.append(key)
            geoms.append(shapely.union_all(polys))
    say(f"  rebuilt shapes for {len(keys)} of {len(need)} SR precincts with votes but no map shape, from 2010 blocks")
    return gpd.GeoDataFrame(geometry=geoms, index=pd.Index(keys, name="skey"), crs=EQUAL_AREA_CRS)


def _swdb_names(year, cfg):
    """{candidate id: name} for the statewide contests and {(contest, district, id): name} for the district ones."""
    statewide, district = {}, {}
    if year == "2022":
        book = pd.read_csv(os.path.join(RAW_DIR, "G22_SOV_statewide_codebook.csv"), dtype=str, keep_default_na=False)
        for _, row in book.iterrows():
            if row["DISTRICT_TYPE"] in DISTRICT_COL:
                district[(row["DISTRICT_TYPE"], row["DISTRICT"].zfill(2), row["FIELD"])] = row["NAME"].strip()
            elif SWDB_FIELD.match(row["CONTEST"]):
                statewide.setdefault(row["CONTEST"], row["NAME"].strip())
        return statewide, district
    for path in sorted(glob.glob(os.path.join(RAW_DIR, "swdb_codes", "G" + cfg["yy"], "*.codes"))):
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 2 and SWDB_FIELD.match(parts[0]):
                    statewide.setdefault(parts[0], parts[1].strip())
    for book_name in cfg["books"]:
        with open(os.path.join(RAW_DIR, book_name), newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if row.get("DISTRICT_TYPE") in DISTRICT_COL:
                    district[(row["DISTRICT_TYPE"], row["DISTRICT"].zfill(2), row["FIELD"])] = row["NAME"].strip()
    return statewide, district


def read_swdb(year):
    """One Statewide Database vintage: (SR-precinct shapes in the equal-area CRS with attributes, votes, candidates,
    {prec_id: county name} for every SR precinct including those with no shape)."""
    t0 = time.time()
    cfg = SWDB_SETS[year]
    with zipfile.ZipFile(cfg["sr_zip"]) as z:
        sr = pd.read_csv(z.open(cfg["sr_csv"]), dtype=str, keep_default_na=False)
    sr = sr.set_index("SRPREC_KEY")
    fields = [c for c in sr.columns if SWDB_FIELD.match(c)]
    for c in fields:
        sr[c] = pd.to_numeric(sr[c], errors="coerce").fillna(0.0)
    fips3 = sr["FIPS"].str.strip().str.zfill(3).str[-3:]
    county_of = fips3.map(COUNTIES).fillna(sr["COUNTY"].str.title())
    say(f"{year}: {len(sr):,} SR precincts, {len(fields)} candidate columns")

    # ---- shapes: master precincts dissolved into SR precincts
    mp = gpd.read_file("zip://" + cfg["mprec_zip"])
    if cfg.get("crs"):
        mp = mp.set_crs(cfg["crs"], allow_override=True)
    elif mp.crs is None:
        mp = mp.set_crs("EPSG:4269")
    if cfg.get("xw_headerless"):
        xw = _infer_headerless_xwalk(cfg["xwalk"], mp, sr)
    else:
        xw = pd.read_csv(cfg["xwalk"], dtype=str)
        xw["mkey"] = common._concat_cols(xw, cfg["xw_mkey"])
        xw["skey"] = common._concat_cols(xw, cfg["xw_skey"])
    mp["mkey"] = common._concat_cols(mp, cfg["shape_key"], as_str=True)
    n_mp = len(mp)
    mp = mp.merge(xw[["mkey", "skey"]], on="mkey", how="inner")
    say(f"{year} map: {len(mp)} of {n_mp} master precincts are in the MPREC->SRPREC table (the rest are water/unpopulated)")
    mp = mp[["skey", "geometry"]].to_crs(EQUAL_AREA_CRS)
    mp["geometry"] = mp.geometry.make_valid()
    sr_geo = mp.dissolve(by="skey")
    sr_geo["geometry"] = sr_geo.geometry.make_valid()
    if cfg.get("sr_blk"):
        extra = _shapes_from_blocks(cfg["sr_blk"], sr, fields, sr_geo.index)
        if extra is not None:
            sr_geo = pd.concat([sr_geo, extra])
    sr_geo = sr_geo[sr_geo.index.isin(sr.index)]
    lost = sr[~sr.index.isin(sr_geo.index)]
    say(f"{year}: {len(sr_geo)} of {len(sr)} SR precincts have a shape; {len(lost)} do not (their votes stay in the CSVs but "
        f"cannot be allocated: {lost[fields].to_numpy().sum():,.0f} candidate votes of {sr[fields].to_numpy().sum():,.0f})")
    sr_geo["prec_id"] = sr_geo.index.astype(str)
    sr_geo["prec_name"] = sr.loc[sr_geo.index, "SRPREC"].astype(str).to_numpy()
    sr_geo["county"] = county_of.loc[sr_geo.index].to_numpy()
    sr_geo["countyfp"] = ("06" + fips3.loc[sr_geo.index]).to_numpy()
    sr_geo["totreg"] = pd.to_numeric(sr.loc[sr_geo.index, "TOTREG"], errors="coerce").fillna(0).to_numpy()

    # ---- votes: statewide columns as they are, district columns with the precinct's district
    parts = []
    for col in fields:
        m = SWDB_FIELD.match(col)
        contest = m.group(1)
        v = sr[col].to_numpy()
        if contest in DISTRICT_COL:
            dist = pd.to_numeric(sr[DISTRICT_COL[contest]], errors="coerce")
            keep = (v != 0) & dist.notna().to_numpy()
            district = dist[keep].astype(int).astype(str).str.zfill(2).to_numpy()
        else:
            keep = v != 0
            district = np.full(int(keep.sum()), "", dtype=object)
        parts.append(pd.DataFrame({"unit": sr.index.to_numpy()[keep], "contest": contest, "district": district, "cid": col, "votes": v[keep]}))
    votes = pd.concat(parts, ignore_index=True)
    votes = votes.groupby(["unit", "contest", "district", "cid"], as_index=False)["votes"].sum()

    # ---- candidates: everything the codebooks list, plus any id that has votes
    statewide, district_names = _swdb_names(year, cfg)
    seen = votes[["contest", "district", "cid"]].drop_duplicates()
    rows = {(r.contest, r.district, r.cid) for r in seen.itertuples()}
    rows |= {(c, d, f) for (c, d, f) in district_names}
    out = []
    for contest, district, cid in sorted(rows):
        name = district_names.get((contest, district, cid)) if contest in DISTRICT_COL else statewide.get(cid)
        name = name or cid
        out.append((contest, district, cid, name.rstrip("*").strip(), PARTY_NAMES[cid[3:6]], int(name.endswith("*"))))
    cands = pd.DataFrame(out, columns=["contest", "district", "cid", "candidate", "party", "incumbent"])
    unnamed = int((cands["candidate"] == cands["cid"]).sum())
    if unnamed:
        say(f"  {unnamed} candidate ids had no name in the codebooks (their id is used as the name)")
    say(f"{year}: read in {time.time() - t0:.0f}s")
    return sr_geo, votes, cands, dict(zip(sr.index, county_of))


# ============================================================================
# Moving votes between maps (the app's own method: population-weighted overlap)
# ============================================================================
def dasymetric_points():
    """Where California's adults live: 2020 census block points weighted by voting-age population, in the equal-area CRS."""
    import pyogrio

    attrs = pyogrio.read_dataframe("zip://" + BLOCK20_ZIP, read_geometry=False)
    cols = {c.upper(): c for c in attrs.columns}
    col = lambda prefix: next(c for u, c in cols.items() if u.startswith(prefix))
    block_id = attrs[col("GEOID")].astype(str)
    pop = pd.read_csv(BLOCK_VAP20_CSV, dtype={"GEOID": str}).set_index("GEOID")["pop"]
    w = block_id.map(pop).fillna(0).to_numpy(dtype=float)
    keep = w > 0
    lat = attrs[col("INTPTLAT")].astype(float).to_numpy()[keep]
    lon = attrs[col("INTPTLON")].astype(float).to_numpy()[keep]
    pts = gpd.GeoDataFrame(geometry=gpd.points_from_xy(lon, lat), crs="EPSG:4269").to_crs(EQUAL_AREA_CRS)
    say(f"population points: {int(keep.sum()):,} populated 2020 blocks, {w[keep].sum():,.0f} adults")
    return shapely.points(pts.geometry.x.to_numpy(), pts.geometry.y.to_numpy()), w[keep]


def overlay_transfer(src_geoms, tgt_geoms, label, points):
    """{"pid", "tid", "a" (overlap area), "f" (adults living in the overlap)}; feed to common.transfer_weights."""
    pts, pw = points
    inter = common.overlay_areas(src_geoms, tgt_geoms, label)
    s_idx = common.locate_points(pts, src_geoms)
    t_idx = common.locate_points(pts, tgt_geoms)
    ok = (s_idx >= 0) & (t_idx >= 0)
    flows = pd.DataFrame({"pid": s_idx[ok], "tid": t_idx[ok], "f": pw[ok]}).groupby(["pid", "tid"], as_index=False)["f"].sum()
    area = pd.DataFrame({"pid": inter["pid"], "tid": inter["tid"], "a": inter["a"]})
    m = area.merge(flows, on=["pid", "tid"], how="outer")
    m["a"] = m["a"].fillna(0.0)
    m["f"] = m["f"].fillna(0.0)
    has_pop = np.zeros(len(src_geoms), dtype=bool)
    has_pop[m["pid"].to_numpy(dtype=int)[m["f"].to_numpy() > 0]] = True
    say(f"overlay[{label}]: {int(has_pop.sum())} of {len(src_geoms)} source units weighted by population, "
        f"{len(src_geoms) - int(has_pop.sum())} by area")
    return {"pid": m["pid"].to_numpy(dtype=int), "tid": m["tid"].to_numpy(dtype=int),
            "a": m["a"].to_numpy(dtype=float), "f": m["f"].to_numpy(dtype=float)}


def allocate(votes, src_ids, ov, n_src):
    """Move `votes` (unit = a source id) onto the target units of the overlay `ov`; returns votes with `unit` = target row."""
    w = common.transfer_weights(ov["pid"], ov["a"], ov["f"], n_src)
    table = pd.DataFrame({"row": ov["pid"], "target": ov["tid"], "w": w})
    v = votes.assign(row=votes["unit"].map(pd.Series(np.arange(len(src_ids)), index=src_ids))).dropna(subset=["row"])
    v["row"] = v["row"].astype(int)
    m = v.merge(table, on="row")
    m["votes"] = m["votes"] * m["w"]
    out = m.groupby(["target", "contest", "district", "cid"], as_index=False)["votes"].sum()
    out["votes"] = np.rint(out["votes"])
    return out[out["votes"] != 0]


# ============================================================================
# Writing
# ============================================================================
def contest_totals(votes, label):
    """A few statewide totals to eyeball that nothing was lost between maps."""
    parts = []
    for contest in ("PRS", "GOV", "USS"):
        t = votes[votes["contest"] == contest]["votes"].sum()
        if t:
            parts.append(f"{contest} {t:,.0f}")
    say(f"    {label}: " + ", ".join(parts))


def write_shapes(shapes_ll, folder):
    path = os.path.join(folder, "precincts.shp")
    shapes_ll[["prec_id", "prec_name", "county", "countyfp", "totreg", "geometry"]].to_file(path, driver="ESRI Shapefile", encoding="utf-8")
    say(f"  wrote {path} ({len(shapes_ll):,} precincts)")


def write_county_csvs(df, unit_col, county_of_unit, cands, folder, suffix, counties=None):
    """df: unit, contest, district, cid, votes -> one CSV per county named <County>_<suffix>.csv (only `counties` if given)."""
    df = df.merge(cands[["contest", "district", "cid", "candidate", "party"]], on=["contest", "district", "cid"], how="left")
    df["candidate"] = df["candidate"].fillna(df["cid"])
    df["county"] = df["unit"].map(county_of_unit)
    df = df.dropna(subset=["county"])
    if counties:
        df = df[df["county"].isin(counties)]
    df["votes"] = df["votes"].round().astype(int)
    out_cols = ["unit", "contest", "district", "cid", "candidate", "party", "votes"]
    header = [unit_col, "Contest", "District", "Candidate ID", "Candidate", "Party", "Votes"]
    n = 0
    for county, grp in df.groupby("county"):
        grp = grp.sort_values(["unit", "contest", "district", "cid"])
        grp[out_cols].to_csv(os.path.join(folder, f"{county}_{suffix}.csv"), index=False, header=header)
        n += 1
    say(f"  wrote {n} county files *_{suffix}.csv ({len(df):,} rows)")
    return df


# ============================================================================
# Checking the totals
# ============================================================================
CHECK_CONTESTS = STATEWIDE + ("USSSP",)
CHECK_PCT, CHECK_MIN = 0.5, 50   # a county/contest is reported when a layer is off by more than 0.5% AND at least 50 votes


def reference_totals(year):
    """Official county vote totals for the statewide contests: a frame of county, contest, cid, votes (or None).

    2016, 2018, 2020: the Statewide Database's own per-county files (swdb_codes/G<yy>/<county fips>.codes), which hold the
    county's certified totals. Any year (needed for 2022 and 2024): a file `county_totals_<year>.csv` in the raw folder with the
    columns County, Candidate ID, Votes (county names as in COUNTIES, candidate ids as in this program's output, e.g. PRSDEM01).
    Take the numbers from the Secretary of State's Statement of Vote for that election."""
    rows = []
    folder = os.path.join(RAW_DIR, "swdb_codes", "G" + year[2:])
    for path in sorted(glob.glob(os.path.join(folder, "*.codes"))):
        county = COUNTIES.get(os.path.basename(path)[:3])
        if county is None:
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) >= 3 and SWDB_FIELD.match(parts[0]) and parts[0][:3] in STATEWIDE:
                    try:
                        rows.append((county, parts[0][:-5], parts[0], float(parts[2].replace(",", ""))))
                    except ValueError:
                        pass
    custom = os.path.join(RAW_DIR, f"county_totals_{year}.csv")
    if os.path.exists(custom):
        extra = pd.read_csv(custom, dtype=str)
        extra.columns = [c.strip().lower().replace(" ", "_") for c in extra.columns]
        rows += [(r.county, r.candidate_id[:-5], r.candidate_id, float(r.votes)) for r in extra.itertuples()]
    if not rows:
        return None
    return pd.DataFrame(rows, columns=["county", "contest", "cid", "votes"]).groupby(["county", "contest", "cid"], as_index=False)["votes"].sum()


def _write_merged(path, df, counties):
    """Write df as a CSV; when only some counties were rebuilt, keep the other counties' rows already in the file."""
    if counties and os.path.exists(path):
        old = pd.read_csv(path, dtype=str, keep_default_na=False)
        if "County" in old.columns:
            df = pd.concat([old[~old["County"].isin(counties)], df.astype(str)], ignore_index=True)
    df.to_csv(path, index=False)


def write_report():
    """One report for every year already checked, in the formatted folder: Validation Report.csv (every county and contest where the
    precinct votes differ from the official totals, plus allocated layers that drifted past the thresholds) and Validation Report.txt."""
    frames, lines = [], ["California: formatted votes compared with the official county totals (statewide contests)", ""]
    for year in YEARS:
        folder = os.path.join(OUT_DIR, year)
        dpath, vpath = os.path.join(folder, "disparities.csv"), os.path.join(folder, "validation.csv")
        if not os.path.exists(vpath):
            continue
        val = pd.read_csv(vpath)
        cols = [c for c in ("Official", "Precincts", "2024 Map", "Block Groups") if c in val.columns]
        base = cols[0]
        lines.append(f"{year} (compared with {'the official county totals' if base == 'Official' else 'the precinct file: no official totals for this year'})")
        by = val.groupby("Contest")[cols].sum()
        for contest, row in by.iterrows():
            lines.append(f"  {contest:5s} " + "  ".join(f"{c} {int(row[c]):,}" + ("" if c == base or not row[base] else f" ({(row[c] - row[base]) / row[base] * 100:+.2f}%)") for c in cols))
        d = pd.read_csv(dpath) if os.path.exists(dpath) else pd.DataFrame()
        if len(d):
            frames.append(d)
            d = d.assign(_abs=d["Difference"].abs()).sort_values("_abs", ascending=False)
            lines.append(f"  {len(d)} disparities (largest first):")
            for r in d.head(15).itertuples(index=False):
                lines.append(f"    {r.County:16s} {r.Contest:5s} {r.Layer:12s} reference {r[5]:>10,}  layer {r[6]:>10,}  ({r.Difference:+,})")
            if len(d) > 15:
                lines.append(f"    ... {len(d) - 15} more in Validation Report.csv")
        else:
            lines.append("  no disparities")
        lines.append("")
    if frames:
        report = pd.concat(frames, ignore_index=True)
        report = report.assign(_abs=report["Difference"].abs()).sort_values(["Year", "_abs"], ascending=[False, False]).drop(columns="_abs")
    else:
        report = pd.DataFrame(columns=["Year", "County", "Contest", "Layer", "Compared With", "Reference Votes", "Layer Votes", "Difference", "Percent Difference"])
    report.to_csv(os.path.join(OUT_DIR, "Validation Report.csv"), index=False)
    with open(os.path.join(OUT_DIR, "Validation Report.txt"), "w", encoding="utf-8") as f:
        f.write(chr(10).join(lines))
    say(f"report: {len(report)} disparities -> {os.path.join(OUT_DIR, 'Validation Report.csv')} (and .txt)")


def validate(year, folder, layers, counties=None):
    """Compare each layer's county totals (statewide contests) with the official ones, or with the precinct file when there are none,
    print where votes went missing or were counted twice, and write validation.csv (by county and candidate) to the year's folder."""
    tbl = None
    sources = {}
    ref = reference_totals(year)
    if ref is not None:
        sources["official"] = ref.set_index(["county", "contest", "cid"])["votes"]
    for name, df in layers.items():
        sub = df[df["contest"].isin(CHECK_CONTESTS)]
        sources[name] = sub.groupby(["county", "contest", "cid"])["votes"].sum()
    for name, ser in sources.items():
        ser = ser.rename(name)
        tbl = ser.to_frame() if tbl is None else tbl.join(ser, how="outer")
    tbl = tbl.fillna(0.0).reset_index()
    if counties:
        tbl = tbl[tbl["county"].isin(counties)]
    nice = tbl.rename(columns={"county": "County", "contest": "Contest", "cid": "Candidate ID", "official": "Official", "precincts": "Precincts",
                               "map2024": "2024 Map", "blockgroups": "Block Groups"})
    for c in nice.columns[3:]:
        nice[c] = nice[c].round().astype(int)
    _write_merged(os.path.join(folder, "validation.csv"), nice, counties)
    base = "official" if "official" in tbl.columns else "precincts"
    say(f"  CHECK {year}: votes in each layer against {'the official county totals' if base == 'official' else 'the precinct file (no official totals for this year)'}")
    if base != "official":
        say(f"    (to check {year} against official totals, put county, candidate_id, votes rows in {os.path.join(RAW_DIR, f'county_totals_{year}.csv')})")
    by = tbl.groupby(["county", "contest"], as_index=False).sum(numeric_only=True)
    layer_cols = [c for c in tbl.columns if c in ("official", "precincts", "map2024", "blockgroups") and c != base]
    bad = []
    disparities = []   # for the report: precincts vs official in any amount; the other layers only past the thresholds
    layer_names = {"official": "Official", "precincts": "Precincts", "map2024": "2024 Map", "blockgroups": "Block Groups"}
    for r in by.itertuples(index=False):
        row = r._asdict()
        if row[base] <= 0 and not any(row[c] for c in layer_cols):
            continue
        for c in layer_cols:
            diff = row[c] - row[base]
            past = abs(diff) >= CHECK_MIN and abs(diff) > row[base] * CHECK_PCT / 100
            if past:
                bad.append((abs(diff), row["county"], row["contest"], c, row[base], row[c]))
            if past or (c == "precincts" and round(diff) != 0):
                disparities.append({"Year": year, "County": row["county"], "Contest": row["contest"], "Layer": layer_names[c],
                                    "Compared With": layer_names[base], "Reference Votes": int(round(row[base])),
                                    "Layer Votes": int(round(row[c])), "Difference": int(round(diff)),
                                    "Percent Difference": "%.2f" % (diff / row[base] * 100) if row[base] else ""})
    tot = by.groupby("contest").sum(numeric_only=True)
    for contest, row in tot.iterrows():
        cells = "  ".join(f"{c} {row[c]:,.0f}" + ("" if c == base else f" ({(row[c] - row[base]) / row[base] * 100:+.2f}%)" if row[base] else "")
                          for c in [base] + layer_cols)
        say(f"    {contest:5s} {cells}")
    if not bad:
        say(f"    every county and contest is within {CHECK_PCT}% (or {CHECK_MIN} votes) of {base}")
    else:
        bad.sort(reverse=True)
        say(f"    {len(bad)} county/contest/layer combinations are off by more than {CHECK_PCT}% and {CHECK_MIN} votes (largest first; "
            f"'{base}' is the reference):")
        for diff, county, contest, layer, b, v in bad[:30]:
            say(f"      {county:16s} {contest:5s} {layer:11s} {base} {b:>10,.0f}  {layer} {v:>10,.0f}  ({v - b:+,.0f}, {(v - b) / b * 100 if b else 0:+.1f}%)")
        if len(bad) > 30:
            say(f"      ... and {len(bad) - 30} more; see validation.csv")
    dcols = ["Year", "County", "Contest", "Layer", "Compared With", "Reference Votes", "Layer Votes", "Difference", "Percent Difference"]
    _write_merged(os.path.join(folder, "disparities.csv"), pd.DataFrame(disparities, columns=dcols), counties)
    say(f"    full table by county and candidate: {os.path.join(folder, 'validation.csv')}")


def clear_old_files(folder, counties=None):
    for suffix in ("precincts", "blockgroups", "precincts_2024map"):
        for path in glob.glob(os.path.join(folder, f"*_{suffix}.csv")):
            if not counties or os.path.basename(path)[:-len(f"_{suffix}.csv")] in counties:
                os.remove(path)


def load_2024_shapes():
    path = os.path.join(OUT_DIR, "2024", "precincts.shp")
    if not os.path.exists(path):
        raise SystemExit("the 2024 precinct map is not there yet: run `python CaliforniaData.py 2024` first (older years are "
                         "allocated onto it)")
    return gpd.read_file(path)


def load_bg_shapes():
    bg = gpd.read_file("zip://" + BG_ZIP_PATH).reset_index(drop=True)
    county = bg["COUNTYFP"].map(COUNTIES)
    bg_m = bg.to_crs(EQUAL_AREA_CRS)
    bg_m["geometry"] = bg_m.geometry.make_valid()
    drop = bg["GEOID"].isin(DROP_BGS).to_numpy()
    return bg["GEOID"].astype(str).to_numpy(), county.to_numpy(), list(bg_m.geometry.values), drop


def to_block_groups(votes, src_ids, src_geoms, bg, points, folder, cands, label, counties=None):
    geoids, county, b_geoms, drop = bg
    ov = overlay_transfer(src_geoms, b_geoms, f"{label} precincts -> block groups", points)
    keep = ~drop[ov["tid"]]
    ov = {k: v[keep] for k, v in ov.items()}   # offshore/water block groups take no votes (the weights are renormalized)
    alloc = allocate(votes, src_ids, ov, len(src_geoms))
    contest_totals(alloc.rename(columns={"target": "unit"}), "on block groups")
    alloc["unit"] = geoids[alloc["target"].to_numpy()]
    return write_county_csvs(alloc, "GEOID", dict(zip(geoids, county)), cands, folder, "blockgroups", counties)


def spread_shapeless(votes, src_ids, county_of):
    """`votes` (unit, contest, district, cid, votes) with the votes of the units that have no shape added to the county's units that do,
    candidate by candidate in proportion to each one's own votes for it (within the same district, for district races). A SR precinct
    with votes but no master precinct in the crosswalk (Imperial 2020: 39 precincts, 4,002 votes) would otherwise vanish when the votes
    are moved onto the 2024 precincts and the block groups. Only the moved votes change: the precinct files keep every precinct as the
    Statewide Database has it. A candidate the county's shaped precincts have no votes for keeps nothing (there is nobody to give it to)."""
    shaped = votes["unit"].isin(set(src_ids))
    if shaped.all():
        return votes
    key = ["county", "contest", "district", "cid"]
    ok = votes[shaped].assign(county=lambda d: d["unit"].map(county_of))
    lost = votes[~shaped].assign(county=lambda d: d["unit"].map(county_of))
    base = ok.groupby(key, as_index=False)["votes"].sum().rename(columns={"votes": "base"})
    extra = lost.groupby(key, as_index=False)["votes"].sum().rename(columns={"votes": "extra"})
    m = ok.merge(base, on=key).merge(extra, on=key, how="left")
    m["extra"] = m["extra"].fillna(0.0)
    m["votes"] = m["votes"] + m["votes"] / m["base"] * m["extra"]
    say(f"  {int((~shaped).sum()):,} vote rows of precincts with no shape ({lost['votes'].sum():,.0f} votes) spread over their counties' "
        f"precincts for the moved layers")
    return m[["unit", "contest", "district", "cid", "votes"]]


def build_year(year, bg, points, counties=None):
    t0 = time.time()
    say(f"===== {year} =====")
    folder = os.path.join(OUT_DIR, year)
    os.makedirs(folder, exist_ok=True)
    clear_old_files(folder, counties)
    if year == "2024":
        shapes_ll, votes, cands = read_2024()
        county_of = dict(zip(shapes_ll["prec_id"], shapes_ll["county"]))
        shapes_m = shapes_ll.to_crs(EQUAL_AREA_CRS)
        src_ids = shapes_m["prec_id"].to_numpy()
    else:
        sr_geo, votes, cands, county_of = read_swdb(year)
        shapes_m = sr_geo
        shapes_ll = sr_geo.to_crs("EPSG:4326")
        src_ids = sr_geo["prec_id"].to_numpy()
    contest_totals(votes, "reported")
    write_shapes(shapes_ll.reset_index(drop=True), folder)
    cands.to_csv(os.path.join(folder, "candidates.csv"), index=False,
                 header=["Contest", "District", "Candidate ID", "Candidate", "Party", "Incumbent"])
    layers = {"precincts": write_county_csvs(votes, "Precinct ID", county_of, cands, folder, "precincts", counties)}

    votes = spread_shapeless(votes, src_ids, county_of)   # (only for the moved layers: the precinct files above are written already)
    if counties:   # only the chosen counties' precincts need moving onto the other maps (the overlay is the slow part)
        pick = shapes_m["county"].isin(counties).to_numpy()
        shapes_m = shapes_m[pick]
        src_ids = src_ids[pick]
        votes = votes[votes["unit"].isin(set(src_ids))]
    src_geoms = list(shapes_m.geometry.make_valid().values)

    if year != "2024":
        p24 = load_2024_shapes()
        p24_geoms = list(p24.to_crs(EQUAL_AREA_CRS).geometry.make_valid().values)
        ov = overlay_transfer(src_geoms, p24_geoms, f"{year} precincts -> 2024 precincts", points)
        alloc = allocate(votes, src_ids, ov, len(src_geoms))
        contest_totals(alloc.rename(columns={"target": "unit"}), "on 2024 precincts")
        ids24 = p24["prec_id"].astype(str).to_numpy()
        alloc["unit"] = ids24[alloc["target"].to_numpy()]
        layers["map2024"] = write_county_csvs(alloc, "Precinct ID", dict(zip(ids24, p24["county"])), cands, folder, "precincts_2024map", counties)

    layers["blockgroups"] = to_block_groups(votes, src_ids, src_geoms, bg, points, folder, cands, year, counties)
    validate(year, folder, layers, counties)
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
    years = [a for a in argv if a in YEARS] or list(YEARS)
    unknown = [a for a in argv if a not in YEARS]
    if unknown:
        raise SystemExit(f"unknown year(s) {unknown}; choose from {YEARS}")
    years = [y for y in YEARS if y in years]
    t0 = time.time()
    os.makedirs(OUT_DIR, exist_ok=True)
    points = dasymetric_points()
    bg = load_bg_shapes()
    for year in years:
        build_year(year, bg, points, counties or None)
    write_report()
    common.fd_ensure_demographics("CaliforniaMain", BLOCK_VAP20_CSV)   # first-time Census downloads; nothing happens once they exist
    say(f"all done in {time.time() - t0:.0f}s -> {OUT_DIR}")


if __name__ == "__main__":
    main(sys.argv[1:])
