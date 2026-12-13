"""Step 4: suggested_changes.geojson, summary.json and the self-contained web map.

Everything written here is a file for a person to review. Nothing is sent to
OpenStreetMap.
"""

from __future__ import annotations

import base64
import io
import json
from datetime import date, datetime

import geopandas as gpd
import numpy as np
import requests
from PIL import Image
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject, transform_bounds
from shapely.geometry import box, mapping

from .compare import flowlines, load_outlines
from .config import Config, read_json, write_json
from .load import geobox
from .osm import load_osm
from .search import load_scenes, rgb_array

CHANGE_FIELDS = [
    "change_type",
    "area_m2",
    "image_id",
    "image_date",
    "osm_id",
    "osm_last_edit",
    "method",
]


# ---------------------------------------------------------------- geojson


def export_changes(cfg: Config) -> gpd.GeoDataFrame:
    diffs = gpd.read_file(cfg.data_dir / "differences.gpkg")
    out = diffs[CHANGE_FIELDS + ["geometry"]].to_crs(4326)
    out = out.sort_values("area_m2", ascending=False).reset_index(drop=True)
    path = cfg.out_dir / "suggested_changes.geojson"
    out.to_file(path, driver="GeoJSON", COORDINATE_PRECISION=6)
    print(f"[export] wrote {path} ({len(out)} features)")
    return out


# ---------------------------------------------------------------- summary


def export_summary(cfg: Config) -> dict:
    cls = read_json(cfg.data_dir / "classify_stats.json")
    cmp_ = read_json(cfg.data_dir / "compare_stats.json")
    e, r = cmp_["early"]["image_date"], cmp_["recent"]["image_date"]
    years = (date.fromisoformat(r) - date.fromisoformat(e)).days / 365.25
    front = cmp_["front_retreat_early_to_recent"]
    area = {d: v["ice_area_km2"] for d, v in cls["dates"].items()}
    summary = {
        "glacier": cfg["glacier_name"],
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "method": cls["method"],
        "note": "brelinje only suggests changes for human review. It never edits OpenStreetMap.",
        "scenes": {
            d: {"window": v["window"], "image_id": v["image_id"]}
            for d, v in cls["dates"].items()
        },
        "ice_area_km2": area,
        "nodata_in_zone_km2": {
            d: v["nodata_in_zone_km2"] for d, v in cls["dates"].items()
        },
        "area_change_km2": round(area[r] - area[e], 2),
        "area_change_note": (
            "Area is all snow and ice inside the clip zone, so it moves with "
            "seasonal snow patches and cloud masking as well as with the glacier. "
            "Front retreat is the more reliable change measure."
        ),
        "reference": {
            "source": "RGI 7.0 (Norwegian Polar Institute inventory), "
            + cfg["reference"]["rgi_id"],
            "area_km2": cls["dates"][r]["vs_reference"]["reference_area_km2"],
            "recent_vs_reference_pct": cls["dates"][r]["vs_reference"]["area_diff_pct"],
            "early_vs_reference_pct": cls["dates"][e]["vs_reference"]["area_diff_pct"],
        },
        "front_retreat_m": {
            "from": e,
            "to": r,
            "years": round(years, 2),
            "mean_of_flowlines": front["mean_m"],
            "median_of_flowlines": front["median_m"],
            "n_flowlines": front["n_flowlines"],
            "centerline": front["centerline_m"],
            "range": [front["min_m"], front["max_m"]],
            "per_flowline": front["per_flowline_m"],
            "mean_rate_m_per_year": round(front["mean_m"] / years, 1)
            if front["mean_m"] is not None
            else None,
            "sign": "positive = front moved up-glacier (retreat)",
        },
        "osm_vs_recent": {
            "osm_features": cmp_["osm_features_in_zone"],
            "osm_area_in_zone_km2": cmp_["osm_area_in_zone_km2"],
            "recent_ice_area_km2": cmp_["recent_ice_area_km2"],
            "area_difference_km2": round(
                cmp_["recent_ice_area_km2"] - cmp_["osm_area_in_zone_km2"], 2
            ),
            "suggested_retreat": cmp_["suggested_changes"]["retreat"],
            "suggested_advance": cmp_["suggested_changes"]["advance"],
            "suggested_unmapped": cmp_["suggested_changes"]["unmapped"],
            "no_ice_both_dates": cmp_["suggested_changes"]["no_ice_both_dates"],
            "change_types": {
                "retreat": "inside an OSM glacier polygon, ice on the early image, not ice now",
                "no_ice_both_dates": "inside an OSM glacier polygon, not ice on either image "
                "(debris-covered ice, moraine, rock or older retreat: needs a person to judge)",
                "advance": "ice now, just outside an OSM glacier margin",
                "unmapped": "ice now, where OSM has no glacier polygon nearby",
            },
            "front_osm_to_recent_m": {
                "mean_of_flowlines": cmp_["front_retreat_osm_to_recent"]["mean_m"],
                "median_of_flowlines": cmp_["front_retreat_osm_to_recent"]["median_m"],
                "centerline": cmp_["front_retreat_osm_to_recent"]["centerline_m"],
                "range": [
                    cmp_["front_retreat_osm_to_recent"]["min_m"],
                    cmp_["front_retreat_osm_to_recent"]["max_m"],
                ],
                "sign": "positive = recent front is up-glacier of the OSM front",
            },
        },
    }
    path = cfg.out_dir / "summary.json"
    write_json(path, summary)
    print(f"[export] wrote {path}")
    return summary


# ---------------------------------------------------------------- web map

MAPLIBRE_VERSION = "4.7.1"
MAPLIBRE_BASE = f"https://unpkg.com/maplibre-gl@{MAPLIBRE_VERSION}/dist/"


def _vendor(cfg: Config, name: str) -> str:
    """MapLibre JS/CSS, downloaded once and inlined so the page works offline."""
    d = cfg.root / "data" / "vendor"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{MAPLIBRE_VERSION}-{name}"
    if not path.exists():
        resp = requests.get(MAPLIBRE_BASE + name, timeout=60)
        resp.raise_for_status()
        path.write_bytes(resp.content)
    return path.read_text(encoding="utf-8")


def _mercator_image(cfg: Config, item) -> tuple[str, list]:
    """RGB warped to Web Mercator as a JPEG data URI plus its corner lon/lats.

    MapLibre stretches an image between four corners linearly in Mercator
    space, so the UTM raster has to be warped first or it would be misplaced
    by tens of metres at this latitude.
    """
    rgb, _ = rgb_array(item, cfg)
    gbox = geobox(cfg)
    src_bounds = tuple(gbox.boundingbox)
    w, s, e, n = transform_bounds(cfg["crs"], "EPSG:3857", *src_bounds, densify_pts=21)
    scale = (e - w) / (src_bounds[2] - src_bounds[0])  # mercator units per metre
    px = cfg["resolution"] * scale
    width, height = int(round((e - w) / px)), int(round((n - s) / px))
    dst_transform = from_bounds(w, s, e, n, width, height)
    dst = np.zeros((3, height, width), "uint8")
    reproject(
        np.moveaxis(rgb, 2, 0),
        dst,
        src_transform=gbox.transform,
        src_crs=cfg["crs"],
        dst_transform=dst_transform,
        dst_crs="EPSG:3857",
        resampling=Resampling.bilinear,
    )
    buf = io.BytesIO()
    Image.fromarray(np.moveaxis(dst, 0, 2)).save(buf, format="JPEG", quality=82)
    uri = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    lw, ls, le, ln = transform_bounds("EPSG:3857", "EPSG:4326", w, s, e, n)
    corners = [[lw, ln], [le, ln], [le, ls], [lw, ls]]
    return uri, corners


def _fc(gdf: gpd.GeoDataFrame) -> dict:
    gdf = gdf.to_crs(4326)
    feats = []
    for _, row in gdf.iterrows():
        props = {
            k: (None if v is None or v != v else v)
            for k, v in row.drop("geometry").items()
        }
        feats.append(
            {
                "type": "Feature",
                "properties": props,
                "geometry": _round(mapping(row.geometry)),
            }
        )
    return {"type": "FeatureCollection", "features": feats}


def _round(obj, nd=6):
    if isinstance(obj, (list, tuple)):
        return [_round(o, nd) for o in obj]
    if isinstance(obj, float):
        return round(obj, nd)
    if isinstance(obj, dict):
        return {k: _round(v, nd) for k, v in obj.items()}
    return obj


def export_map(cfg: Config, changes: gpd.GeoDataFrame, summary: dict) -> None:
    scenes = load_scenes(cfg)
    outlines = load_outlines(cfg).reset_index()
    osm, _ = load_osm(cfg)
    bbox_utm = box(*geobox(cfg).boundingbox)
    osm = osm[osm.intersects(bbox_utm)].copy()
    osm["geometry"] = osm.geometry.intersection(bbox_utm)

    images = {}
    for window in ("early", "recent"):
        uri, corners = _mercator_image(cfg, scenes[window]["item"])
        images[window] = {
            "url": uri,
            "coordinates": corners,
            "date": scenes[window]["item"].datetime.strftime("%Y-%m-%d"),
            "id": scenes[window]["item"].id,
        }
    lines = gpd.GeoDataFrame(
        [{"offset_m": off, "geometry": g} for off, g in flowlines(cfg).items()],
        crs=cfg["crs"],
    )
    data = {
        "glacier": cfg["glacier_name"],
        "bbox": list(cfg.bbox),
        "images": images,
        "osm": _fc(osm[["osm_id", "osm_last_edit", "name", "geometry"]]),
        "early": _fc(
            outlines[outlines.window == "early"][["image_date", "image_id", "geometry"]]
        ),
        "recent": _fc(
            outlines[outlines.window == "recent"][
                ["image_date", "image_id", "geometry"]
            ]
        ),
        "changes": _fc(changes),
        "flowlines": _fc(lines),
        "summary": summary,
        "links": cfg.get("map_links", []),
    }
    template = (cfg.root / "brelinje" / "map_template.html").read_text(encoding="utf-8")
    html = (
        template.replace("/*__MAPLIBRE_CSS__*/", _vendor(cfg, "maplibre-gl.css"))
        .replace(
            "/*__MAPLIBRE_JS__*/",
            _vendor(cfg, "maplibre-gl.js").replace("</script", "<\\/script"),
        )
        .replace(
            "/*__DATA__*/null",
            json.dumps(data, ensure_ascii=False).replace("</", "<\\/"),
        )
        .replace("__TITLE__", f"brelinje: {cfg['glacier_name']}")
    )
    out = cfg.out_dir / "map"
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(html, encoding="utf-8")
    print(f"[export] wrote {out / 'index.html'} ({len(html) / 1e6:.1f} MB)")


def run(cfg: Config) -> dict:
    changes = export_changes(cfg)
    summary = export_summary(cfg)
    export_map(cfg, changes, summary)
    return summary
