"""
Central configuration for vehicle-sim.

All tuneable parameters live here so they can be overridden from the CLI,
environment variables, or a future config file without touching other modules.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SimConfig:
    # ── Valhalla ──────────────────────────────────────────────────────────────
    valhalla_url: str = "http://localhost:8002"
    valhalla_timeout: float = 30.0  # seconds per route request
    valhalla_costing: str = "auto"  # auto | truck | bicycle | pedestrian

    # ── Study area ────────────────────────────────────────────────────────────
    # One of: place_name, bbox, or shapefile_path must be set.
    # place_name uses osmnx geocoding (e.g. "Union County, New Jersey, USA")
    area_name: str = "Union County, New Jersey, USA"
    network_type: str = "drive"  # osmnx network type
    bbox: tuple[float, float, float, float] | None = None
    # (north, south, east, west)
    # Union County, NJ approximate bbox:
    #   bbox = (40.702, 40.543, -74.087, -74.368)
    shapefile_path: Path | None = None  # optional boundary clip polygon

    # ── Simulation ────────────────────────────────────────────────────────────
    dt_seconds: float = 2.0  # position interpolation interval (s)
    speed_factor: float = 1.0  # global multiplier on Valhalla speeds
    default_speed_ms: float = 13.9  # fallback ~50 km/h when no edge data
    min_trip_distance_m: float = 500.0  # skip routes shorter than this
    max_od_attempts: int = 5  # retries when route fails or is too short

    # ── Output ────────────────────────────────────────────────────────────────
    db_path: Path = Path("output/simulation.db")
    batch_size: int = 500  # INSERT batch size for positions table

    # ── Concurrency ───────────────────────────────────────────────────────────
    max_workers: int = 4  # ThreadPoolExecutor workers

    # ── Network cache ─────────────────────────────────────────────────────────
    # osmnx can cache graph data locally to avoid repeated downloads
    cache_dir: Path = Path("data/osmnx_cache")
    use_cache: bool = True

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)
        self.cache_dir = Path(self.cache_dir)
        if self.shapefile_path:
            self.shapefile_path = Path(self.shapefile_path)
        # Honour env overrides (useful for CI/testing)
        if url := os.getenv("VALHALLA_URL"):
            self.valhalla_url = url
        if db := os.getenv("VEHICLE_SIM_DB"):
            self.db_path = Path(db)

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if self.use_cache:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
