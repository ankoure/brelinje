"""Step 3a: read OSM glaciers and coastline through Overpass. READ ONLY.

There is deliberately nothing in this module (or anywhere in brelinje) that
talks to the OSM editing API. One Overpass query per bbox, cached on disk.
"""

from __future__ import annotations

import geopandas as gpd
import requests
from shapely.geometry import LineString, Polygon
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
    lines = [l for l in lines if l is not None]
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
            elif tags.get("natural") == "glacier" and line.is_ring and len(line.coords) >= 4:
                glaciers.append({**meta, "geometry": Polygon(line.coords).buffer(0)})
        elif el["type"] == "relation" and tags.get("natural") == "glacier":
            outers, inners = [], []
            for m in el.get("members", []):
                if m.get("type") != "way" or "geometry" not in m:
                    continue
                (inners if m.get("role") == "inner" else outers).append(_line(m["geometry"]))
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


def load_osm(cfg: Config) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    return parse(fetch(cfg), cfg)


def run(cfg: Config):
    glaciers, coast = load_osm(cfg)
    if glaciers.empty:
        raise SystemExit("Overpass returned no natural=glacier features in the bbox.")
    glaciers.to_file(cfg.data_dir / "osm_glaciers.gpkg", driver="GPKG")
    if not coast.empty:
        coast.to_file(cfg.data_dir / "osm_coastline.gpkg", driver="GPKG")
    print(f"[osm] {len(glaciers)} glacier polygons, {len(coast)} coastline ways")
    return glaciers, coast
