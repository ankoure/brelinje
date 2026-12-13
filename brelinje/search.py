"""Step 1: find and rank Sentinel-2 scenes, write candidates CSV and quicklooks."""

from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pystac
from pystac_client import Client

from .config import Config, read_json, write_json
from .load import load_bands, load_scl

CSV_FIELDS = [
    "window",
    "year",
    "id",
    "datetime",
    "bbox_cloud_pct",
    "bbox_coverage_pct",
    "bbox_snow_ice_pct",
    "sun_elevation",
    "hours_from_solar_noon",
    "scene_cloud_cover",
    "usable",
    "chosen",
]


def _search(cfg: Config, year: int, start: str, end: str) -> list[pystac.Item]:
    client = Client.open(cfg["stac"]["url"])
    result = client.search(
        collections=[cfg["stac"]["collection"]],
        bbox=list(cfg.bbox),
        datetime=f"{year}-{start}T00:00:00Z/{year}-{end}T23:59:59Z",
        limit=100,
    )
    return list(result.items())


def _hours_from_solar_noon(item: pystac.Item, cfg: Config) -> float:
    w, _, e, _ = cfg.bbox
    solar = item.datetime + timedelta(hours=((w + e) / 2) / 15.0)
    hours = solar.hour + solar.minute / 60 + solar.second / 3600
    return abs(hours - 12.0)


def _scl_stats(item: pystac.Item, cfg: Config) -> dict:
    """Cloud / coverage percentages inside the bbox, from the SCL band."""
    scl = load_scl(item, cfg)
    total = scl.size
    valid = scl != 0
    n_valid = int(valid.sum())
    cloud = np.isin(scl, cfg["scene_selection"]["scl_cloud_classes"])
    return {
        "bbox_coverage_pct": round(100.0 * n_valid / total, 2),
        "bbox_cloud_pct": round(100.0 * int(cloud.sum()) / n_valid, 2)
        if n_valid
        else None,
        "bbox_snow_ice_pct": round(100.0 * int((scl == 11).sum()) / n_valid, 2)
        if n_valid
        else None,
    }


def _evaluate(items: list[pystac.Item], cfg: Config) -> list[dict]:
    cache_path = cfg.data_dir / "scl_stats.json"
    cache = read_json(cache_path) if cache_path.exists() else {}
    if cache.get("_bbox") != list(cfg.bbox):  # stats are only valid for one bbox
        cache = {"_bbox": list(cfg.bbox)}
    todo = [it for it in items if it.id not in cache]
    if todo:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for it, stats in zip(todo, pool.map(lambda i: _scl_stats(i, cfg), todo)):
                cache[it.id] = stats
        write_json(cache_path, cache)

    sel = cfg["scene_selection"]
    rows = []
    for it in items:
        s = cache[it.id]
        usable = (
            s["bbox_cloud_pct"] is not None
            and s["bbox_coverage_pct"] >= sel["min_bbox_coverage_pct"]
            and s["bbox_cloud_pct"] < sel["max_bbox_cloud_pct"]
        )
        rows.append(
            {
                "id": it.id,
                "datetime": it.datetime.strftime("%Y-%m-%dT%H:%M:%SZ"),
                **s,
                "sun_elevation": it.properties.get("view:sun_elevation"),
                "hours_from_solar_noon": round(_hours_from_solar_noon(it, cfg), 2),
                "scene_cloud_cover": it.properties.get("eo:cloud_cover"),
                "usable": usable,
                "chosen": False,
            }
        )
    return rows


def _rank_key(row: dict, cfg: Config):
    binsize = cfg["scene_selection"]["cloud_bin_pct"]
    return (
        int(row["bbox_cloud_pct"] // binsize),
        row["hours_from_solar_noon"],
        row["bbox_cloud_pct"],
    )


def find_scenes(cfg: Config) -> dict:
    """Search both windows, rank by bbox cloud, pick one scene per window."""
    all_rows: list[dict] = []
    chosen: dict[str, dict] = {}
    items_by_id: dict[str, pystac.Item] = {}

    for window, w in cfg["windows"].items():
        for year in w["years"]:
            items = _search(cfg, year, w["start"], w["end"])
            print(f"[search] {window} {year}: {len(items)} items")
            rows = _evaluate(items, cfg)
            for r in rows:
                r["window"], r["year"] = window, year
            items_by_id.update({it.id: it for it in items})
            all_rows.extend(rows)
            usable = sorted(
                (r for r in rows if r["usable"]), key=lambda r: _rank_key(r, cfg)
            )
            pinned = cfg["scene_selection"].get("pinned", {}).get(window)
            if pinned:
                # A person looked at the quicklooks and overrode the ranking.
                usable = [r for r in rows if r["id"] == pinned]
            if usable:
                best = usable[0]
                best["chosen"] = True
                chosen[window] = best
                print(
                    f"[search] {window}: chose {best['id']} "
                    f"({best['bbox_cloud_pct']}% cloud in bbox)"
                )
                break
            print(f"[search] {window} {year}: no usable scene, trying next year")

    all_rows.sort(
        key=lambda r: (
            r["window"],
            r["year"],
            not r["usable"],
            r["bbox_cloud_pct"] if r["bbox_cloud_pct"] is not None else 999,
        )
    )
    csv_path = cfg.out_dir / "scene_candidates.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(all_rows)
    print(f"[search] wrote {csv_path}")

    missing = [w for w in cfg["windows"] if w not in chosen]
    scenes = {
        w: {**row, "item": items_by_id[row["id"]].to_dict()}
        for w, row in chosen.items()
    }
    write_json(cfg.data_dir / "scenes.json", scenes)
    if missing:
        raise SystemExit(
            f"No scene under {cfg['scene_selection']['max_bbox_cloud_pct']}% bbox cloud "
            f"for window(s): {', '.join(missing)}. See {csv_path}."
        )
    return scenes


def load_scenes(cfg: Config) -> dict:
    """Chosen scenes from a previous `search` run: {window: {..., 'item': Item}}."""
    path = cfg.data_dir / "scenes.json"
    if not path.exists():
        raise SystemExit("No chosen scenes yet: run `brelinje search <config>` first.")
    scenes = read_json(path)
    for s in scenes.values():
        s["item"] = pystac.Item.from_dict(s["item"])
    return scenes


def rgb_array(item: pystac.Item, cfg: Config) -> tuple[np.ndarray, tuple]:
    """Stretched 8-bit RGB for the bbox plus its extent in the working CRS."""
    ds = load_bands(item, cfg, ["B04", "B03", "B02"])
    rgb = np.dstack([ds[b].values for b in ("B04", "B03", "B02")])
    nodata = np.isnan(rgb).any(axis=2)
    # Snow and ice are very bright: full 0..1 range with a gamma lift for rock/water.
    rgb = np.clip(np.nan_to_num(rgb), 0, 1) ** (1 / 1.8)
    rgb[nodata] = 0
    x, y = ds["x"].values, ds["y"].values
    half = cfg["resolution"] / 2
    extent = (x.min() - half, x.max() + half, y.min() - half, y.max() + half)
    return (rgb * 255).astype("uint8"), extent


def quicklook(cfg: Config, scene: dict, path=None, title_extra: str = ""):
    item = scene["item"]
    if isinstance(item, dict):
        item = pystac.Item.from_dict(item)
    rgb, extent = rgb_array(item, cfg)
    date = item.datetime.strftime("%Y-%m-%d")
    path = path or cfg.out_dir / f"quicklook_{date}.png"
    fig, ax = plt.subplots(figsize=(11, 10))
    ax.imshow(rgb, extent=extent)
    ax.set_title(
        f"{cfg['glacier_name']}  {item.datetime:%Y-%m-%d %H:%M} UTC  {item.id}\n"
        f"bbox cloud {scene['bbox_cloud_pct']}%  sun elev. {scene['sun_elevation']:.1f}°"
        f"{title_extra}",
        fontsize=10,
    )
    ax.set_xlabel(f"Easting (m, {cfg['crs']})")
    ax.set_ylabel("Northing (m)")
    ax.ticklabel_format(style="plain")
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)
    print(f"[quicklook] wrote {path}")
    return path


def run(cfg: Config) -> dict:
    scenes = find_scenes(cfg)
    for scene in scenes.values():
        quicklook(cfg, scene)
    return scenes
