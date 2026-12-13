"""Step 2: map ice with NDSI, mask water with NDWI and cloud with SCL."""

from __future__ import annotations

import geopandas as gpd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import ListedColormap
import numpy as np
import pystac
import rasterio
import rasterio.features
from scipy import ndimage
from shapely.geometry import shape
from shapely.ops import unary_union

from .config import Config, write_json
from .load import geobox, load_bands
from .reference import clip_zone, load_reference, target_outline
from .search import load_scenes, rgb_array

NOT_ICE, ICE, WATER, NODATA = 0, 1, 2, 255


def scene_date(item: pystac.Item) -> str:
    return item.datetime.strftime("%Y-%m-%d")


def indices(ds) -> tuple[np.ndarray, np.ndarray]:
    g, n, s = ds["B03"].values, ds["B08"].values, ds["B11"].values
    with np.errstate(divide="ignore", invalid="ignore"):
        ndsi = (g - s) / (g + s)
        ndwi = (g - n) / (g + n)
    return ndsi, ndwi


def classify_raster(ds, cfg: Config) -> np.ndarray:
    """Per-pixel class: ICE, WATER, NOT_ICE or NODATA (cloud / shadow / missing)."""
    c = cfg["classify"]
    ndsi, ndwi = indices(ds)
    snow_like = ndsi > c["ndsi_threshold"]
    water = ndwi > c["ndwi_water_threshold"]
    min_green = c.get("min_green_reflectance")
    if min_green is not None:
        # Sediment-laden meltwater at the calving front has a low NDWI and a
        # snow-like NDSI, but it is much darker than ice.
        water |= snow_like & (ds["B03"].values < min_green)
    ice = snow_like & ~water
    nodata = np.isin(ds["SCL"].values, c["scl_nodata_classes"])
    max_ndsi = c.get("scl_cloud_max_ndsi")
    if max_ndsi is not None:
        # SCL often labels bright snow as cloud. Cloud is bright in SWIR (low
        # NDSI), snow is not, so only believe SCL where NDSI is not snow-like.
        nodata &= ~(ndsi > max_ndsi)
    nodata |= ds["SCL"].values == 0
    nodata |= ~np.isfinite(ndsi) | ~np.isfinite(ndwi)
    px_km2 = (cfg["resolution"] ** 2) / 1e6

    # Morphological opening removes speckle and one-pixel bridges.
    k = c["opening_px"]
    ice = ndimage.binary_opening(ice & ~nodata, structure=np.ones((k, k), bool))

    # Drop small ice patches.
    ice = _remove_small(ice, c["min_polygon_km2"] / px_km2)

    # Drop floating ice: icebergs and ice melange in front of a calving
    # glacier are bright ice too, but they are mostly bordered by water.
    max_frac = c.get("max_water_border_frac")
    if max_frac is not None:
        lab, n = ndimage.label(ice)
        ring = np.ones((5, 5), bool)
        for i, sl in enumerate(ndimage.find_objects(lab), start=1):
            sl = tuple(slice(max(a.start - 2, 0), a.stop + 2) for a in sl)
            comp = lab[sl] == i
            border = ndimage.binary_dilation(comp, structure=ring) & ~comp
            if border.any() and water[sl][border].mean() > max_frac:
                ice[sl][comp] = False

    # Fill small holes (moulins, debris, melt ponds) but never cloud holes.
    holes = ~ice & ~nodata
    lab, n = ndimage.label(holes)
    if n:
        sizes = ndimage.sum_labels(holes, lab, index=np.arange(1, n + 1))
        border = np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))
        small = np.zeros(n + 1, bool)
        small[1:] = sizes < c["max_hole_km2"] / px_km2
        small[border] = False
        # only true holes: every neighbour must be ice (not nodata)
        candidate = small[lab]
        ring = ndimage.binary_dilation(candidate) & ~candidate
        touches_nodata = np.unique(
            lab[ndimage.binary_dilation(nodata & ring) & candidate]
        )
        small[touches_nodata] = False
        ice |= small[lab]

    out = np.full(ice.shape, NOT_ICE, "uint8")
    out[ice] = ICE
    out[water & ~ice] = WATER
    out[nodata & ~ice] = NODATA
    return out


def _remove_small(mask: np.ndarray, min_px: float) -> np.ndarray:
    lab, n = ndimage.label(mask)
    if not n:
        return mask
    sizes = ndimage.sum_labels(mask, lab, index=np.arange(1, n + 1))
    keep = np.zeros(n + 1, bool)
    keep[1:] = sizes >= min_px
    return keep[lab]


def polygonize(mask: np.ndarray, cfg: Config):
    """Union of pixel polygons where mask is True, in the working CRS."""
    transform = geobox(cfg).transform
    geoms = [
        shape(g)
        for g, v in rasterio.features.shapes(
            mask.astype("uint8"), mask=mask, transform=transform, connectivity=4
        )
        if v == 1
    ]
    return unary_union(geoms) if geoms else None


def _parts(geom) -> list:
    if geom is None or geom.is_empty:
        return []
    return [g for g in getattr(geom, "geoms", [geom]) if g.geom_type == "Polygon"]


def ice_outline(cls: np.ndarray, cfg: Config, zone, target):
    """Simplified ice polygons clipped to the zone and attached to the target."""
    c = cfg["classify"]
    geom = polygonize(cls == ICE, cfg)
    if geom is None:
        return None
    geom = geom.simplify(c["simplify_m"]).buffer(0).intersection(zone)
    parts = [
        p
        for p in _parts(geom)
        if p.area >= c["min_polygon_km2"] * 1e6 and p.intersects(target)
    ]
    return unary_union(parts) if parts else None


def save_class_raster(cls: np.ndarray, cfg: Config, path) -> None:
    gbox = geobox(cfg)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=cls.shape[0],
        width=cls.shape[1],
        count=1,
        dtype="uint8",
        crs=cfg["crs"],
        transform=gbox.transform,
        nodata=NODATA,
        compress="deflate",
    ) as dst:
        dst.write(cls, 1)


def _plot_geom(ax, geom, **kw):
    if geom is None or geom.is_empty:
        return
    gpd.GeoSeries([geom]).boundary.plot(ax=ax, **kw)


def overlay_png(cfg, item, cls, ice, zone, target, scene, path, diffs=None):
    rgb, extent = rgb_array(item, cfg)
    term = target_outline(cfg)
    tx, ty = (
        gpd.GeoSeries.from_xy([term["termlon"]], [term["termlat"]], crs=4326)
        .to_crs(cfg["crs"])
        .iloc[0]
        .coords[0]
    )
    fig, axes = plt.subplots(1, 2, figsize=(18, 11))
    nod = np.ma.masked_where(cls != NODATA, np.ones(cls.shape))
    for ax in axes:
        ax.imshow(rgb, extent=extent)
        ax.imshow(nod, extent=extent, cmap=ListedColormap(["magenta"]), alpha=0.45)
        _plot_geom(ax, zone, color="white", linewidth=0.6, linestyle=":")
        _plot_geom(
            ax,
            target.geometry if hasattr(target, "geometry") else target,
            color="yellow",
            linewidth=1.0,
            linestyle="--",
        )
        _plot_geom(ax, ice, color="cyan", linewidth=1.1)
        ax.ticklabel_format(style="plain")
    zb = zone.bounds
    axes[0].set_xlim(zb[0] - 500, zb[2] + 500)
    axes[0].set_ylim(zb[1] - 500, zb[3] + 500)
    axes[0].set_title("Whole glacier")
    axes[1].set_xlim(tx - 3500, tx + 5500)
    axes[1].set_ylim(ty - 4500, ty + 4500)
    axes[1].set_title("Calving front")
    handles = [
        plt.Line2D([], [], color="cyan", lw=1.5, label="classified ice"),
        plt.Line2D(
            [], [], color="yellow", lw=1.2, ls="--", label="reference (RGI 7.0 / NPI)"
        ),
        plt.Line2D([], [], color="white", lw=1, ls=":", label="clip zone"),
        plt.Rectangle(
            (0, 0),
            1,
            1,
            color="magenta",
            alpha=0.45,
            label="no data (SCL cloud/shadow)",
        ),
    ]
    axes[0].legend(
        handles=handles,
        loc="lower right",
        fontsize=8,
        facecolor="#333",
        labelcolor="white",
    )
    area = ice.area / 1e6 if ice is not None else 0
    fig.suptitle(
        f"{cfg['glacier_name']}  {item.datetime:%Y-%m-%d}  {item.id}   "
        f"ice in clip zone: {area:.1f} km²   ({cfg['classify']['method_label']})",
        fontsize=12,
    )
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)
    print(f"[classify] wrote {path}")


def compare_with_reference(ice, nodata_geom, target_geom, cfg: Config) -> dict:
    """Area difference plus the largest places where the two outlines disagree."""
    term = target_outline(cfg)
    tpt = (
        gpd.GeoSeries.from_xy([term["termlon"]], [term["termlat"]], crs=4326)
        .to_crs(cfg["crs"])
        .iloc[0]
    )
    ref_only = target_geom.difference(ice)
    if nodata_geom is not None:
        ref_only = ref_only.difference(nodata_geom)
    ice_only = ice.difference(target_geom)

    def top(geom, n=6):
        parts = sorted(_parts(geom), key=lambda p: -p.area)[:n]
        pts = gpd.GeoSeries([p.representative_point() for p in parts], crs=cfg["crs"])
        ll = pts.to_crs(4326)
        return [
            {
                "area_km2": round(p.area / 1e6, 3),
                "lon": round(q.x, 4),
                "lat": round(q.y, 4),
                "km_from_terminus": round(p.distance(tpt) / 1000, 1),
            }
            for p, q in zip(parts, ll)
        ]

    ref_area = target_geom.area / 1e6
    ice_area = ice.area / 1e6
    return {
        "reference_area_km2": round(ref_area, 2),
        "ice_area_km2": round(ice_area, 2),
        "area_diff_km2": round(ice_area - ref_area, 2),
        "area_diff_pct": round(100 * (ice_area - ref_area) / ref_area, 2),
        "in_reference_not_ice_km2": round(ref_only.area / 1e6, 2),
        "ice_not_in_reference_km2": round(ice_only.area / 1e6, 2),
        "nodata_in_reference_km2": round(
            (nodata_geom.intersection(target_geom).area / 1e6)
            if nodata_geom is not None
            else 0,
            2,
        ),
        "largest_in_reference_not_ice": top(ref_only),
        "largest_ice_not_in_reference": top(ice_only),
    }


def run(cfg: Config) -> dict:
    scenes = load_scenes(cfg)
    ref = load_reference(cfg)
    target = target_outline(cfg, ref)
    zone = clip_zone(cfg, ref)
    stats: dict = {"method": cfg["classify"]["method_label"], "dates": {}}
    outlines = []

    for window, scene in scenes.items():
        item = scene["item"]
        date = scene_date(item)
        ds = load_bands(item, cfg, ["B03", "B08", "B11", "SCL"])
        cls = classify_raster(ds, cfg)
        save_class_raster(cls, cfg, cfg.data_dir / f"class_{date}.tif")
        ice = ice_outline(cls, cfg, zone, target.geometry)
        nodata_geom = polygonize(cls == NODATA, cfg)
        nodata_zone = (
            nodata_geom.intersection(zone) if nodata_geom is not None else None
        )
        overlay_png(
            cfg,
            item,
            cls,
            ice,
            zone,
            target,
            scene,
            cfg.out_dir / f"overlay_{date}.png",
        )

        entry = {
            "window": window,
            "image_id": item.id,
            "ice_area_km2": round(ice.area / 1e6, 2),
            "nodata_in_zone_km2": round(nodata_zone.area / 1e6, 2)
            if nodata_zone is not None
            else 0,
            "vs_reference": compare_with_reference(
                ice, nodata_geom, target.geometry, cfg
            ),
        }
        stats["dates"][date] = entry
        outlines.append(
            {"window": window, "image_date": date, "image_id": item.id, "geometry": ice}
        )
        r = entry["vs_reference"]
        print(
            f"[classify] {date}: ice {entry['ice_area_km2']} km², reference "
            f"{r['reference_area_km2']} km² ({r['area_diff_pct']:+.1f}%), "
            f"no-data in zone {entry['nodata_in_zone_km2']} km²"
        )

    gdf = gpd.GeoDataFrame(outlines, crs=cfg["crs"])
    gdf.to_file(cfg.data_dir / "ice_outlines.gpkg", driver="GPKG")
    gdf.to_crs(4326).to_file(cfg.out_dir / "ice_outlines.geojson", driver="GeoJSON")
    write_json(cfg.data_dir / "classify_stats.json", stats)
    return stats
