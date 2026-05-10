"""
Position interpolation along a Valhalla route shape.

Given a Route (ordered list of RoutePoints with speeds), this module walks
the geometry at a fixed time step (dt_seconds) and yields a stream of
SimPosition records — the simulated GPS "pings" of a vehicle.

Speed is interpolated linearly between shape vertices so the vehicle
decelerates / accelerates smoothly through corners.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Generator

from .router import Route


@dataclass
class SimPosition:
    trip_id: str
    sim_time_s: float  # seconds from simulation start
    lat: float
    lon: float
    speed_ms: float
    bearing_deg: float
    road_class: str


def interpolate(
    route: Route,
    trip_id: str,
    dt_seconds: float = 2.0,
    t0: float = 0.0,
) -> Generator[SimPosition, None, None]:
    """
    Yield SimPosition records at every dt_seconds along the route.

    The walk advances by speed * dt_seconds metres each step, interpolating
    between RoutePoint vertices.  The final position is always emitted.
    """
    pts = route.points
    if len(pts) < 2:
        return

    # Pre-compute cumulative distance array (metres) for each shape vertex
    dists = [0.0]
    for i in range(1, len(pts)):
        dists.append(
            dists[-1]
            + haversine_m(
                (pts[i - 1].lat, pts[i - 1].lon),
                (pts[i].lat, pts[i].lon),
            )
        )

    total_dist = dists[-1]
    if total_dist < 1.0:
        return

    t = t0
    travelled = 0.0
    seg = 0  # current segment index

    while travelled < total_dist:
        # Advance segment pointer
        while seg < len(pts) - 2 and dists[seg + 1] <= travelled:
            seg += 1

        # Interpolation fraction within this segment
        seg_start = dists[seg]
        seg_end = dists[seg + 1] if seg + 1 < len(dists) else seg_start
        seg_len = seg_end - seg_start

        frac = (travelled - seg_start) / seg_len if seg_len > 0 else 0.0
        frac = max(0.0, min(1.0, frac))

        p0 = pts[seg]
        p1 = pts[min(seg + 1, len(pts) - 1)]

        lat = p0.lat + frac * (p1.lat - p0.lat)
        lon = p0.lon + frac * (p1.lon - p0.lon)
        speed = p0.speed_ms + frac * (p1.speed_ms - p0.speed_ms)
        bearing = bearing_deg((p0.lat, p0.lon), (p1.lat, p1.lon))
        rc = p1.road_class if frac > 0.5 else p0.road_class

        yield SimPosition(
            trip_id=trip_id,
            sim_time_s=t,
            lat=lat,
            lon=lon,
            speed_ms=round(speed, 3),
            bearing_deg=round(bearing, 1),
            road_class=rc,
        )

        if speed <= 0:
            break

        t += dt_seconds
        travelled += speed * dt_seconds

    # Always emit the final destination point
    last = pts[-1]
    yield SimPosition(
        trip_id=trip_id,
        sim_time_s=t,
        lat=last.lat,
        lon=last.lon,
        speed_ms=0.0,
        bearing_deg=0.0,
        road_class=last.road_class,
    )


# ── Geometry helpers ──────────────────────────────────────────────────────────


def haversine_m(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    """Great-circle distance in metres between two (lat, lon) points."""
    R = 6_371_000.0
    lat1, lon1 = math.radians(p1[0]), math.radians(p1[1])
    lat2, lon2 = math.radians(p2[0]), math.radians(p2[1])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return R * 2 * math.asin(math.sqrt(a))


def bearing_deg(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    """Initial bearing (degrees, 0=N clockwise) from p1 to p2."""
    lat1 = math.radians(p1[0])
    lat2 = math.radians(p2[0])
    dlon = math.radians(p2[1] - p1[1])
    x = math.sin(dlon) * math.cos(lat2)
    y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(
        dlon
    )
    return (math.degrees(math.atan2(x, y)) + 360) % 360
