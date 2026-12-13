"""Step 3b: classified ice vs OSM, and front position along the centerline."""

from __future__ import annotations

import geopandas as gpd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import rasterio
from shapely.geometry import LineString, Point

from .classify import NODATA, WATER, _parts, polygonize
from .config import Config, write_json
from .osm import load_osm
from .reference import clip_zone, load_reference
from .search import load_scenes, rgb_array


def load_outlines(cfg: Config) -> gpd.GeoDataFrame:
    path = cfg.data_dir / "ice_outlines.gpkg"
    if not path.exists():
        raise SystemExit("No ice outlines yet: run `brelinje classify <config>` first.")
    return gpd.read_file(path).set_index("window")


def class_geom(cfg: Config, date: str, value: int):
    with rasterio.open(cfg.data_dir / f"class_{date}.tif") as src:
        cls = src.read(1)
    return polygonize(cls == value, cfg)


def nodata_geom(cfg: Config, date: str):
    return class_geom(cfg, date, NODATA)


# ---------------------------------------------------------------- differences


def differences(
    cfg: Config, recent, nodata, osm: gpd.GeoDataFrame, zone, early=None, water=None
) -> gpd.GeoDataFrame:
    """Retreat / advance / unmapped polygons between OSM glaciers and recent ice."""
    c = cfg["compare"]
    osm_union = osm.geometry.union_all()
    retreat = osm_union.intersection(zone).difference(recent)
    if nodata is not None:
        retreat = retreat.difference(nodata)  # cloud is "unknown", not "no ice"
    # Only call it retreat where the early image shows ice that is gone now,
    # or where there is open water now (water cannot be debris-covered ice, so
    # that is ice lost before the early image). OSM glacier area that is dry
    # and not ice on either date is usually debris-covered ice or a moraine
    # band (which NDSI cannot see), or rock inside a generously drawn outline.
    # A person has to judge those.
    no_ice_both = None
    if early is not None and c.get("retreat_needs_early_ice", True):
        confirmed = early if water is None else early.union(water)
        no_ice_both = retreat.difference(confirmed)
        retreat = retreat.intersection(confirmed)

    not_in_osm = recent.difference(osm_union)

    # Ice outside OSM is only an "advance" if it sits at an OSM glacier margin.
    # Ice further than unmapped_distance_m from every OSM glacier cannot be a
    # moved margin: OSM simply has no glacier there. That ice, and the rest of
    # the same ice body within that distance of it, is "unmapped".
    dist = c.get("unmapped_distance_m")
    unmapped = None
    advance = not_in_osm
    if dist:
        far = not_in_osm.difference(osm_union.buffer(dist))
        if not far.is_empty:
            unmapped = not_in_osm.intersection(far.buffer(dist + 1))
            advance = not_in_osm.difference(unmapped)

    rows = []
    for change_type, geom in (
        ("retreat", retreat),
        ("no_ice_both_dates", no_ice_both),
        ("advance", advance),
        ("unmapped", unmapped),
    ):
        if geom is None or geom.is_empty:
            continue
        d = c["sliver_open_m"]
        if change_type == "retreat" and c.get("retreat_min_width_m"):
            # A moraine band whose edge shifts by a pixel or two between the
            # dates gives long thin "retreat" strips; real retreat is wider.
            d = max(d, c["retreat_min_width_m"] / 2)
        geom = geom.buffer(-d).buffer(d).intersection(geom) if d else geom
        for part in _parts(geom):
            if part.area < c["min_diff_km2"] * 1e6:
                continue
            if change_type in ("retreat", "no_ice_both_dates"):
                idx = osm.geometry.intersection(part).area.idxmax()
            else:
                idx = osm.geometry.distance(part).idxmin()
            rows.append(
                {
                    "change_type": change_type,
                    "area_m2": round(part.area),
                    "osm_id": osm.loc[idx, "osm_id"],
                    "osm_last_edit": osm.loc[idx, "osm_last_edit"],
                    "geometry": part,
                }
            )
    return gpd.GeoDataFrame(
        rows,
        columns=["change_type", "area_m2", "osm_id", "osm_last_edit", "geometry"],
        geometry="geometry",
        crs=cfg["crs"],
    )


# ---------------------------------------------------------------------- front


def flowlines(cfg: Config) -> dict[float, LineString]:
    f = cfg["front"]
    line = (
        gpd.GeoSeries([LineString(f["centerline"])], crs="EPSG:4326")
        .to_crs(cfg["crs"])
        .iloc[0]
    )
    out = {}
    for off in f.get("offsets_m", [0]):
        out[float(off)] = line if off == 0 else line.offset_curve(off)
    return out


def front_along(line: LineString, poly, gap_tol: float) -> float | None:
    """Distance along `line` from its start to the glacier front.

    The front is the down-glacier end of the longest continuous stretch of ice
    on the line. Gaps shorter than gap_tol (crevasses, moraine bands) are
    bridged, so rock near the start or icebergs in the fjord do not matter.
    """
    inter = line.intersection(poly)
    segs = [g for g in getattr(inter, "geoms", [inter]) if g.geom_type == "LineString"]
    spans = sorted(
        tuple(
            sorted(
                (line.project(Point(s.coords[0])), line.project(Point(s.coords[-1])))
            )
        )
        for s in segs
    )
    if not spans:
        return None
    merged = [list(spans[0])]
    for a, b in spans[1:]:
        if a - merged[-1][1] <= gap_tol:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return max(merged, key=lambda m: m[1] - m[0])[1]


def front_positions(cfg: Config, polys: dict) -> dict:
    """Per flowline: distance from line start to the front of each outline."""
    gap = cfg["front"]["gap_tolerance_m"]
    return {
        off: {name: front_along(line, poly, gap) for name, poly in polys.items()}
        for off, line in flowlines(cfg).items()
    }


def _retreat(pos: dict, a: str, b: str) -> dict:
    """Retreat (m, positive = front moved up-glacier) from outline a to b."""
    per_line = {
        off: round(p[a] - p[b], 1)
        for off, p in pos.items()
        if p[a] is not None and p[b] is not None
    }
    vals = list(per_line.values())
    return {
        "centerline_m": per_line.get(0.0),
        "mean_m": round(float(np.mean(vals)), 1) if vals else None,
        "median_m": round(float(np.median(vals)), 1) if vals else None,
        "n_flowlines": len(vals),
        "min_m": min(vals) if vals else None,
        "max_m": max(vals) if vals else None,
        "per_flowline_m": {f"{off:+.0f}": v for off, v in per_line.items()},
    }


# ----------------------------------------------------------------------- plot


def compare_png(cfg, scene, early, recent, osm, diffs, pos, path):
    rgb, extent = rgb_array(scene["item"], cfg)
    lines = flowlines(cfg)
    fig, ax = plt.subplots(figsize=(13, 11))
    ax.imshow(rgb, extent=extent)
    for ct, color in (
        ("no_ice_both_dates", "peru"),
        ("retreat", "red"),
        ("advance", "dodgerblue"),
        ("unmapped", "mediumorchid"),
    ):
        sel = diffs[diffs.change_type == ct]
        if not sel.empty:
            sel.plot(ax=ax, color=color, alpha=0.45)
    osm.boundary.plot(ax=ax, color="orange", linewidth=1.4)
    gpd.GeoSeries([early]).boundary.plot(
        ax=ax, color="yellow", linewidth=1.0, linestyle="--"
    )
    gpd.GeoSeries([recent]).boundary.plot(ax=ax, color="cyan", linewidth=1.0)
    for off, line in lines.items():
        ax.plot(
            *line.xy,
            color="white",
            linewidth=1.2 if off == 0 else 0.6,
            linestyle="-" if off == 0 else ":",
        )
        for name, color in (("osm", "orange"), ("early", "yellow"), ("recent", "cyan")):
            d = pos[off].get(name)
            if d is not None:
                p = line.interpolate(d)
                ax.plot(
                    p.x, p.y, "o", color=color, markersize=5, markeredgecolor="black"
                )
    c = lines[0.0].interpolate(pos[0.0]["recent"] or 0)
    ax.set_xlim(c.x - 4500, c.x + 4500)
    ax.set_ylim(c.y - 4000, c.y + 4000)
    ax.ticklabel_format(style="plain")
    handles = [
        plt.Line2D([], [], color="orange", lw=1.5, label="OSM natural=glacier"),
        plt.Line2D([], [], color="yellow", lw=1.2, ls="--", label="early ice"),
        plt.Line2D([], [], color="cyan", lw=1.2, label="recent ice"),
        plt.Line2D(
            [], [], color="white", lw=1.2, label="flowlines (front markers as dots)"
        ),
        plt.Rectangle(
            (0, 0), 1, 1, color="red", alpha=0.45, label="suggested: retreat"
        ),
        plt.Rectangle(
            (0, 0),
            1,
            1,
            color="peru",
            alpha=0.45,
            label="in OSM, no ice on either date",
        ),
        plt.Rectangle(
            (0, 0), 1, 1, color="dodgerblue", alpha=0.45, label="suggested: advance"
        ),
        plt.Rectangle(
            (0, 0),
            1,
            1,
            color="mediumorchid",
            alpha=0.45,
            label="suggested: unmapped in OSM",
        ),
    ]
    ax.legend(
        handles=handles,
        loc="lower left",
        fontsize=9,
        facecolor="#333",
        labelcolor="white",
    )
    ax.set_title(
        f"{cfg['glacier_name']}: OSM vs classified ice at the front (background {scene['item'].datetime:%Y-%m-%d})"
    )
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)
    print(f"[compare] wrote {path}")


# ------------------------------------------------------------------------ run


def run(cfg: Config) -> dict:
    scenes = load_scenes(cfg)
    outlines = load_outlines(cfg)
    early, recent = outlines.loc["early"], outlines.loc["recent"]
    osm, _coast = load_osm(cfg)
    if osm.empty:
        raise SystemExit("Overpass returned no natural=glacier features in the bbox.")
    zone = clip_zone(cfg, load_reference(cfg))
    osm = osm[osm.intersects(zone)].reset_index(drop=True)
    nodata = nodata_geom(cfg, recent["image_date"])

    water = class_geom(cfg, recent["image_date"], WATER)
    diffs = differences(
        cfg, recent.geometry, nodata, osm, zone, early=early.geometry, water=water
    )
    diffs["image_id"] = recent["image_id"]
    diffs["image_date"] = recent["image_date"]
    diffs["method"] = cfg["classify"]["method_label"]
    diffs.to_file(cfg.data_dir / "differences.gpkg", driver="GPKG")

    osm_union = osm.geometry.union_all()
    pos = front_positions(
        cfg, {"early": early.geometry, "recent": recent.geometry, "osm": osm_union}
    )
    if pos[0.0]["recent"] is None or pos[0.0]["early"] is None:
        raise SystemExit(
            "Centerline does not cross classified ice: check front.centerline."
        )

    by_type = diffs.groupby("change_type")["area_m2"].agg(["count", "sum"])
    stats = {
        "early": {"image_id": early["image_id"], "image_date": early["image_date"]},
        "recent": {"image_id": recent["image_id"], "image_date": recent["image_date"]},
        "osm_features_in_zone": osm[["osm_id", "osm_last_edit", "name"]].to_dict(
            "records"
        ),
        "osm_area_in_zone_km2": round(osm_union.intersection(zone).area / 1e6, 2),
        "recent_ice_area_km2": round(recent.geometry.area / 1e6, 2),
        "suggested_changes": {
            ct: {
                "count": int(by_type.loc[ct, "count"]) if ct in by_type.index else 0,
                "area_km2": round(float(by_type.loc[ct, "sum"]) / 1e6, 3)
                if ct in by_type.index
                else 0.0,
            }
            for ct in ("retreat", "no_ice_both_dates", "advance", "unmapped")
        },
        "front_retreat_early_to_recent": _retreat(pos, "early", "recent"),
        "front_retreat_osm_to_recent": _retreat(pos, "osm", "recent"),
    }
    write_json(cfg.data_dir / "compare_stats.json", stats)
    compare_png(
        cfg,
        scenes["recent"],
        early.geometry,
        recent.geometry,
        osm,
        diffs,
        pos,
        cfg.out_dir / "compare_front.png",
    )
    f1, f2 = (
        stats["front_retreat_early_to_recent"],
        stats["front_retreat_osm_to_recent"],
    )
    print(
        f"[compare] {len(diffs)} suggested changes; front retreat "
        f"{early['image_date']} -> {recent['image_date']}: {f1['mean_m']} m (mean), "
        f"{f1['centerline_m']} m (centerline); OSM -> recent: {f2['mean_m']} m (mean)"
    )
    return stats
