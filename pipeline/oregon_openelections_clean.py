"""Clean the OpenElections Oregon general-election precinct files (2016, 2018, 2020, 2022).

Reads the raw files from  Election Info/Oregon/OpenElections/raw/  and writes cleaned copies to
Election Info/Oregon/OpenElections/  (the raw files are never changed), plus a cleanup log.
County files in raw/ named  <date>__or__general__<county>__precinct.csv  replace that county's rows
in the statewide file for that year.

Standard library only:  python oregon_openelections_clean.py
"""
import csv
import collections
import glob
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
OE_DIR = os.path.join(HERE, "..", "Election Info", "Oregon", "OpenElections")
RAW_DIR = os.path.join(OE_DIR, "raw")
YEARS = {"2016": "20161108", "2018": "20181106", "2020": "20201103", "2022": "20221108"}
OUT_FIELDS = ["county", "precinct", "office", "district", "party", "candidate", "votes"]

LOG = []


def log(msg):
    LOG.append(msg)
    print(msg)


PARTY_MAP = {
    "DEM": "DEM", "D": "DEM", "REP": "REP", "R": "REP",
    "LBT": "LBT", "LIB": "LBT", "LET": "LBT",
    "IND": "IND", "NAV": "NAV", "CON": "CON", "CST": "CON",
    "PGP": "PGP", "PG": "PGP", "PAC": "PGP", "GRE": "GRN", "GRN": "GRN",
    "PRO": "PRO", "PROG": "PRO", "WFP": "WFP", "WF": "WFP", "WOR": "WFP",
    "IPO": "IPO", "OPP": "OPP", "IND PROG": "IND", "WRI": "",
}
SPECIAL = {
    "write-in": "Write-ins", "write-ins": "Write-ins", "write-in totals": "Write-ins", "writeins": "Write-ins", "writein": "Write-ins",
    "over votes": "Over Votes", "overvotes": "Over Votes", "over": "Over Votes", "overvote": "Over Votes",
    "under votes": "Under Votes", "undervotes": "Under Votes", "under": "Under Votes", "undervote": "Under Votes",
}
TURNOUT = {"Registered Voters", "Ballots Cast", "Ballots Cast Blank"}
SPECIAL_NAMES = set(SPECIAL.values())
LEFT_OUT = {"Commissioner of the Bureau of Labor and Industries"}   # 2022: nonpartisan, and Columbia and Malheur have no results


def norm_county(c):
    return c.strip().title()


def norm_candidate(c):
    c = re.sub(r"\s+", " ", c.strip())
    c = re.sub(r"^(IND|DEM|REP|LBT|PGP|CON|PRO)\s+(?=\w+\s+\w)", "", c)   # a party code typed in front of the name
    return SPECIAL.get(c.lower(), c)


def norm_party(p):
    p = p.strip()
    if not p or p.lower() == "none":
        return ""
    return PARTY_MAP.get(p.upper(), p.upper())


def norm_district(d):
    d = d.strip()
    m = re.fullmatch(r"(?:HD|SD|CD|HOUSE|SENATE)?\s*0*(\d+)", d, re.I)
    return m.group(1) if m else d


def parse_votes(v):
    v = v.strip().replace(",", "")
    return int(v) if re.fullmatch(r"-?\d+", v) else None


def is_county_total_precinct(county, precinct):
    p = precinct.strip().upper()
    return p == "TOTAL" or p == county.upper() + " OR" or p == county.upper() + " COUNTY TOTAL"


def clean_file(path, year, tag):
    """Return cleaned rows from one raw file."""
    out = []
    drop = collections.Counter()
    fixed = collections.Counter()
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            county = norm_county(r["county"])
            if r["county"].strip() != county:
                fixed[(county, "county spelling")] += 1
            precinct = r["precinct"].strip()
            office = r["office"].strip()
            if is_county_total_precinct(county, precinct):
                drop[(county, "county-total row")] += 1
                continue
            if office in TURNOUT:
                drop[("*", "turnout row")] += 1
                continue
            if office in LEFT_OUT:
                drop[("*", f"{office} (left out: nonpartisan, and two counties have no results)")] += 1
                continue
            district = norm_district(r["district"])
            party = r["party"].strip()
            # Crook 2020: the district number was typed into the party column
            if re.fullmatch(r"\d+", party) and not district:
                district = party
                party = ""
                fixed[(county, "district moved out of party column")] += 1
            party = norm_party(party)
            # a statewide race with a legislative district is really the State Senate race (Hood River 2022)
            if office in ("Governor", "President", "U.S. Senate") and district:
                fixed[(county, f"{office} district {district} relabelled State Senate")] += 1
                office = "State Senate"
            votes = parse_votes(r["votes"])
            if votes is None:
                drop[(county, f"blank votes ({office})")] += 1
                continue
            cand = norm_candidate(r["candidate"])
            if office == "President" and "/" in cand:   # "Joseph R. Biden / Kamala D Harris": keep the presidential candidate
                cand = cand.split("/")[0].strip()
            out.append({"county": county, "precinct": precinct, "office": office, "district": district,
                        "party": party, "candidate": cand, "votes": votes})
    # a district-less U.S. House / State House / State Senate row takes the precinct's one district for that office
    districts = collections.defaultdict(set)
    for r in out:
        if r["district"]:
            districts[(r["county"], r["precinct"], r["office"])].add(r["district"])
    kept = []
    for r in out:
        if not r["district"] and r["office"] in ("U.S. House", "State House", "State Senate"):
            ds = districts.get((r["county"], r["precinct"], r["office"]), set())
            if len(ds) == 1:
                r["district"] = next(iter(ds))
                fixed[(r["county"], f"{r['office']} row with no district given the precinct's district")] += 1
            else:
                drop[(r["county"], f"{r['office']} row with no district that could not be placed ({r['candidate']}, {r['votes']})")] += 1
                continue
        kept.append(r)
    out = kept
    # a race in a precinct with only write-in / over / under rows and no candidate is a stub (Umatilla 2020 Attorney General)
    groups = collections.defaultdict(list)
    for r in out:
        groups[(r["county"], r["precinct"], r["office"], r["district"])].append(r)
    stubs = {k for k, v in groups.items() if all(r["candidate"] in SPECIAL_NAMES for r in v)}
    for k in stubs:
        drop[(k[0], f"{k[2]} rows in precincts with no candidate rows")] += len(groups[k])
    out = [r for r in out if (r["county"], r["precinct"], r["office"], r["district"]) not in stubs]
    for (c, what), n in sorted(drop.items()):
        log(f"  [{tag}] dropped {n:>5}  {c}: {what}")
    for (c, what), n in sorted(fixed.items()):
        log(f"  [{tag}] fixed   {n:>5}  {c}: {what}")
    return out


def infer_parties(rows, year):
    """Fill a blank party from the same candidate's other rows (same office); leave unknowns blank."""
    seen = collections.defaultdict(collections.Counter)
    for r in rows:
        if r["party"] and r["candidate"] not in SPECIAL_NAMES:
            seen[(r["office"], r["district"], r["candidate"])][r["party"]] += 1
    n = 0
    for r in rows:
        if not r["party"] and r["candidate"] not in SPECIAL_NAMES:
            c = seen.get((r["office"], r["district"], r["candidate"]))
            if c:
                r["party"] = c.most_common(1)[0][0]
                n += 1
    log(f"  [{year}] filled a missing party from the candidate's other rows: {n}")


_SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}


def _candidate_key(name):
    words = [w for w in re.sub(r"[^\w\s'-]", " ", name.lower()).split() if w not in _SUFFIXES]
    return (words[-1], words[0][0]) if len(words) > 1 else (words[0] if words else "", "")


def unify_candidate_names(rows, year):
    """One candidate is spelled several ways across counties ("Mark R Roberts", "Mark Roberts", "Tobias Reed" for Tobias Read).
    Within one race, names with the same first initial and a surname that is the same or close (a typo, or cut short) become the
    most common spelling. Every change is written to the log so it can be checked."""
    import difflib
    spellings = collections.defaultdict(collections.Counter)
    for r in rows:
        if r["candidate"] not in SPECIAL_NAMES:
            spellings[(r["office"], r["district"])][r["candidate"]] += 1
    rename = {}
    for race, counter in spellings.items():
        reps = []   # (key, canonical spelling)
        for name, _ in counter.most_common():
            sur, ini = _candidate_key(name)
            for (rs, ri), best in reps:
                close = difflib.SequenceMatcher(None, sur, rs).ratio() >= 0.75 or (min(len(sur), len(rs)) >= 3 and (sur.startswith(rs) or rs.startswith(sur)))
                if ini == ri and close:
                    rename[race + (name,)] = best
                    break
            else:
                reps.append(((sur, ini), name))
    for r in rows:
        r["candidate"] = rename.get((r["office"], r["district"], r["candidate"]), r["candidate"])
    log(f"  [{year}] candidate names spelled more than one way, unified: {len(rename)}")
    for (office, district, name), best in sorted(rename.items()):
        log(f"      {office} {district}: {name!r} -> {best!r}")


def race_totals(rows):
    t = collections.Counter()
    for r in rows:
        t[(r["office"], r["district"], r["candidate"])] += r["votes"]
    return t


def main():
    os.makedirs(OE_DIR, exist_ok=True)
    for year, stamp in YEARS.items():
        statewide = os.path.join(RAW_DIR, f"{stamp}__or__general__precinct.csv")
        if not os.path.exists(statewide):
            log(f"{year}: {statewide} not found, skipped")
            continue
        log(f"== {year} ==")
        rows = clean_file(statewide, year, year)
        for cpath in sorted(glob.glob(os.path.join(RAW_DIR, f"{stamp}__or__general__*__precinct.csv"))):
            cname = os.path.basename(cpath).split("__")[3].replace("_", " ").title()
            crows = clean_file(cpath, year, f"{year} {cname} file")
            old = [r for r in rows if r["county"] == cname]
            a, b = race_totals(old), race_totals(crows)
            diffs = {k: (a.get(k, 0), b.get(k, 0)) for k in set(a) | set(b) if a.get(k, 0) != b.get(k, 0)}
            only_county_file = sorted({k[0] for k in diffs if k not in a})
            log(f"  [{year}] {cname} county file: {len(crows)} rows vs {len(old)} in the statewide file; "
                f"{len(diffs)} candidate totals differ; races only in the county file: {only_county_file or 'none'}")
            for k, (x, y2) in sorted(diffs.items())[:8]:
                log(f"      {k}: statewide {x} vs county file {y2}")
            # the county file replaces that county's rows
            rows = [r for r in rows if r["county"] != cname] + crows
        unify_candidate_names(rows, year)
        infer_parties(rows, year)
        rows.sort(key=lambda r: (r["county"], r["office"], r["district"], r["precinct"], r["candidate"]))
        out_path = os.path.join(OE_DIR, f"or_{year}_gen_prec_clean.csv")
        with open(out_path, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=OUT_FIELDS)
            w.writeheader()
            w.writerows(rows)
        log(f"  [{year}] wrote {len(rows)} rows to {os.path.basename(out_path)}")
    with open(os.path.join(OE_DIR, "cleanup_log.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(LOG) + "\n")


if __name__ == "__main__":
    main()
