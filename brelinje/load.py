"""Windowed loading of Sentinel-2 L2A bands for the config bbox.

Everything is read straight from the public COGs over HTTPS, restricted to the
bbox, and reprojected onto one fixed grid (config crs / resolution). Loaded
bands are cached as GeoTIFFs under data/.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import odc.stac
import pystac
import rioxarray  # noqa: F401  (registers the .rio accessor)
import xarray as xr
from odc.geo.geobox import GeoBox
from rasterio.warp import transform_bounds

from .config import Config

REFLECTANCE_SCALE = 10000.0
BOA_OFFSET = 1000  # added to DNs from processing baseline 04.00 onwards

_rio_configured = False


def _configure_rio() -> None:
    global _rio_configured
    if not _rio_configured:
        # Public bucket read over HTTPS: no credentials, no directory listings.
        odc.stac.configure_rio(cloud_defaults=True, aws={"aws_unsigned": True})
        _rio_configured = True


def geobox(cfg: Config, resolution: float | None = None) -> GeoBox:
    """The fixed working grid for the bbox (same origin for every scene)."""
    res = resolution or cfg["resolution"]
    w, s, e, n = transform_bounds("EPSG:4326", cfg["crs"], *cfg.bbox, densify_pts=21)
    # Snap outwards to a 60 m lattice so the 10 m and 20 m grids share an origin.
    snap = 60
    w, s = np.floor(w / snap) * snap, np.floor(s / snap) * snap
    e, n = np.ceil(e / snap) * snap, np.ceil(n / snap) * snap
    return GeoBox.from_bbox((w, s, e, n), crs=cfg["crs"], resolution=res)


def _needs_offset(item: pystac.Item) -> bool:
    """True if DNs still carry the +1000 offset of baseline >= 04.00."""
    props = item.properties
    if props.get("earthsearch:boa_offset_applied"):
        return False
    try:
        baseline = float(props.get("s2:processing_baseline", "0"))
    except ValueError:
        baseline = 0.0
    return baseline >= 4.0


def load_scl(item: pystac.Item, cfg: Config, resolution: float = 20) -> np.ndarray:
    """Scene classification for the bbox (nearest neighbour). 0 = no data."""
    _configure_rio()
    ds = odc.stac.load(
        [item],
        bands=[cfg.asset("SCL")],
        geobox=geobox(cfg, resolution),
        resampling="nearest",
        dtype="uint8",
        nodata=0,
    )
    return ds[cfg.asset("SCL")].isel(time=0).values


def load_bands(
    item: pystac.Item,
    cfg: Config,
    bands: list[str],
    use_cache: bool = True,
) -> xr.Dataset:
    """Load spec-named bands (e.g. B03, B11, SCL) on the 10 m working grid.

    Reflectance bands come back as float32 surface reflectance (NaN = no
    data), harmonised across the processing-baseline 04.00 offset change.
    B11 is resampled bilinearly, SCL with nearest neighbour.
    """
    _configure_rio()
    gbox = geobox(cfg)
    # Cache is per grid, so changing the bbox never mixes old and new rasters.
    b = gbox.boundingbox
    grid_tag = (
        f"{b.left:.0f}_{b.bottom:.0f}_{b.right:.0f}_{b.top:.0f}_{cfg['resolution']}"
    )
    cache_dir = cfg.data_dir / item.id / grid_tag
    cache_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, xr.DataArray] = {}

    for band in bands:
        path = cache_dir / f"{band}.tif"
        if use_cache and path.exists():
            out[band] = _read_cached(path)
            continue
        key = cfg.asset(band)
        is_scl = band == "SCL"
        ds = odc.stac.load(
            [item],
            bands=[key],
            geobox=gbox,
            resampling="nearest" if is_scl else "bilinear",
            dtype="uint8" if is_scl else "uint16",
            nodata=0,
        )
        raw = ds[key].isel(time=0)
        if is_scl:
            da = raw
            da.rio.write_nodata(0, inplace=True)
        else:
            dn = raw.astype("float32")
            valid = raw != 0
            if _needs_offset(item):
                dn = dn - BOA_OFFSET
            da = (dn / REFLECTANCE_SCALE).where(valid).astype("float32")
            da.rio.write_nodata(np.nan, inplace=True)
        da = da.drop_vars("time", errors="ignore")
        da.rio.to_raster(path, compress="deflate")
        out[band] = _read_cached(path)

    return xr.Dataset(out)


def _read_cached(path: Path) -> xr.DataArray:
    da = rioxarray.open_rasterio(path, masked=False).squeeze("band", drop=True)
    return da.load()
