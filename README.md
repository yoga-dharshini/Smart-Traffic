# Chennai Smart Traffic Signal Control and Monitoring System

A Python web application simulating and controlling 4 major Chennai arterial junctions using **Left-Hand Traffic (LHT)** rules, adaptive AI signal timing, 108 ambulance emergency preemption (EVP), NE Monsoon slowdown modeling, and SQLite telemetry logging.

## Monitored Chennai Junctions

- **CHN-01**: Kathipara Junction (Guindy) — GST Rd & Anna Salai / Inner Ring Rd
- **CHN-02**: Madhya Kailash (Tidel Park) — OMR IT Corridor & Sardar Patel Rd
- **CHN-03**: Gemini Circle (Anna Flyover) — Anna Salai & Nungambakkam High Rd
- **CHN-04**: Koyambedu CMBT Signal — 100 Feet Rd & Poonamallee High Rd

## Project Structure

- `app.py` — Multi-threaded Python HTTP server (`ThreadingHTTPServer`), REST API, Server-Sent Events (`/api/stream`), and automatic busy-port fallback
- `traffic_engine.py` — Chennai LHT vehicle mix (2-wheelers, auto-rickshaws, cars, SUVs, MTC buses, lorries, 108 ambulances), Webster-inspired adaptive signal controller, safe yellow/all-red state machine, and NE Monsoon speed modeling
- `database.py` — SQLite persistence for telemetry snapshots, control audit logs, alerts, and CSV export
- `templates/index.html` — Operations Center dashboard UI
- `static/css/styles.css` — Dark operations theme and responsive layout
- `static/js/app.js` — Live HTML5 Canvas Chennai LHT intersection digital twin, real-time telemetry chart, and interactive controls
- `tests/test_traffic.py` — Unit and HTTP API integration tests

## Running the Web App

Requires Python 3.10+ (uses only the Python standard library; no external packages required).

```bash
python app.py
```

If port `8000` is already in use, it automatically picks the next free port (`8001`+) and prints the URL. You can also specify a port explicitly:

```bash
python app.py --host 127.0.0.1 --port 8080
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```
