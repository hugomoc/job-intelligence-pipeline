"""Build the offline US metro lookup tables from public US Census Bureau files.

Run once, offline, with locally downloaded copies of the sources listed in
src/geography/census/SOURCES.md:

    python scripts/build_us_metro_tables.py list1_2023.xlsx \
        tab20_zcta520_county20_natl.txt national_place_by_county2020.txt

Outputs (tab-separated, sorted, deterministic) in src/geography/census/:
  cbsa.tsv         code, kind (metro|micro), title
  zip_cbsa.tsv     5-digit ZCTA, code  (only when one CBSA holds > 50% of its land area)
  zip_county.tsv   5-digit ZCTA, comma-joined county GEOIDs it overlaps (every ZCTA),
                   so a resume's ZIP Code and city/state can be checked for conflict
  place_county.tsv normalized place name, state, comma-joined county GEOIDs of every
                   same-named place in that state (every place)
  county_cbsa.tsv  county GEOID, normalized county name, state, then the CBSA code,
                   '-' (outside every CBSA) or '?' (unknown: the state's 2023
                   delineation uses county equivalents absent from the 2020 files)
Callers derive a place's CBSA only when every county of the place belongs to one
CBSA; otherwise they fall back to an unambiguous city/state comparison.
"""
from __future__ import annotations

import csv
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.geography.us_metro import normalize_place  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "src" / "geography" / "census"
_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_PLACE_TYPE = re.compile(
    r"\s+(?:city and borough|consolidated government \(balance\)|metropolitan government \(balance\)|"
    r"metro government \(balance\)|unified government \(balance\)|county \(balance\)|urban county|"
    r"municipality|borough|city|town|village|cdp|plantation|township)$", re.IGNORECASE)


def _xlsx_rows(path):
    """Rows of the first worksheet using only the standard library."""
    with zipfile.ZipFile(path) as book:
        shared = [
            "".join(node.text or "" for node in item.iter(f"{{{_NS['m']}}}t"))
            for item in ElementTree.fromstring(book.read("xl/sharedStrings.xml")).findall("m:si", _NS)
        ]
        sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
    for row in sheet.iter(f"{{{_NS['m']}}}row"):
        values = {}
        for cell in row.findall("m:c", _NS):
            column = re.match(r"[A-Z]+", cell.get("r"))[0]
            value = cell.find("m:v", _NS)
            text = "" if value is None else value.text or ""
            values[column] = shared[int(text)] if cell.get("t") == "s" and text else text
        yield values


def read_delineation(path):
    """County FIPS -> CBSA code, and CBSA code -> (kind, title)."""
    rows = iter(_xlsx_rows(path))
    header = None
    for row in rows:
        if "CBSA Code" in row.values():
            header = {name: column for column, name in row.items()}
            break
    if header is None:
        raise ValueError("delineation header not found")
    county_cbsa, cbsas = {}, {}
    for row in rows:
        code = row.get(header["CBSA Code"], "").strip()
        state = row.get(header["FIPS State Code"], "").strip()
        county = row.get(header["FIPS County Code"], "").strip()
        if not (code.isdigit() and state.isdigit() and county.isdigit()):
            continue
        kind = row.get(header["Metropolitan/Micropolitan Statistical Area"], "")
        cbsas[code] = ("metro" if kind.startswith("Metropolitan") else "micro",
                       row.get(header["CBSA Title"], "").strip())
        county_cbsa[state.zfill(2) + county.zfill(3)] = code
    return county_cbsa, cbsas


def read_zcta(path, county_cbsa):
    """ZCTA -> majority CBSA (land area), and ZCTA -> every overlapping county."""
    land = defaultdict(lambda: defaultdict(int))
    overlaps = defaultdict(set)
    with open(path, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="|"):
            zcta = row["GEOID_ZCTA5_20"].strip()
            county = row["GEOID_COUNTY_20"].strip()
            if not (re.fullmatch(r"\d{5}", zcta) and re.fullmatch(r"\d{5}", county)):
                continue
            part = int(row["AREALAND_PART"] or 0)
            land[zcta][county_cbsa.get(county)] += part
            overlaps[zcta].add(county)
    majority = {}
    for zcta, areas in land.items():
        total = sum(areas.values())
        code, area = max(areas.items(), key=lambda item: (item[1], item[0] or ""))
        if code and total and area * 2 > total:
            majority[zcta] = code
    return majority, overlaps


def read_state_codes(path):
    with open(path, encoding="latin-1", newline="") as handle:
        return {row["STATEFP"].strip().zfill(2): row["STATE"].strip()
                for row in csv.DictReader(handle, delimiter="|")}


def read_counties(path, county_cbsa, state_codes):
    """County GEOID -> (name, state, code, '-' or '?')."""
    names = {}
    with open(path, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="|"):
            geoid = row["GEOID_COUNTY_20"].strip()
            state = state_codes.get(geoid[:2])
            if re.fullmatch(r"\d{5}", geoid) and state:
                names[geoid] = (normalize_place(row["NAMELSAD_COUNTY_20"].strip()), state)
    # A state whose delineation names county equivalents missing from the 2020
    # files (Connecticut planning regions) cannot place its 2020 counties: '?'.
    incomplete = {geoid[:2] for geoid in county_cbsa if geoid not in names}
    return {geoid: (name, state, county_cbsa.get(geoid) or ("?" if geoid[:2] in incomplete else "-"))
            for geoid, (name, state) in names.items()}


def read_places(path):
    """(normalized place name, state) -> every county GEOID of every same-named place."""
    counties = defaultdict(set)
    with open(path, encoding="latin-1", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="|"):
            name = normalize_place(_PLACE_TYPE.sub("", row["PLACENAME"].strip()))
            if name:
                counties[(name, row["STATE"].strip())].add(
                    row["STATEFP"].strip().zfill(2) + row["COUNTYFP"].strip().zfill(3))
    return counties


def main(delineation, zcta, places):
    county_cbsa, cbsas = read_delineation(delineation)
    majority, overlaps = read_zcta(zcta, county_cbsa)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "place_cbsa.tsv").unlink(missing_ok=True)       # superseded by place_county.tsv
    tables = {
        "cbsa.tsv": ("\t".join((code, *cbsas[code])) for code in sorted(cbsas)),
        "zip_cbsa.tsv": (f"{zip_code}\t{code}" for zip_code, code in sorted(majority.items())),
        "zip_county.tsv": (f"{zip_code}\t{','.join(sorted(found))}" for zip_code, found in sorted(overlaps.items())),
        "place_county.tsv": (f"{name}\t{state}\t{','.join(sorted(found))}"
                             for (name, state), found in sorted(read_places(places).items())),
        "county_cbsa.tsv": ("\t".join((geoid, *entry)) for geoid, entry in
                            sorted(read_counties(zcta, county_cbsa, read_state_codes(places)).items())),
    }
    for name, lines in tables.items():
        with open(OUT / name, "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(line + "\n" for line in lines)


if __name__ == "__main__":
    main(*sys.argv[1:4])
