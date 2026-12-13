"""Config loading and shared paths."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass
class Config:
    raw: dict[str, Any]
    path: Path

    def __getitem__(self, key: str) -> Any:
        return self.raw[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.raw.get(key, default)

    @property
    def root(self) -> Path:
        # config/<name>.yaml -> repo root
        return self.path.resolve().parent.parent

    @property
    def data_dir(self) -> Path:
        d = self.root / "data" / self.raw["name"]
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def out_dir(self) -> Path:
        # Default "out"; a second glacier sets out_dir so it does not overwrite the first.
        d = self.root / self.raw.get("out_dir", "out")
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return tuple(self.raw["bbox"])  # type: ignore[return-value]

    def asset(self, band: str) -> str:
        return self.raw["stac"]["assets"][band]


def load_config(path: str | Path) -> Config:
    path = Path(path)
    with open(path, encoding="utf-8") as f:
        return Config(raw=yaml.safe_load(f), path=path)


def read_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
