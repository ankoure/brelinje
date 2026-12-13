# brelinje

brelinje maps how one glacier has changed using Sentinel-2 imagery, compares
the result with the glacier outline in OpenStreetMap, and writes out
*suggested* changes for a person to review. This prototype covers
Nordenskiöldbreen, a tidewater glacier in Billefjorden, Svalbard.

**brelinje only suggests changes. It never edits OpenStreetMap.** There is no
code in it that talks to the OSM editing API: no changesets, no uploads. It
reads OSM once (from a Geofabrik extract or through Overpass) and writes files. Anyone who wants to use
output like this at scale should discuss it with the Norwegian OSM community
first, and follow OSM's import and automated-edit guidelines.

The web maps for the current results are published at
<https://ankoure.github.io/brelinje/> (Nordenskiöldbreen) and
<https://ankoure.github.io/brelinje/kronebreen/> (Kronebreen). A GitHub
Actions workflow deploys the committed maps whenever they change on `main`.

## Run it

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run brelinje run config/nordenskiold.yaml
```

That runs every stage. Each stage can also be rerun on its own:

| Command | What it does |
|---|---|
| `brelinje search <config>` | Finds and ranks scenes, writes `out/scene_candidates.csv` and quicklooks |
| `brelinje classify <config>` | Maps ice for both dates, writes outlines and overlay PNGs |
| `brelinje osm <config>` | Reads OSM glaciers and coastline (Geofabrik extract or Overpass), cached in `data/` |
| `brelinje compare <config>` | Differences against OSM, front position along flowlines |
| `brelinje export <config>` | `suggested_changes.geojson`, `summary.json`, `map/index.html` |

A full run takes a few minutes and reads tens of megabytes: only the bbox
window of each band is read from the cloud-optimised GeoTIFFs, never a whole
scene. Rasters and the Overpass and inventory responses are cached in `data/`
(gitignored); delete it to start from scratch. OSM data comes from the
Geofabrik Svalbard extract by default (a 3 MB `.osm.pbf`, updated daily);
set `osm.source: overpass` in the config to use one live Overpass query
instead. The bbox, date windows,
thresholds and flowline all live in `config/nordenskiold.yaml`.

Outputs in `out/`:

- `suggested_changes.geojson`: one feature per difference polygon (WGS84),
  with `change_type` (`retreat`, `no_ice_both_dates`, `advance` or `unmapped`), `area_m2`, `image_id`, `image_date`, `osm_id`,
  `osm_last_edit` and `method`
- `summary.json`: areas per date, front retreat, OSM-vs-recent difference
- `map/index.html`: a single self-contained page (MapLibre and the imagery are
  inlined; no API keys, no network needed) with a toggle between the two dates
- `quicklook_*.png`, `overlay_*.png`, `compare_front.png`, `ice_outlines.geojson`,
  `scene_candidates.csv` for checking the intermediate steps

## Method

1. **Scenes.** Search Element 84's Earth Search STAC API
   (`sentinel-2-l2a`) for an early and a recent summer window. Rank scenes by
   cloud cover *inside the bbox*, counted from the scene classification band
   (SCL classes 3, 8, 9, 10), then by closeness to solar noon. A person
   confirms the choice from the quicklooks; confirmed scenes are pinned in the
   config.
2. **Ice.** On a 10 m UTM 33N grid: NDSI = (B03 − B11) / (B03 + B11), with ice
   where NDSI > 0.4. Water is masked with NDWI = (B03 − B08) / (B03 + B08)
   above 0.5, plus a brightness floor (B03 < 0.18) for sediment-laden
   meltwater. SCL cloud and shadow pixels become "no data", not "no ice",
   except where NDSI is above 0.8: SCL often labels bright snow as cloud. Ice
   patches with more than half their border on water are dropped as floating
   ice (icebergs and melange). Then
   a 3×3 opening, removal of patches under 0.01 km², filling of small holes,
   polygonising and a 10 m simplification.
3. **Clip.** Keep ice inside the reference outline buffered by 2 km, minus
   neighbouring inventory glaciers, so the buffer captures advance and retreat
   without pulling in the glacier next door. The reference is RGI 7.0, which
   for Svalbard is the Norwegian Polar Institute inventory. It is used for
   clipping and checking, never as input to the classification.
4. **Compare.** Four kinds of difference, all written with a `change_type`:
   - `retreat`: inside an OSM `natural=glacier` polygon, not ice now
     (no-data excluded), at least 60 m wide, and either ice on the early
     image or open water now. Water inside an OSM glacier polygon is ice
     that was lost before the early image.
   - `no_ice_both_dates`: inside an OSM glacier polygon, dry, and not ice on
     either image. Usually a moraine band or debris-covered ice that NDSI
     cannot see, or rock inside the OSM outline. This is a flag for a person
     to judge, not a suggested edit.
   - `advance`: ice now, just outside an OSM glacier margin.
   - `unmapped`: ice now, more than 500 m from any OSM glacier polygon, plus
     the rest of the same ice body within 500 m of it. OSM has no glacier
     there, so it cannot be a moved margin.

   Slivers narrower than 20 m and polygons under 0.005 km² are dropped.
5. **Front.** The front position is where continuous ice ends along a
   hand-drawn flowline. Because a calving front is irregular, the same
   measurement is taken on 13 parallel lines 250 m apart and reported as
   mean, median and range.

The two starting thresholds from the original plan were changed after looking
at the data: NDWI > 0.2 removed bare, crevassed glacier ice (which reaches
about 0.45 here), and trusting SCL fully punched 10 km² of false cloud holes
into the upper glacier.

## Results for Nordenskiöldbreen

| | 2018-07-30 | 2026-08-20 |
|---|---|---|
| Scene | `S2A_33XWH_20180730_0_L2A` | `S2C_33XWH_20260820_2_L2A` |
| Cloud in bbox (SCL) | 2.5% | 3.6% |
| Ice area in clip zone | 201.0 km² | 206.5 km² |
| Difference from reference (206.2 km², dated 2007) | −2.5% | +0.1% |

- **Front retreat, 2018 to 2026:** 181 m as the mean of 13 flowlines, about
  22 m per year. The retreat is uneven. The northern third of the front moved
  back 190 to 750 m, where the ice pulled away from the skerries. The centre
  and south changed by between −58 m (a small advance) and 211 m, and by
  less than 20 m on five of those eight lines. The median of all 13 is 73 m.
- **Published comparison:** Rachlewicz, Szczuciński and Ewertowski (2007)
  report a mean linear retreat of 35 m per year for Nordenskiöldbreen since
  the Little Ice Age, the fastest of the Billefjorden glaciers
  ([Polish Polar Research 28(3), 159–186](https://openpolar.no/Record/ftciteseerx:oai:CiteSeerX.psu:10.1.1.595.4059)).
  Kavan et al. (2023) report that the retreat has slowed since the 1990s as
  the glacier becomes land-terminating
  ([Journal of Glaciology](https://cambridge.org/core/services/aop-cambridge-core/content/view/S0022143023000928)).
  The 22 m per year here is the same order of magnitude and on the slower side.
- **Ice area did not shrink between the two dates** in these numbers. The
  area counts all snow and ice in the clip zone, and the August 2026 scene has
  more late snow patches on the surrounding slopes than the July 2018 scene.
  Front position is the reliable change measure here; the area is not.
- **OSM comparison:** two OSM polygons fall in the clip zone:
  `way/427652843` (Nordenskiöldbreen, 67 km², last edited 2026-08-30) and
  the unnamed `way/490134176` (18 km², last edited 2017-04-28). Together they
  cover 84 km², against 206 km² of classified ice.
  - 13 `unmapped` suggestions, 123.2 km². One polygon of 114 km² is the upper
    glacier and another of 8 km² is the southern tributaries; OSM does not
    map either as glacier. This is a gap in OSM coverage, not a change in the
    ice.
  - 21 `advance` suggestions, 1.4 km², mostly ice just seaward of the OSM
    front and along the north-western margin.
  - 24 `retreat` suggestions, 0.49 km²: places in the front and along the
    northern margin where the 2018 image had ice and the 2026 image does not.
  - 23 `no_ice_both_dates` flags, 1.21 km², almost all of it the medial and
    lateral moraine bands on the southern side.
  - The classified front lies on average 117 m *seaward* of the OSM front.
    The OSM line was edited ten days after the image and is drawn as a few
    straight segments, so it cuts behind the actual ice edge.

## Second glacier: Kronebreen

`config/kronebreen.yaml` runs the same pipeline on Kronebreen in
Kongsfjorden, with the same thresholds and its own bbox, reference outline
and flowline. Outputs go to `out/kronebreen/`.

```sh
uv run brelinje run config/kronebreen.yaml
```

| | 2018-07-30 | 2026-08-27 |
|---|---|---|
| Scene | `S2B_33XVH_20180730_2_L2A` | `S2C_33XVH_20260827_0_L2A` |
| Ice area in clip zone | 289.6 km² | 289.4 km² |
| Difference from reference (295.3 km², dated 2007) | −1.9% | −2.0% |

- **Front retreat, 2018 to 2026:** 2.54 km as the mean of 6 flowlines (range
  2.2 to 2.7 km), about 315 m per year. This has not been checked against a
  published figure.
- **OSM comparison:** the OSM front of `relation/21419742` (Kronebreen, last
  edited 2026-09-20) is about 3.1 km seaward of the 2026 ice front. 9
  `retreat` suggestions cover 9.2 km², nearly all of it open fjord in front
  of the glacier. 8 `unmapped` polygons cover 208.8 km²: as on
  Nordenskiöldbreen, OSM maps only the lower glacier. There are also 22
  `advance` polygons (5.6 km²) and 12 `no_ice_both_dates` flags (1.3 km²)
  that have not been looked at individually.
- **Known false retreat:** about 1 km² at the southern edge of the front is
  glacier ice in mountain shadow on the 2026 image, not retreat.

## Known limits

- **Debris-covered ice** looks like rock to NDSI. The medial and lateral
  moraine bands on the southern side are classified as not ice on both dates.
  They are reported as `no_ice_both_dates`, not as retreat, but brelinje
  cannot tell debris-covered ice from bare rock. A few small retreat polygons
  remain where a band widened between the two dates.
- **Older retreat on land is not reported as retreat.** Ice that disappeared
  before the early image shows as retreat only where there is open water
  now; on dry ground it lands in `no_ice_both_dates`.
- **Floating ice and shadow at a calving front.** Ice melange that touches
  the shore or the glacier is still classified as ice. In the other
  direction, shadowed water-like pixels can make a real, shadow-bordered ice
  patch look like floating ice, so it is dropped (seen at the southern edge
  of the Kronebreen front).
- **Shadows.** Deeply shadowed ice can fall below the brightness floor and
  drop out; the sun is only 20 to 30° above the horizon at this latitude.
- **Seasonal snow** is indistinguishable from glacier ice with these indices.
  Snow patches touching the glacier are counted as ice, and a scene after
  fresh snowfall is unusable (every clear scene from late August to mid
  September 2018 was, which is why the early scene is from July).
- **Resolution.** B03 and B08 are 10 m; B11 and SCL are 20 m and resampled.
  Outline positions are good to a pixel or two at best, so front changes
  under about 20 m are noise.
- **SCL is unreliable over snow and ice.** It labels snow as cloud and misses
  cloud shadow, so scene choice needs a person to look at the quicklook.
- **Calving fronts move seasonally** and with individual calving events. Two
  dates give two snapshots, not a trend.
- **Early date.** Earth Search has no `sentinel-2-l2a` scenes for this area
  in 2016 or 2017, so the baseline is 2018.
- **One flowline set, drawn by hand.** A different line gives a different
  number; the per-line values are in `summary.json`.

## Data and licences

- Copernicus Sentinel data is free and open. Outputs contain modified
  Copernicus Sentinel data (2018, 2026). The OSM wiki page on using it is
  [Sentinel-2](https://wiki.openstreetmap.org/wiki/Sentinel-2); it recommends
  `source=Sentinel-2` on changesets that a person makes from this imagery.
- OpenStreetMap data © OpenStreetMap contributors, ODbL.
- Reference outlines: RGI 7.0 (RGI Consortium, 2023), served by the GLIMS
  GeoServer; the Svalbard outlines come from the Norwegian Polar Institute
  inventory.
