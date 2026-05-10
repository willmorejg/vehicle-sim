-- ── vehicle-sim: useful SQLite queries ──────────────────────────────────────

-- List all simulations with trip counts
SELECT s.id, s.label, s.area_name, s.status, s.created_at,
       COUNT(t.id) AS trips,
       SUM(t.position_count) AS total_positions,
       ROUND(SUM(t.route_length_m) / 1000.0, 1) AS total_km
FROM simulations s
LEFT JOIN trips t ON t.simulation_id = s.id
GROUP BY s.id
ORDER BY s.created_at DESC;


-- Trip distance distribution (histogram buckets)
SELECT
    CAST(route_length_m / 1000 AS INTEGER) AS dist_km_bucket,
    COUNT(*) AS trip_count
FROM trips
WHERE status = 'complete'
GROUP BY 1
ORDER BY 1;


-- Average speed (km/h) per road class across all simulations
SELECT road_class,
       ROUND(AVG(speed_ms) * 3.6, 1)  AS avg_kmh,
       ROUND(MAX(speed_ms) * 3.6, 1)  AS max_kmh,
       COUNT(*)                         AS ping_count
FROM positions
GROUP BY road_class
ORDER BY avg_kmh DESC;


-- Positions for a specific simulation (replace sim-prefix with first 8 chars)
SELECT p.trip_id, p.sim_time_s, p.lat, p.lon, p.speed_ms, p.road_class
FROM positions p
JOIN trips t ON t.id = p.trip_id
JOIN simulations s ON s.id = t.simulation_id
WHERE s.id LIKE 'YOUR-SIM-PREFIX%'
ORDER BY p.trip_id, p.sim_time_s
LIMIT 1000;


-- Positions within Union County, NJ bounding box
SELECT trip_id, sim_time_s, lat, lon, speed_ms
FROM positions
WHERE lat BETWEEN 40.543 AND 40.702
  AND lon BETWEEN -74.368 AND -74.087
ORDER BY trip_id, sim_time_s;


-- Density heatmap grid (0.01° cells ≈ 1 km)
SELECT ROUND(lat, 2)  AS lat_bin,
       ROUND(lon, 2)  AS lon_bin,
       COUNT(*)        AS ping_count,
       AVG(speed_ms)   AS avg_speed_ms
FROM positions
GROUP BY lat_bin, lon_bin
ORDER BY ping_count DESC
LIMIT 200;


-- Trips routed by Valhalla vs NetworkX fallback
SELECT route_source, COUNT(*) AS trips, ROUND(AVG(route_length_m)/1000,1) AS avg_km
FROM trips
GROUP BY route_source;


-- Trips that failed (for debugging)
SELECT t.id, t.origin_lat, t.origin_lon, t.dest_lat, t.dest_lon, t.status
FROM trips t
WHERE t.status != 'complete'
LIMIT 50;


-- Export one trip as an ordered (lat,lon) track for GIS
SELECT p.sim_time_s, p.lat, p.lon, p.speed_ms, p.bearing_deg
FROM positions p
WHERE p.trip_id = 'YOUR-TRIP-ID'
ORDER BY p.sim_time_s;
