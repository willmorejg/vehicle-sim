"""
Simulation orchestration.

Ties together RoadNetwork → ValhallaRouter → interpolate → Recorder.

Each "run" creates one simulation record and spawns N vehicle trips via a
thread pool.  Trips that fail routing are retried up to max_od_attempts
times with fresh OD pairs.
"""

from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable

from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)

from .config import SimConfig
from .interpolator import interpolate
from .network import RoadNetwork
from .recorder import Recorder
from .router import Route, ValhallaRouter

logger = logging.getLogger(__name__)


@dataclass
class SimResult:
    simulation_id: str
    trips_attempted: int
    trips_complete: int
    trips_failed: int
    total_positions: int
    total_distance_m: float
    errors: list[str] = field(default_factory=list)


class Simulator:
    """
    Runs a batch of vehicle trips and records them to SQLite.

    Parameters
    ----------
    cfg : SimConfig
    network : RoadNetwork
    label : str
        Human-readable name stored in the simulations table.
    on_trip_complete : callable, optional
        Callback(trip_id, route) fired after each trip is recorded.
    """

    def __init__(
        self,
        cfg: SimConfig,
        network: RoadNetwork,
        label: str = "",
        on_trip_complete: Callable[[str, Route], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.network = network
        self.label = label or f"sim-{uuid.uuid4().hex[:8]}"
        self.on_trip_complete = on_trip_complete

    def run(self, n_trips: int, seed: int | None = None) -> SimResult:
        """
        Simulate n_trips vehicle journeys.

        OD pairs are sampled from the road network graph.  Each trip is
        routed via Valhalla, interpolated, and written to the DB.
        """
        self.cfg.ensure_dirs()

        od_gen = self.network.sample_od_pairs(
            n_trips * self.cfg.max_od_attempts,
            min_distance_m=self.cfg.min_trip_distance_m,
            seed=seed,
        )
        od_pairs = list(od_gen)

        result = SimResult(
            simulation_id="",
            trips_attempted=0,
            trips_complete=0,
            trips_failed=0,
            total_positions=0,
            total_distance_m=0.0,
        )

        # Each thread gets its own Recorder instance (one SQLite connection)
        # and a shared ValhallaRouter (httpx.Client is thread-safe for reads)
        router = ValhallaRouter(self.cfg, network=self.network)

        # Health check before kicking off workers
        if not router.health_check():
            logger.warning(
                "Valhalla is not available at %s — will use NetworkX fallback",
                self.cfg.valhalla_url,
            )

        lock = threading.Lock()
        recorder_main = Recorder(self.cfg)
        recorder_main.open()

        sim_id = recorder_main.begin_simulation(self.label)
        result.simulation_id = sim_id
        logger.info("Simulation %s started (%d trips)", sim_id[:8], n_trips)

        progress = _make_progress()
        task = progress.add_task(f"[cyan]{self.label}", total=n_trips)

        completed = 0
        od_index = 0

        def do_trip() -> tuple[bool, int, float, str | None]:
            """Return (success, n_positions, distance_m, error_msg)."""
            nonlocal od_index

            recorder = Recorder(self.cfg)
            recorder.open()

            for _ in range(self.cfg.max_od_attempts):
                with lock:
                    if od_index >= len(od_pairs):
                        recorder.close()
                        return False, 0, 0.0, "OD pool exhausted"
                    origin, dest = od_pairs[od_index]
                    od_index += 1

                route = router.route(origin, dest)
                if route is None or route.is_empty:
                    continue
                if route.length_m < self.cfg.min_trip_distance_m:
                    continue

                trip_id = recorder.begin_trip(sim_id, origin, dest, route)

                n_pos = 0
                for pos in interpolate(route, trip_id, self.cfg.dt_seconds):
                    recorder.buffer_position(pos)
                    n_pos += 1
                recorder.flush()
                recorder.end_trip(trip_id, n_pos)
                recorder.close()

                if self.on_trip_complete:
                    self.on_trip_complete(trip_id, route)

                return True, n_pos, route.length_m, None

            recorder.close()
            return False, 0, 0.0, "max_od_attempts exceeded"

        with progress:
            with ThreadPoolExecutor(max_workers=self.cfg.max_workers) as pool:
                futures = [pool.submit(do_trip) for _ in range(n_trips)]
                for fut in as_completed(futures):
                    result.trips_attempted += 1
                    ok, n_pos, dist_m, err = fut.result()
                    if ok:
                        result.trips_complete += 1
                        result.total_positions += n_pos
                        result.total_distance_m += dist_m
                        completed += 1
                        progress.advance(task)
                    else:
                        result.trips_failed += 1
                        if err:
                            result.errors.append(err)

        recorder_main.end_simulation(sim_id, status="complete")
        recorder_main.close()
        router.close()

        logger.info(
            "Simulation %s complete: %d/%d trips, %d positions, %.1f km",
            sim_id[:8],
            result.trips_complete,
            n_trips,
            result.total_positions,
            result.total_distance_m / 1000,
        )
        return result


def _make_progress() -> Progress:
    """Build a Rich Progress bar with spinner, bar, count, percentage, and elapsed time."""
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
    )
