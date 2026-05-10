"""
Command-line interface for vehicle-sim.

Commands
--------
  run       – run a simulation
  status    – list past simulations stored in the DB
  export    – export positions from a simulation to CSV or GeoJSON
  check     – health-check Valhalla and print network stats
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

from .config import SimConfig
from .network import RoadNetwork
from .recorder import Recorder
from .router import ValhallaRouter
from .simulator import Simulator

console = Console()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(name)s  %(message)s",
    datefmt="%H:%M:%S",
)


# ── Root group ────────────────────────────────────────────────────────────────


@click.group()
@click.option(
    "--db",
    default="output/simulation.db",
    show_default=True,
    help="Path to the SQLite database.",
)
@click.option(
    "--valhalla-url",
    default="http://localhost:8002",
    show_default=True,
    help="Valhalla base URL.",
)
@click.pass_context
def cli(ctx: click.Context, db: str, valhalla_url: str) -> None:
    """Vehicle movement simulator — OSM road networks via Valhalla."""
    ctx.ensure_object(dict)
    ctx.obj["db"] = db
    ctx.obj["valhalla_url"] = valhalla_url


# ── run ───────────────────────────────────────────────────────────────────────


@cli.command()
@click.argument("n_trips", type=int, default=50)
@click.option(
    "--area",
    default="Union County, New Jersey, USA",
    show_default=True,
    help="Place name passed to osmnx for the road network.",
)
@click.option(
    "--bbox",
    nargs=4,
    type=float,
    default=None,
    metavar="N S E W",
    help="Bounding box instead of place name (N S E W).",
)
@click.option(
    "--shapefile",
    type=click.Path(exists=True),
    default=None,
    help="Boundary shapefile to clip the network.",
)
@click.option(
    "--costing",
    default="auto",
    show_default=True,
    type=click.Choice(["auto", "truck", "bicycle", "pedestrian"]),
    help="Valhalla routing costing model.",
)
@click.option(
    "--dt", default=2.0, show_default=True, help="Position sample interval in seconds."
)
@click.option(
    "--workers", default=4, show_default=True, help="Parallel routing workers."
)
@click.option("--label", default="", help="Human-readable label for this run.")
@click.option("--seed", default=None, type=int, help="Random seed for OD sampling.")
@click.pass_context
def run(
    ctx: click.Context,
    n_trips: int,
    area: str,
    bbox: tuple[float, float, float, float] | None,
    shapefile: str | None,
    costing: str,
    dt: float,
    workers: int,
    label: str,
    seed: int | None,
) -> None:
    """Simulate N_TRIPS vehicle journeys and record to SQLite."""
    cfg = SimConfig(
        valhalla_url=ctx.obj["valhalla_url"],
        db_path=Path(ctx.obj["db"]),
        area_name=area,
        bbox=bbox,
        shapefile_path=Path(shapefile) if shapefile else None,
        valhalla_costing=costing,
        dt_seconds=dt,
        max_workers=workers,
    )

    console.rule("[bold cyan]vehicle-sim")
    console.print(f"  Area      : {area if not bbox else f'bbox {bbox}'}")
    console.print(f"  Trips     : {n_trips}")
    console.print(f"  Costing   : {costing}")
    console.print(f"  Δt        : {dt}s")
    console.print(f"  Workers   : {workers}")
    console.print(f"  DB        : {cfg.db_path}")
    console.print()

    with console.status("Loading road network…"):
        network = RoadNetwork.from_config(cfg)

    stats = network.summary()
    console.print(
        f"[green]Network loaded[/green]  "
        f"{stats['nodes']:,} nodes · {stats['edges']:,} edges · "
        f"{stats['total_length_km']:,.0f} km"
    )

    sim = Simulator(cfg, network, label=label or f"{area[:20]}-{n_trips}trips")
    result = sim.run(n_trips, seed=seed)

    console.rule()
    console.print("[bold green]Done[/bold green]")
    console.print(f"  Simulation ID : {result.simulation_id}")
    console.print(f"  Complete trips: {result.trips_complete}/{n_trips}")
    console.print(f"  Positions     : {result.total_positions:,}")
    console.print(f"  Distance      : {result.total_distance_m / 1000:,.1f} km")
    if result.trips_failed:
        console.print(f"  [yellow]Failed trips  : {result.trips_failed}[/yellow]")


# ── status ────────────────────────────────────────────────────────────────────


@cli.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """List all simulations stored in the database."""
    cfg = SimConfig(db_path=Path(ctx.obj["db"]))
    if not cfg.db_path.exists():
        console.print("[yellow]No database found at[/yellow]", cfg.db_path)
        return

    with Recorder(cfg) as rec:
        rows = rec.list_simulations()

    if not rows:
        console.print("No simulations found.")
        return

    tbl = Table(title="Simulations", show_lines=True)
    for col in ("id", "label", "area_name", "status", "created_at", "trips"):
        tbl.add_column(col)
    for r in rows:
        tbl.add_row(
            r["id"][:8],
            r.get("label", ""),
            r.get("area_name", ""),
            r["status"],
            r["created_at"][:19],
            str(r["trips"]),
        )
    console.print(tbl)


# ── export ────────────────────────────────────────────────────────────────────


@cli.command()
@click.argument("sim_id")
@click.option(
    "--format",
    "fmt",
    default="csv",
    type=click.Choice(["csv", "geojson", "jsonl"]),
    show_default=True,
)
@click.option("--out", default=None, help="Output file path (stdout if omitted).")
@click.pass_context
def export(ctx: click.Context, sim_id: str, fmt: str, out: str | None) -> None:
    """
    Export positions for a simulation (prefix match on sim_id).

    SIM_ID may be a prefix (first 8 chars shown in 'status').
    """
    import csv
    import sqlite3

    db_path = ctx.obj["db"]
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Resolve prefix to full ID
    cur = conn.execute("SELECT id FROM simulations WHERE id LIKE ?", (f"{sim_id}%",))
    row = cur.fetchone()
    if not row:
        console.print(f"[red]No simulation matching '{sim_id}'[/red]")
        sys.exit(1)
    full_id = row["id"]

    rows = conn.execute(
        """
        SELECT p.trip_id, p.sim_time_s, p.lat, p.lon,
               p.speed_ms, p.bearing_deg, p.road_class
        FROM positions p
        JOIN trips t ON t.id = p.trip_id
        WHERE t.simulation_id = ?
        ORDER BY p.trip_id, p.sim_time_s
        """,
        (full_id,),
    ).fetchall()
    conn.close()

    outfile = open(out, "w") if out else sys.stdout

    try:
        if fmt == "csv":
            writer = csv.writer(outfile)
            writer.writerow(
                [
                    "trip_id",
                    "sim_time_s",
                    "lat",
                    "lon",
                    "speed_ms",
                    "bearing_deg",
                    "road_class",
                ]
            )
            for r in rows:
                writer.writerow(list(r))

        elif fmt == "geojson":
            features = [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
                    "properties": {
                        "trip_id": r["trip_id"],
                        "sim_time_s": r["sim_time_s"],
                        "speed_ms": r["speed_ms"],
                        "road_class": r["road_class"],
                    },
                }
                for r in rows
            ]
            json.dump({"type": "FeatureCollection", "features": features}, outfile)

        elif fmt == "jsonl":
            for r in rows:
                print(json.dumps(dict(r)), file=outfile)

    finally:
        if out:
            outfile.close()
            console.print(f"[green]Exported {len(rows):,} positions → {out}[/green]")
        else:
            pass  # stdout already flushed


# ── check ─────────────────────────────────────────────────────────────────────


@cli.command()
@click.option("--area", default="Union County, New Jersey, USA", show_default=True)
@click.pass_context
def check(ctx: click.Context, area: str) -> None:
    """Health-check Valhalla and print road network statistics."""
    cfg = SimConfig(
        valhalla_url=ctx.obj["valhalla_url"],
        area_name=area,
    )

    # Valhalla
    router = ValhallaRouter(cfg)
    ok = router.health_check()
    router.close()
    valhalla_status = "[green]✓ healthy[/green]" if ok else "[red]✗ unreachable[/red]"
    console.print(f"Valhalla ({cfg.valhalla_url})  {valhalla_status}")

    # Network
    with console.status("Fetching road network stats…"):
        net = RoadNetwork.from_config(cfg)
    stats = net.summary()
    tbl = Table(title=f"Network: {area}")
    tbl.add_column("Metric")
    tbl.add_column("Value", justify="right")
    for k, v in stats.items():
        tbl.add_row(k.replace("_", " "), str(v))
    console.print(tbl)


# ── serve ─────────────────────────────────────────────────────────────────────


@cli.command()
@click.option("--host", default="127.0.0.1", show_default=True, help="Host to bind.")
@click.option("--port", default=8080, show_default=True, help="Port to listen on.")
@click.pass_context
def serve(ctx: click.Context, host: str, port: int) -> None:
    """Start the trip viewer web interface."""
    import os
    import uvicorn

    os.environ["VEHICLE_SIM_DB"] = ctx.obj["db"]
    console.print(f"[cyan]Viewer[/cyan]  →  http://{host}:{port}")
    uvicorn.run("vehicle_sim.viewer:app", host=host, port=port)


if __name__ == "__main__":
    cli()
