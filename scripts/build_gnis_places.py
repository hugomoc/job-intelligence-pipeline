"""Build the offline neighborhood table from the public-domain USGS GNIS populated places.

Run once, offline, with a locally downloaded and unzipped copy of the file listed in
src/geography/gnis/SOURCES.md:

    python scripts/build_gnis_places.py PopulatedPlaces_National.txt

Output (gzip-compressed, tab-separated, sorted, deterministic): src/geography/gnis/places.tsv.gz
  normalized name, state, comma-joined county GEOIDs of every same-named populated place
  in that state.
For a name that is also a Census place in that state, only the counties the Census place table
does not already list are kept (used only for a name given without a state). Left out: places marked "(historical)" and places with no county.
County GEOIDs are mapped to metro areas at run time through census/county_cbsa.tsv.
"""
from __future__ import annotations

import csv
import gzip
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.geography.us_metro import CENSUS_DIR, normalize_place  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "src" / "geography" / "gnis" / "places.tsv.gz"


def _census(name):
    with (CENSUS_DIR / name).open(encoding="utf-8") as handle:
        return [line.rstrip("\n").split("\t") for line in handle if line.strip()]


def build(source: Path) -> dict:
    state_by_fips = {geoid[:2]: state for geoid, _, state, _ in _census("county_cbsa.tsv")}
    census_places = {(name, state): set(ids.split(",")) for name, state, ids in _census("place_county.tsv")}
    places = defaultdict(set)
    with source.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="|"):
            if row["feature_class"] != "Populated Place" or "(historical)" in row["feature_name"]:
                continue
            fips, county = row["state_numeric"].strip(), row["county_numeric"].strip()
            state = state_by_fips.get(fips)
            if not (state and county.isdigit()):
                continue
            name = normalize_place(row["feature_name"])
            geoid = fips + county.zfill(3)
            if name and geoid not in census_places.get((name, state), ()):
                places[(name, state)].add(geoid)
    return places


def main(argv):
    if len(argv) != 2:
        raise SystemExit(__doc__)
    places = build(Path(argv[1]))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(f"{name}\t{state}\t{','.join(sorted(counties))}\n" for (name, state), counties in sorted(places.items()))
    with OUT.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as handle:
        handle.write(text.encode("utf-8"))
    print(f"{len(places)} names -> {OUT}")


if __name__ == "__main__":
    main(sys.argv)
