"""Command line entry point: `brelinje <stage> <config>`.

brelinje only reads from OpenStreetMap (one Overpass query). It never writes
to OSM: there is no code path for changesets or uploads.
"""

from __future__ import annotations

import argparse
import importlib

from .config import load_config

# stage name -> module with a run(cfg) function, in pipeline order
STAGES = {
    "search": "brelinje.search",
    "classify": "brelinje.classify",
    "osm": "brelinje.osm",
    "compare": "brelinje.compare",
    "export": "brelinje.export",
}

HELP = {
    "search": "find and rank scenes, write candidates CSV and quicklooks",
    "classify": "map ice for both dates (NDSI/NDWI), write outlines and overlays",
    "osm": "fetch (or reuse cached) OSM glaciers and coastline via Overpass",
    "compare": "difference classified ice against OSM, measure front change",
    "export": "write suggested_changes.geojson, summary.json and the web map",
    "run": "run every stage in order",
}


def _run_stage(name: str, cfg) -> None:
    importlib.import_module(STAGES[name]).run(cfg)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="brelinje", description=__doc__)
    sub = parser.add_subparsers(dest="stage", required=True)
    for name in ["run", *STAGES]:
        p = sub.add_parser(name, help=HELP[name])
        p.add_argument(
            "config", help="path to a config YAML, e.g. config/nordenskiold.yaml"
        )
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    stages = list(STAGES) if args.stage == "run" else [args.stage]
    for name in stages:
        print(f"== {name} ==")
        _run_stage(name, cfg)


if __name__ == "__main__":
    main()
