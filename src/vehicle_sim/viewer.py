"""Lightweight FastAPI trip viewer for vehicle-sim."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

app = FastAPI(title="Vehicle Sim Viewer", docs_url=None, redoc_url=None)
_TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")


def _con() -> sqlite3.Connection:
    """Open a read connection to the DB path set by VEHICLE_SIM_DB (default: output/simulation.db)."""
    path = os.environ.get("VEHICLE_SIM_DB", "output/simulation.db")
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    """List all simulations ordered by creation time."""
    con = _con()
    rows = con.execute(
        """
        SELECT s.id, s.label, s.area_name, s.costing, s.status, s.created_at,
               COUNT(t.id) AS trips
        FROM simulations s
        LEFT JOIN trips t ON t.simulation_id = s.id
        GROUP BY s.id
        ORDER BY s.created_at DESC
        """
    ).fetchall()
    con.close()
    return _TEMPLATES.TemplateResponse(
        request, "index.html", {"simulations": [dict(r) for r in rows]}
    )


@app.get("/sim/{sim_id}", response_class=HTMLResponse)
def simulation(request: Request, sim_id: str):
    """Show summary and trip list for a single simulation; 404 if not found."""
    con = _con()
    sim = con.execute("SELECT * FROM simulations WHERE id = ?", (sim_id,)).fetchone()
    if not sim:
        raise HTTPException(404, "Simulation not found")
    trips = con.execute(
        "SELECT * FROM trips WHERE simulation_id = ? ORDER BY created_at",
        (sim_id,),
    ).fetchall()
    con.close()
    return _TEMPLATES.TemplateResponse(
        request,
        "simulation.html",
        {"sim": dict(sim), "trips": [dict(t) for t in trips]},
    )


@app.get("/trip/{trip_id}", response_class=HTMLResponse)
def trip_map(request: Request, trip_id: str):
    """Render the Leaflet map for one trip; 404 if not found."""
    con = _con()
    trip = con.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
    if not trip:
        raise HTTPException(404, "Trip not found")
    con.close()
    return _TEMPLATES.TemplateResponse(request, "trip.html", {"trip": dict(trip)})


@app.get("/api/trip/{trip_id}/positions")
def api_positions(trip_id: str):
    """Return all recorded positions for a trip as a JSON array ordered by sim_time_s."""
    con = _con()
    rows = con.execute(
        """
        SELECT sim_time_s, lat, lon, speed_ms, bearing_deg, road_class
        FROM positions
        WHERE trip_id = ?
        ORDER BY sim_time_s
        """,
        (trip_id,),
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]
