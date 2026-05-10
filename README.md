# vehicle-sim

Simulate vehicle movement along real OSM road networks using Valhalla for routing
and record GPS-like position streams to SQLite.

## Architecture

```text
osmnx  ──► RoadNetwork   (graph load, OD node sampling, NetworkX fallback)
                │
                ▼
Valhalla ──► ValhallaRouter  (HTTP /route, per-maneuver speed)
                │
                ▼
            interpolate()    (time-stepped position stream)
                │
                ▼
            Recorder         (SQLite: simulations / trips / positions)
```

**Why osmnx + Valhalla (not shapefiles alone)?**

| Concern | Tool |
| --- | --- |
| What roads exist / spatial coverage | osmnx (backed by OSM Overpass) |
| OD node sampling | osmnx graph nodes |
| Routing (turn restrictions, one-ways, speeds) | Valhalla |
| Fallback when Valhalla is down | osmnx → NetworkX shortest-path |
| Study area clipping | optional shapefile boundary |

A shapefile approach would mean reinventing routing on top of raw TIGER/OSM geometry,
which is exactly what osmnx + Valhalla already do well.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) package manager
- A running Valhalla instance (see [Valhalla container](#valhalla-container))

## Setup

```bash
# install uv if not already present
curl -LsSf https://astral.sh/uv/install.sh | sh

cd vehicle-sim
uv sync
```

## Usage

### Run a simulation

```bash
# 100 trips in Union County, NJ (default area)
uv run vehicle-sim run 100

# Custom area by place name
uv run vehicle-sim run 50 --area "Elizabeth, New Jersey, USA"

# Explicit bounding box (N S E W)
uv run vehicle-sim run 200 --bbox 40.702 40.543 -74.087 -74.368

# Clip to a shapefile boundary
uv run vehicle-sim run 100 --shapefile data/union_county.shp

# Truck routing, 5-second sample interval, 8 workers
uv run vehicle-sim run 100 --costing truck --dt 5.0 --workers 8

# Reproducible run with fixed seed
uv run vehicle-sim run 100 --seed 42

# Custom Valhalla URL
uv run vehicle-sim --valhalla-url http://valhalla:8002 run 100
```

### Check status

```bash
uv run vehicle-sim status
```

### Export results

```bash
# CSV to file
uv run vehicle-sim export abc12345 --format csv --out output/trips.csv

# GeoJSON (pipe to geojsonio, QGIS, etc.)
uv run vehicle-sim export abc12345 --format geojson --out output/trips.geojson

# JSON Lines to stdout
uv run vehicle-sim export abc12345 --format jsonl | head
```

### Health check

```bash
uv run vehicle-sim check
uv run vehicle-sim check --area "Westfield, New Jersey, USA"
```

### Web viewer

Start the FastAPI viewer to browse simulations and visualize trips on an interactive map:

```bash
uv run vehicle-sim serve
uv run vehicle-sim serve --host 0.0.0.0 --port 8080
```

Then open `http://localhost:8000` in a browser.  The viewer reads from the same SQLite
database and provides:

- `/` — list of all simulations
- `/sim/{sim_id}` — summary and trip list for a simulation
- `/trip/{trip_id}` — Leaflet map of a single trip
- `/api/trip/{trip_id}/positions` — raw position JSON for a trip

The database path defaults to `output/simulation.db` and can be overridden with the
`VEHICLE_SIM_DB` environment variable.

## Python API

```python
from vehicle_sim.config import SimConfig
from vehicle_sim.network import RoadNetwork
from vehicle_sim.simulator import Simulator

cfg = SimConfig(
    area_name="Union County, New Jersey, USA",
    valhalla_url="http://localhost:8002",
    dt_seconds=2.0,
    max_workers=4,
)

network = RoadNetwork.from_config(cfg)
sim = Simulator(cfg, network, label="my-run")
result = sim.run(n_trips=100, seed=42)

print(f"Recorded {result.total_positions:,} positions for {result.trips_complete} trips")
```

### Key classes

| Class | Module | Purpose |
| --- | --- | --- |
| `SimConfig` | `vehicle_sim.config` | All tuneable parameters |
| `RoadNetwork` | `vehicle_sim.network` | Graph loading and OD sampling |
| `ValhallaRouter` | `vehicle_sim.router` | Valhalla HTTP client with NetworkX fallback |
| `Simulator` | `vehicle_sim.simulator` | Orchestrates a parallel batch of trips |
| `Recorder` | `vehicle_sim.recorder` | SQLite write buffer and query helpers |

## Database schema

```sql
-- One row per simulation run
simulations(id, label, area_name, costing, dt_seconds, created_at, finished_at, status)

-- One row per OD pair routed
trips(id, simulation_id, origin_lat, origin_lon, dest_lat, dest_lon,
      route_length_m, route_duration_s, route_source, position_count, created_at, status)

-- One row per interpolated GPS ping
positions(id, trip_id, sim_time_s, lat, lon, speed_ms, bearing_deg, road_class)
```

`route_source` is `'valhalla'` or `'networkx'` (fallback).  
`status` on both `simulations` and `trips` is `'running'`, `'complete'`, or `'error'`.

### Example queries

```sql
-- Positions for a specific simulation
SELECT p.*
FROM positions p
JOIN trips t ON t.id = p.trip_id
WHERE t.simulation_id = 'your-sim-id';

-- Average speed per road class
SELECT road_class, AVG(speed_ms * 3.6) AS avg_kmh, COUNT(*) AS pings
FROM positions
GROUP BY road_class
ORDER BY avg_kmh DESC;

-- Trip distance distribution
SELECT
    ROUND(route_length_m / 1000, 1) AS dist_km,
    COUNT(*) AS trips
FROM trips
GROUP BY 1 ORDER BY 1;

-- All positions within rough bounding box (Union County)
SELECT trip_id, sim_time_s, lat, lon, speed_ms
FROM positions
WHERE lat BETWEEN 40.54 AND 40.70
  AND lon BETWEEN -74.37 AND -74.09
ORDER BY trip_id, sim_time_s;
```

See `query_examples.sql` for additional queries (density grid, fallback routing stats,
failed trip diagnostics, and per-trip GIS export).

## Valhalla container

A Valhalla instance is required for routing.  The quickest way to get one running
locally is via the official Docker image:

```bash
# example — adjust tile URL and data directory for your region
docker run -dt --name valhalla \
  -p 8002:8002 \
  -v $PWD/data/valhalla:/custom_files \
  ghcr.io/gis-ops/docker-valhalla/valhalla:latest \
  build_tiles
```

Wait for tile build to complete (~5 min on first run), then verify:

```bash
curl http://localhost:8002/status
```

See `rest.http` for ready-to-run Valhalla API examples (routing, isochrones, map-matching).

## osmnx cache

Downloaded graph data is cached in `data/osmnx_cache/` to avoid repeated
Overpass API calls.  Delete this directory to force a fresh download.

## Development

```bash
# install with dev dependencies
uv sync --group dev

# type-check
uv run ty check

# lint / format
uv run ruff check src/
uv run ruff format src/
```

## Documentation

API documentation is built with Sphinx:

```bash
uv sync --group docs
uv run sphinx-build -b html docs docs/_build/html
open docs/_build/html/index.html
```
