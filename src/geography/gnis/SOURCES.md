# Vendored USGS populated places (offline)

`places.tsv.gz` lets the location order, the job card and the filter tell whether a neighborhood that is not a Census place, such as La Jolla, CA, could be near the candidate's home. It is used only there (`src/geography/neighborhoods.py`). It is never used to decide that two postings are the same job, or that a job board posting matches an alert. There is no network access at runtime.

**Source:** the public-domain USGS Geographic Names Information System (GNIS), topical gazetteer "Populated Places", national text file. Downloaded once on 2026-12-24 (file dated 2026-11-02):

| File | URL | Bytes | SHA-256 |
|---|---|---:|---|
| PopulatedPlaces_National_Text.zip | https://prd-tnm.s3.amazonaws.com/StagedProducts/GeographicNames/Topical/PopulatedPlaces_National_Text.zip | 7,307,224 | `31c835c0512e4f1079f5ae6218aefa948743c61832dc5a21c656c9d2b71e9599` |

**Rebuild** (needs the Census tables in `../census/`):

```
python scripts/build_gnis_places.py Text/PopulatedPlaces_National.txt
```

The build is deterministic.

**Table** (gzip-compressed, tab-separated): the normalized name, the state, and the county GEOIDs of every same-named populated place in that state. Each county is mapped to a metro or micro area through `../census/county_cbsa.tsv`.

What the table leaves out:
- places marked "(historical)";
- places with no county;
- for a name that is also a Census place in that state, the counties the Census place table already lists. The remaining copies count only for a name without a state.

**Rules** (user decision, December 24, 2026):
- **A name with a state:** it is near home when one of the same-named places in that state lies in the home metro area, even if the name is shared. It is not near home when none does.
- **A name that is a Census place in that state:** it means the Census place. The same rule applies to its Census copies only: Buckhead, GA is near an Atlanta home through its copy in Morgan County. Otherwise the metro tables decide, as before. A USGS neighborhood of the same name does not count, so Mountain View, CA stays the city near San Jose, not the San Diego neighborhood.
- **A name without a state:** it is near home only when one copy lies in the home metro area and no other metropolitan area has a city or populated place of that name. When another one does, the place is "not known".

**Limitations:**
- Names that are not USGS populated places (for example, Sorrento Valley) stay "not known".
- A Census place with several copies in one state is near home when any copy is in the home metro area, even if it is the smaller one.
- Connecticut's 2022 planning regions are not in the 2020 county table, so its places are "not known" for a home metro that reaches Connecticut, and not near home for any other.
