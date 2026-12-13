"""Reference glacier inventory (RGI 7.0 via the GLIMS WFS), cached in data/.

Used for clipping to the target glacier and for checking results only.
"""

from __future__ import annotations

import geopandas as gpd
import requests
from shapely.geometry.base import BaseGeometry

from .config import Config


def load_reference(cfg: Config) -> gpd.GeoDataFrame:
    """All inventory glaciers touching the bbox, in the working CRS."""
    ref = cfg["reference"]
    path = cfg.data_dir / "reference_rgi7.geojson"
    cached_bbox = cfg.data_dir / "reference_rgi7.bbox"
    bbox_str = ",".join(str(v) for v in cfg.bbox)
    if (
        not path.exists()
        or not cached_bbox.exists()
        or cached_bbox.read_text() != bbox_str
    ):
        resp = requests.get(
            ref["wfs_url"],
            params={
                "service": "WFS",
                "version": "2.0.0",
                "request": "GetFeature",
                "typeNames": ref["layer"],
                "outputFormat": "application/json",
                "srsName": "EPSG:4326",
                "bbox": bbox_str + ",urn:ogc:def:crs:OGC:1.3:CRS84",
            },
            headers={"User-Agent": "brelinje/0.1 (glacier outline prototype)"},
            timeout=120,
        )
        resp.raise_for_status()
        path.write_bytes(resp.content)
        cached_bbox.write_text(bbox_str)
        print(f"[reference] fetched inventory outlines -> {path}")
    gdf = gpd.read_file(path).set_crs("EPSG:4326", allow_override=True)
    gdf["geometry"] = gdf.geometry.force_2d().make_valid()
    return gdf.to_crs(cfg["crs"])


def target_outline(cfg: Config, gdf: gpd.GeoDataFrame | None = None) -> gpd.GeoSeries:
    gdf = load_reference(cfg) if gdf is None else gdf
    row = gdf[gdf["rgi_id"] == cfg["reference"]["rgi_id"]]
    if row.empty:
        raise SystemExit(
            f"Reference glacier {cfg['reference']['rgi_id']} not found in bbox"
        )
    return row.iloc[0]


def clip_zone(cfg: Config, gdf: gpd.GeoDataFrame | None = None) -> BaseGeometry:
    """Target outline buffered (so advance/retreat is captured) minus neighbours.

    The glacier shares ice divides with its neighbours; without removing them
    the buffer would pull in a strip of every adjacent glacier.
    """
    gdf = load_reference(cfg) if gdf is None else gdf
    ref = cfg["reference"]
    target = target_outline(cfg, gdf).geometry
    zone = target.buffer(ref["buffer_m"])
    if ref.get("exclude_neighbours", True):
        others = gdf[gdf["rgi_id"] != ref["rgi_id"]].geometry.union_all()
        zone = zone.difference(others).union(target)
    return zone
