"""Step 3a: read OSM glaciers and coastline. READ ONLY.

There is deliberately nothing in this module (or anywhere in brelinje) that
talks to the OSM editing API. The data comes either from one Overpass query
for the bbox or from a Geofabrik regional extract (.osm.pbf); both are
downloaded once and cached on disk.
"""

from __future__ import annotations

import geopandas as gpd
import requests
import shapely
from shapely.geometry import LineString, Polygon, box
from shapely.ops import polygonize, unary_union

from .config import Config, read_json, write_json

USER_AGENT = "brelinje/0.1 (read-only glacier outline comparison)"


def _query(cfg: Config) -> str:
    w, s, e, n = cfg.bbox
    box = f"({s},{w},{n},{e})"
    return (
        f"[out:json][timeout:{cfg['osm']['timeout_s']}];\n"
        "(\n"
        f'  way["natural"="glacier"]{box};\n'
        f'  relation["natural"="glacier"]{box};\n'
        f'  way["natural"="coastline"]{box};\n'
        ");\n"
        "out meta geom;\n"
    )


def fetch(cfg: Config) -> dict:
    """Raw Overpass response; fetched once and then reused from data/."""
    path = cfg.data_dir / "overpass_raw.json"
    if path.exists():
        raw = read_json(path)
        if raw.get("_brelinje_bbox") == list(cfg.bbox):
            print(f"[osm] using cached Overpass response {path}")
            return raw
    resp = requests.post(
        cfg["osm"]["overpass_url"],
        data={"data": _query(cfg)},
        headers={"User-Agent": USER_AGENT},
        timeout=cfg["osm"]["timeout_s"] + 30,
    )
    resp.raise_for_status()
    raw = resp.json()
    raw["_brelinje_bbox"] = list(cfg.bbox)
    write_json(path, raw)
    print(f"[osm] fetched {len(raw.get('elements', []))} elements -> {path}")
    return raw


def _line(geom: list[dict]) -> LineString | None:
    pts = [(p["lon"], p["lat"]) for p in geom if p]
    return LineString(pts) if len(pts) >= 2 else None


def _rings_to_area(lines: list[LineString]):
    lines = [line for line in lines if line is not None]
    if not lines:
        return None
    polys = list(polygonize(unary_union(lines)))
    return unary_union(polys) if polys else None


def parse(raw: dict, cfg: Config) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """(glacier polygons, coastline lines), both in the working CRS."""
    glaciers, coast = [], []
    for el in raw.get("elements", []):
        tags = el.get("tags", {})
        meta = {
            "osm_id": f"{el['type']}/{el['id']}",
            "osm_last_edit": el.get("timestamp"),
            "osm_version": el.get("version"),
            "name": tags.get("name"),
        }
        if el["type"] == "way":
            line = _line(el.get("geometry", []))
            if line is None:
                continue
            if tags.get("natural") == "coastline":
                coast.append({**meta, "geometry": line})
            elif (
                tags.get("natural") == "glacier"
                and line.is_ring
                and len(line.coords) >= 4
            ):
                glaciers.append({**meta, "geometry": Polygon(line.coords).buffer(0)})
        elif el["type"] == "relation" and tags.get("natural") == "glacier":
            outers, inners = [], []
            for m in el.get("members", []):
                if m.get("type") != "way" or "geometry" not in m:
                    continue
                (inners if m.get("role") == "inner" else outers).append(
                    _line(m["geometry"])
                )
            area = _rings_to_area(outers)
            if area is None:
                print(f"[osm] could not build polygon for {meta['osm_id']}")
                continue
            hole = _rings_to_area(inners)
            if hole is not None:
                area = area.difference(hole)
            glaciers.append({**meta, "geometry": area.buffer(0)})

    cols = ["osm_id", "osm_last_edit", "osm_version", "name", "geometry"]
    g = gpd.GeoDataFrame(glaciers, columns=cols, geometry="geometry", crs="EPSG:4326")
    c = gpd.GeoDataFrame(coast, columns=cols, geometry="geometry", crs="EPSG:4326")
    return g.to_crs(cfg["crs"]), c.to_crs(cfg["crs"])


COLS = ["osm_id", "osm_last_edit", "osm_version", "name", "geometry"]


def fetch_pbf(cfg: Config):
    """The regional extract; downloaded once and then reused from data/."""
    path = cfg.data_dir / "osm_extract.osm.pbf"
    if path.exists():
        print(f"[osm] using cached extract {path}")
        return path
    resp = requests.get(
        cfg["osm"]["pbf_url"], headers={"User-Agent": USER_AGENT}, timeout=300
    )
    resp.raise_for_status()
    path.write_bytes(resp.content)
    # "latest" redirects to a dated file; keep which one we got.
    write_json(
        cfg.data_dir / "osm_extract.json",
        {
            "url": resp.url,
            "last_modified": resp.headers.get("Last-Modified"),
            "bytes": len(resp.content),
        },
    )
    print(f"[osm] downloaded {resp.url} ({len(resp.content) / 1e6:.1f} MB) -> {path}")
    return path


def parse_pbf(path, cfg: Config) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """(glacier polygons, coastline lines) touching the bbox, in the working CRS."""
    import osmium

    wkb = osmium.geom.WKBFactory()
    bbox = box(*cfg.bbox)
    glaciers, coast = [], []
    fp = (
        osmium.FileProcessor(str(path))
        .with_locations()
        .with_areas()
        .with_filter(
            osmium.filter.TagFilter(("natural", "glacier"), ("natural", "coastline"))
        )
    )
    for obj in fp:
        natural = obj.tags.get("natural")
        try:
            if obj.is_area() and natural == "glacier":
                geom = shapely.from_wkb(wkb.create_multipolygon(obj))
                osm_id = f"{'way' if obj.from_way() else 'relation'}/{obj.orig_id()}"
                target = glaciers
            elif obj.is_way() and natural == "coastline":
                geom = shapely.from_wkb(wkb.create_linestring(obj))
                osm_id = f"way/{obj.id}"
                target = coast
            else:
                continue
        except RuntimeError as err:  # incomplete or broken geometry in the extract
            print(f"[osm] skipped {obj.id}: {err}")
            continue
        if not geom.intersects(bbox):
            continue
        target.append(
            {
                "osm_id": osm_id,
                "osm_last_edit": obj.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "osm_version": obj.version,
                "name": obj.tags.get("name"),
                "geometry": geom.buffer(0) if target is glaciers else geom,
            }
        )
    g = gpd.GeoDataFrame(glaciers, columns=COLS, geometry="geometry", crs="EPSG:4326")
    c = gpd.GeoDataFrame(coast, columns=COLS, geometry="geometry", crs="EPSG:4326")
    return g.to_crs(cfg["crs"]), c.to_crs(cfg["crs"])


def load_osm(cfg: Config) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    source = cfg["osm"].get("source", "geofabrik")
    if source == "geofabrik":
        return parse_pbf(fetch_pbf(cfg), cfg)
    if source == "overpass":
        return parse(fetch(cfg), cfg)
    raise SystemExit(f"Unknown osm.source '{source}': use 'overpass' or 'geofabrik'.")


def run(cfg: Config):
    glaciers, coast = load_osm(cfg)
    if glaciers.empty:
        raise SystemExit("No natural=glacier features found in the bbox.")
    glaciers.to_file(cfg.data_dir / "osm_glaciers.gpkg", driver="GPKG")
    if not coast.empty:
        coast.to_file(cfg.data_dir / "osm_coastline.gpkg", driver="GPKG")
    print(f"[osm] {len(glaciers)} glacier polygons, {len(coast)} coastline ways")
    return glaciers, coast
