# Vendored US Census geography (offline)

These tables let the application resolve metropolitan and micropolitan areas (CBSAs) **with no network access at runtime**. They are derived from public-domain US Census Bureau files, which were downloaded once on 2026-12-21:

| File | URL | Bytes | SHA-256 |
|---|---|---:|---|
| 2023 CBSA delineation (OMB Bulletin 23-01), list 1 | https://www2.census.gov/programs-surveys/metro-micro/geographies/reference-files/2023/delineation-files/list1_2023.xlsx | 143,798 | `952c4b1e78acbb54e6ec9412434b7602fedacbf021736351a63c181bdb753629` |
| 2020 ZCTA-to-county relationship file | https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_county20_natl.txt | 6,821,287 | `3ed41278d637dc249e0323306f68be8a6c234e3090f4de88ef328dee71aeaaaf` |
| 2020 national place-by-county codes | https://www2.census.gov/geo/docs/reference/codes2020/national_place_by_county2020.txt | 2,736,928 | `9996494d33cf6ee4527491508aa1b8dae85dcff3a979886e19b0b375e5d06ec6` |

**Rebuild:**

```
python scripts/build_us_metro_tables.py list1_2023.xlsx tab20_zcta520_county20_natl.txt national_place_by_county2020.txt
```

The build is deterministic.

**Tables** (tab-separated):

| Table | Contents |
|---|---|
| `cbsa.tsv` | code, metro or micro, title (935 CBSAs) |
| `zip_cbsa.tsv` | ZIP Code Tabulation Area, CBSA. Included only when one CBSA holds more than half of the ZCTA's land area. |
| `zip_county.tsv` | every ZCTA, with every county it overlaps. A resume's ZIP Code and city/state are checked against each other with it. |
| `place_county.tsv` | every normalized place name and state, with the counties of every same-named place in that state. A place has a CBSA only when all of those counties belong to one CBSA. |
| `county_cbsa.tsv` | every county: GEOID, name, state, and its CBSA, `-` when it is outside every CBSA, or `?` when unknown (see Connecticut below). |

**Ambiguity:** a bare place name or "Greater X Area" label names a CBSA only when X is a principal city of exactly one CBSA title, and no same-named Census place elsewhere lies in a different metropolitan area or in an area that cannot be determined. Same-named places in micropolitan areas, or outside every CBSA, are not counted unless they are principal cities themselves. For example, San Diego, TX, in the Alice, TX micropolitan area, does not make "San Diego" ambiguous, while Aurora, IL, in the Chicago metro, does make "Aurora" ambiguous.

**Limitations:**
- ZCTAs approximate USPS ZIP Codes. PO-box-only ZIPs have no ZCTA and resolve to nothing.
- Connecticut uses planning regions in the 2023 delineation but counties in the 2020 relationship files. Connecticut ZIPs and places therefore fall back to the unambiguous city/state rule, and its 2020 counties are marked `?`.
- Neighborhoods that are not Census places (for example, La Jolla) are not in these tables. For the location order, the card and the filter only, `src/geography/neighborhoods.py` reads them from the USGS populated places in `../gnis/` (see `../gnis/SOURCES.md`).
