"""
Road network loading and origin-destination node sampling.

Strategy
--------
osmnx handles the graph (nodes, edges, spatial index) while Valhalla handles
the actual routing.  We use osmnx here only for:

  1. Downloading / caching the drivable graph for the study area.
  2. Sampling candidate OD nodes (random, weighted, or from a GeoDataFrame).
  3. Optionally clipping the graph to a shapefile boundary polygon.
  4. Providing a NetworkX fallback router when Valhalla is unavailable.

This keeps the two concerns cleanly separated: osmnx = *what roads exist*,
Valhalla = *how to drive between two points*.
"""

from __future__ import annotations

import logging
import random
from pathlib import Path
from typing import Generator

import geopandas as gpd
import networkx as nx
import osmnx as ox

from .config import SimConfig

logger = logging.getLogger(__name__)

# (lat, lon) tuple alias
LatLon = tuple[float, float]


class RoadNetwork:
    """Wraps an osmnx MultiDiGraph for the study area."""

    def __init__(self, G: nx.MultiDiGraph) -> None:
        self.G = G
        self._nodes_gdf: gpd.GeoDataFrame | None = None
        self._edges_gdf: gpd.GeoDataFrame | None = None
        self._node_ids: list[int] | None = None

    # ── Constructors ──────────────────────────────────────────────────────────

    @classmethod
    def from_config(cls, cfg: SimConfig) -> "RoadNetwork":
        """Select loading strategy based on config."""
        _configure_osmnx(cfg)
        if cfg.shapefile_path:
            return cls.from_shapefile_boundary(
                cfg.shapefile_path, network_type=cfg.network_type
            )
        if cfg.bbox:
            north, south, east, west = cfg.bbox
            return cls.from_bbox(north, south, east, west, cfg.network_type)
        return cls.from_place(cfg.area_name, cfg.network_type)

    @classmethod
    def from_place(cls, place_name: str, network_type: str = "drive") -> "RoadNetwork":
        logger.info(
            "Downloading graph for '%s' (network_type=%s)…", place_name, network_type
        )
        G = ox.graph_from_place(place_name, network_type=network_type)
        G = ox.add_edge_speeds(G)
        G = ox.add_edge_travel_times(G)
        logger.info(
            "Graph loaded: %d nodes, %d edges", G.number_of_nodes(), G.number_of_edges()
        )
        return cls(G)

    @classmethod
    def from_bbox(
        cls,
        north: float,
        south: float,
        east: float,
        west: float,
        network_type: str = "drive",
    ) -> "RoadNetwork":
        logger.info(
            "Downloading graph for bbox N%.4f S%.4f E%.4f W%.4f…",
            north,
            south,
            east,
            west,
        )
        G = ox.graph_from_bbox(
            bbox=(north, south, east, west), network_type=network_type
        )
        G = ox.add_edge_speeds(G)
        G = ox.add_edge_travel_times(G)
        logger.info(
            "Graph loaded: %d nodes, %d edges", G.number_of_nodes(), G.number_of_edges()
        )
        return cls(G)

    @classmethod
    def from_shapefile_boundary(
        cls, shapefile_path: Path, network_type: str = "drive"
    ) -> "RoadNetwork":
        """Load a drivable graph clipped to the polygon(s) in a shapefile."""
        logger.info("Loading boundary shapefile: %s", shapefile_path)
        gdf = gpd.read_file(shapefile_path).to_crs("EPSG:4326")
        polygon = gdf.union_all()  # merge all features into one polygon
        logger.info("Downloading graph clipped to shapefile boundary…")
        G = ox.graph_from_polygon(polygon, network_type=network_type)
        G = ox.add_edge_speeds(G)
        G = ox.add_edge_travel_times(G)
        logger.info(
            "Graph loaded: %d nodes, %d edges", G.number_of_nodes(), G.number_of_edges()
        )
        return cls(G)

    # ── Properties ────────────────────────────────────────────────────────────

    @property
    def nodes_gdf(self) -> gpd.GeoDataFrame:
        if self._nodes_gdf is None:
            self._nodes_gdf, self._edges_gdf = ox.graph_to_gdfs(self.G)
        return self._nodes_gdf

    @property
    def edges_gdf(self) -> gpd.GeoDataFrame:
        if self._edges_gdf is None:
            self._nodes_gdf, self._edges_gdf = ox.graph_to_gdfs(self.G)
        return self._edges_gdf

    @property
    def node_ids(self) -> list[int]:
        if self._node_ids is None:
            self._node_ids = list(self.G.nodes)
        return self._node_ids

    def node_latlon(self, node_id: int) -> LatLon:
        data = self.G.nodes[node_id]
        return (data["y"], data["x"])  # (lat, lon)

    # ── OD Sampling ───────────────────────────────────────────────────────────

    def sample_od_pairs(
        self,
        n: int,
        min_distance_m: float = 500.0,
        seed: int | None = None,
    ) -> Generator[tuple[LatLon, LatLon], None, None]:
        """
        Yield (origin_latlon, dest_latlon) pairs.

        Pairs where the Euclidean distance between nodes is below
        min_distance_m are skipped — Valhalla will still be asked to route,
        but this filters obviously trivial trips early.
        """
        rng = random.Random(seed)
        ids = self.node_ids
        yielded = 0
        attempts = 0

        # rough metres-per-degree at mid-NJ latitude (~40.6°)
        DEG_TO_M = 88_500.0

        while yielded < n:
            attempts += 1
            if attempts > n * 20:
                raise RuntimeError(
                    f"Could not sample {n} OD pairs after {attempts} attempts. "
                    "Check that min_distance_m is not too large for the study area."
                )
            o_id = rng.choice(ids)
            d_id = rng.choice(ids)
            if o_id == d_id:
                continue
            o = self.node_latlon(o_id)
            d = self.node_latlon(d_id)
            dist_m = ((o[0] - d[0]) ** 2 + (o[1] - d[1]) ** 2) ** 0.5 * DEG_TO_M
            if dist_m < min_distance_m:
                continue
            yield o, d
            yielded += 1

    def nearest_node(self, lat: float, lon: float) -> int:
        """Return the nearest graph node to a (lat, lon) point."""
        return ox.nearest_nodes(self.G, X=lon, Y=lat)

    # ── NetworkX fallback router ───────────────────────────────────────────────

    def nx_route(self, origin: LatLon, dest: LatLon) -> list[LatLon] | None:
        """
        Shortest-path route using NetworkX + travel_time weights.
        Returns a list of (lat, lon) shape points, or None if no path exists.
        Used as fallback when Valhalla is unavailable.
        """
        try:
            o_node = self.nearest_node(*origin)
            d_node = self.nearest_node(*dest)
            path = nx.shortest_path(self.G, o_node, d_node, weight="travel_time")
            return [self.node_latlon(n) for n in path]
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return None

    # ── Info ──────────────────────────────────────────────────────────────────

    def summary(self) -> dict:
        stats = ox.basic_stats(self.G)
        return {
            "nodes": self.G.number_of_nodes(),
            "edges": self.G.number_of_edges(),
            "total_length_km": round(stats.get("edge_length_total", 0) / 1000, 1),
            "avg_node_degree": round(stats.get("k_avg", 0), 2),
        }


def _configure_osmnx(cfg: SimConfig) -> None:
    """Apply osmnx settings from config."""
    if cfg.use_cache:
        ox.settings.use_cache = True
        ox.settings.cache_folder = str(cfg.cache_dir)
    else:
        ox.settings.use_cache = False
    ox.settings.log_console = False
