"""
Valhalla routing client.

Calls the /route endpoint, decodes the encoded polyline shape, and enriches
each shape point with speed (m/s) and road class derived from the maneuver
segments returned by Valhalla.

Falls back to the RoadNetwork's NetworkX router when Valhalla is unreachable
or returns an error.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

import httpx
import polyline as pl

from .config import SimConfig

if TYPE_CHECKING:
    from .network import RoadNetwork, LatLon

logger = logging.getLogger(__name__)


class _PointMeta(TypedDict):
    speed_ms: float
    road_class: str


# Valhalla road class → approximate free-flow speed (m/s) for fallback
_ROAD_CLASS_SPEED: dict[str, float] = {
    "motorway": 31.3,  # ~113 km/h
    "trunk": 25.0,  # ~90  km/h
    "primary": 19.4,  # ~70  km/h
    "secondary": 16.7,  # ~60  km/h
    "tertiary": 13.9,  # ~50  km/h
    "residential": 8.3,  # ~30  km/h
    "service": 5.6,  # ~20  km/h
    "unclassified": 11.1,  # ~40  km/h
}


@dataclass
class RoutePoint:
    lat: float
    lon: float
    speed_ms: float
    road_class: str = "unclassified"


@dataclass
class Route:
    points: list[RoutePoint]
    length_m: float
    duration_s: float
    origin: "LatLon"
    dest: "LatLon"
    source: str = "valhalla"  # "valhalla" | "networkx"

    @property
    def is_empty(self) -> bool:
        """True if the route has fewer than 2 points."""
        return len(self.points) < 2


class ValhallaRouter:
    """
    Thin wrapper around the Valhalla /route HTTP endpoint.

    Parameters
    ----------
    cfg : SimConfig
    network : RoadNetwork | None
        If provided, used as a fallback when Valhalla is unavailable.
    """

    def __init__(self, cfg: SimConfig, network: "RoadNetwork | None" = None) -> None:
        self.cfg = cfg
        self.network = network
        self._client = httpx.Client(
            base_url=cfg.valhalla_url,
            timeout=cfg.valhalla_timeout,
        )
        self._valhalla_ok: bool | None = None  # lazy health check result

    # ── Public API ────────────────────────────────────────────────────────────

    def route(self, origin: "LatLon", dest: "LatLon") -> Route | None:
        """
        Route between origin and dest.  Returns None if no route found.

        Tries Valhalla first; falls back to NetworkX if Valhalla is down.
        """
        if self._is_valhalla_available():
            try:
                return self._valhalla_route(origin, dest)
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                logger.warning(
                    "Valhalla route failed (%s); trying NetworkX fallback", exc
                )

        if self.network is not None:
            return self._nx_route(origin, dest)

        logger.error("No route source available (Valhalla down, no network fallback)")
        return None

    def health_check(self) -> bool:
        """Ping Valhalla /status and return True if healthy."""
        try:
            resp = self._client.get("/status", timeout=5.0)
            resp.raise_for_status()
            self._valhalla_ok = True
            return True
        except Exception:
            self._valhalla_ok = False
            return False

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self) -> "ValhallaRouter":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    # ── Valhalla ──────────────────────────────────────────────────────────────

    def _is_valhalla_available(self) -> bool:
        """Return True if Valhalla is reachable, caching the result."""
        if self._valhalla_ok is None:
            self._valhalla_ok = self.health_check()
        return self._valhalla_ok

    def _valhalla_route(self, origin: "LatLon", dest: "LatLon") -> Route | None:
        """Call the Valhalla /route endpoint and return a Route, or None."""
        payload = {
            "locations": [
                {"lat": origin[0], "lon": origin[1]},
                {"lat": dest[0], "lon": dest[1]},
            ],
            "costing": self.cfg.valhalla_costing,
            "directions_options": {"units": "kilometers"},
        }
        resp = self._client.post("/route", json=payload)

        if resp.status_code == 400:
            # No route found (e.g. disconnected nodes)
            logger.debug("Valhalla 400 for OD %s → %s", origin, dest)
            return None

        resp.raise_for_status()
        data = resp.json()

        trip = data["trip"]
        leg = trip["legs"][0]

        # Decode Valhalla's precision-6 encoded polyline → [(lat, lon), ...]
        shape: list[tuple[float, float]] = pl.decode(leg["shape"], 6)

        # Build per-shape-point metadata from maneuvers
        # Each maneuver covers shape[begin_shape_index : end_shape_index+1]
        # Speed is computed from maneuver length (km) / time (s)
        point_meta: list[_PointMeta] = [
            {"speed_ms": self.cfg.default_speed_ms, "road_class": "unclassified"}
        ] * len(shape)

        for m in leg["maneuvers"]:
            t = m.get("time", 0)
            length_m = m.get("length", 0) * 1000.0
            speed_ms = (
                (length_m / t * self.cfg.speed_factor)
                if t > 0
                else self.cfg.default_speed_ms
            )

            # Valhalla maneuvers don't always carry road_class directly;
            # infer from street_names or use a heuristic from speed
            road_class = _infer_road_class(speed_ms)

            start = m.get("begin_shape_index", 0)
            end = min(m.get("end_shape_index", len(shape) - 1) + 1, len(shape))
            for i in range(start, end):
                point_meta[i] = {"speed_ms": speed_ms, "road_class": road_class}

        points = [
            RoutePoint(
                lat=s[0],
                lon=s[1],
                speed_ms=point_meta[i]["speed_ms"],
                road_class=point_meta[i]["road_class"],
            )
            for i, s in enumerate(shape)
        ]

        summary = trip.get("summary", {})
        return Route(
            points=points,
            length_m=summary.get("length", 0) * 1000.0,
            duration_s=summary.get("time", 0),
            origin=origin,
            dest=dest,
            source="valhalla",
        )

    # ── NetworkX fallback ────────────────────────────────────────────────────

    def _nx_route(self, origin: "LatLon", dest: "LatLon") -> Route | None:
        """Route via the NetworkX fallback graph and return a Route, or None."""
        if self.network is None:
            return None
        shape = self.network.nx_route(origin, dest)
        if not shape:
            return None

        from .interpolator import haversine_m

        # Build RoutePoints from shape; assign speeds from graph edge data
        points: list[RoutePoint] = []
        total_m = 0.0
        total_s = 0.0

        G = self.network.G
        for i, latlon in enumerate(shape):
            if i < len(shape) - 1:
                n1 = self.network.nearest_node(*shape[i])
                n2 = self.network.nearest_node(*shape[i + 1])
                edge_data = G.get_edge_data(n1, n2, 0) or {}
                spd = edge_data.get("speed_kph", 50) / 3.6 * self.cfg.speed_factor
                seg_m = haversine_m(shape[i], shape[i + 1])
                total_m += seg_m
                total_s += seg_m / spd if spd > 0 else 0
                road_class = _infer_road_class(spd)
            else:
                spd = self.cfg.default_speed_ms
                road_class = "unclassified"

            points.append(
                RoutePoint(
                    lat=latlon[0], lon=latlon[1], speed_ms=spd, road_class=road_class
                )
            )

        return Route(
            points=points,
            length_m=total_m,
            duration_s=total_s,
            origin=origin,
            dest=dest,
            source="networkx",
        )


# ── Helpers ───────────────────────────────────────────────────────────────────


def _infer_road_class(speed_ms: float) -> str:
    """Bucket a speed into a road class string (best-effort)."""
    kmh = speed_ms * 3.6
    if kmh >= 100:
        return "motorway"
    if kmh >= 80:
        return "trunk"
    if kmh >= 65:
        return "primary"
    if kmh >= 55:
        return "secondary"
    if kmh >= 45:
        return "tertiary"
    if kmh >= 25:
        return "residential"
    return "service"
