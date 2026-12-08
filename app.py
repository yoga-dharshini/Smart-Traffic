"""Python web server and REST/SSE API for Smart Traffic Signal Control and Monitoring System."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import socket
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from database import TrafficDatabase
from traffic_engine import TrafficNetworkEngine

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"


class SmartTrafficHTTPServer(ThreadingHTTPServer):
    """HTTP server carrying shared references to the traffic engine and SQLite database."""

    # On Windows, SO_REUSEADDR permits binding over active listeners; disable it on nt.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        engine: TrafficNetworkEngine,
        db: TrafficDatabase,
    ) -> None:
        self.engine = engine
        self.db = db
        super().__init__(server_address, RequestHandlerClass)


class SmartTrafficHandler(BaseHTTPRequestHandler):
    """Handles HTML page delivery, static assets, REST endpoints, and SSE live stream."""

    server: SmartTrafficHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy per-request logs in standard output; keep startup/error output clean.
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, content_type: str, data: bytes, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object.")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/":
            index_file = TEMPLATES_DIR / "index.html"
            if not index_file.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "index.html not found"})
                return
            self._send_bytes(
                HTTPStatus.OK,
                "text/html; charset=utf-8",
                index_file.read_bytes(),
                {"Cache-Control": "no-cache"},
            )
            return

        if path.startswith("/static/"):
            rel_path = path[len("/static/"):]
            target = (STATIC_DIR / rel_path).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Static asset not found"})
                return
            mime, _ = mimetypes.guess_type(str(target))
            self._send_bytes(
                HTTPStatus.OK,
                mime or "application/octet-stream",
                target.read_bytes(),
                {"Cache-Control": "no-cache"},
            )
            return

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "intersections": len(self.server.engine.intersections)})
            return

        if path == "/api/state":
            self._send_json(HTTPStatus.OK, self.server.engine.get_state_snapshot())
            return

        if path == "/api/stream":
            self._handle_sse_stream()
            return

        if path == "/api/analytics":
            intersection_id = query.get("intersection_id", ["CHN-01"])[0]
            limit = min(200, max(10, int(query.get("limit", ["60"])[0])))
            history = self.server.db.get_telemetry(intersection_id, limit=limit)
            self._send_json(HTTPStatus.OK, {"intersection_id": intersection_id, "history": history})
            return

        if path == "/api/logs":
            limit = min(200, max(5, int(query.get("limit", ["40"])[0])))
            intersection_id = query.get("intersection_id", [None])[0]
            include_resolved = query.get("include_resolved", ["false"])[0].lower() == "true"
            self._send_json(
                HTTPStatus.OK,
                {
                    "events": self.server.db.get_events(limit=limit, intersection_id=intersection_id),
                    "alerts": self.server.db.get_alerts(include_resolved=include_resolved, limit=30),
                },
            )
            return

        if path == "/api/export/csv":
            intersection_id = query.get("intersection_id", [None])[0]
            csv_text = self.server.db.export_telemetry_csv(intersection_id=intersection_id)
            filename = f"chennai_traffic_telemetry_{intersection_id or 'all'}.csv"
            self._send_bytes(
                HTTPStatus.OK,
                "text/csv; charset=utf-8",
                csv_text.encode("utf-8"),
                {"Content-Disposition": f'attachment; filename="{filename}"'},
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON payload: {exc}"})
            return

        try:
            if path == "/api/simulation/control":
                res = self.server.engine.set_simulation_control(
                    paused=body.get("paused"),
                    speed_multiplier=body.get("speed_multiplier"),
                    monsoon_rain=body.get("monsoon_rain"),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/simulation/preset":
                preset = str(body.get("preset", ""))
                snapshot = self.server.engine.apply_preset(preset)
                self._send_json(HTTPStatus.OK, snapshot)
                return

            if path == "/api/network/mode":
                mode = str(body.get("mode", ""))
                updated = self.server.engine.set_all_modes(mode)
                self._send_json(HTTPStatus.OK, {"intersections": updated})
                return

            parts = [p for p in path.split("/") if p]
            # /api/alerts/<id>/resolve
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "alerts" and parts[3] == "resolve":
                alert_id = int(parts[2])
                resolved = self.server.db.resolve_alert_by_id(alert_id)
                self._send_json(HTTPStatus.OK, {"resolved": resolved, "alert_id": alert_id})
                return

            # /api/intersections/<id>/<action>
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "intersections":
                intersection_id = parts[2]
                action = parts[3]

                if action == "mode":
                    updated = self.server.engine.set_mode(intersection_id, str(body.get("mode", "")))
                    self._send_json(HTTPStatus.OK, updated)
                    return

                if action == "override":
                    updated = self.server.engine.manual_override(intersection_id, str(body.get("phase", "")))
                    self._send_json(HTTPStatus.OK, updated)
                    return

                if action == "emergency":
                    updated = self.server.engine.trigger_emergency(
                        intersection_id, str(body.get("direction", "N"))
                    )
                    self._send_json(HTTPStatus.OK, updated)
                    return

                if action == "pedestrian":
                    direction = body.get("direction")
                    updated = self.server.engine.request_pedestrian(
                        intersection_id, str(direction) if direction else None
                    )
                    self._send_json(HTTPStatus.OK, updated)
                    return

                if action == "demand":
                    rates = {k: float(v) for k, v in body.items() if k.upper() in ("N", "S", "E", "W")}
                    updated = self.server.engine.set_demand(intersection_id, rates)
                    self._send_json(HTTPStatus.OK, updated)
                    return

                if action == "fault":
                    updated = self.server.engine.set_sensor_fault(
                        intersection_id,
                        str(body.get("direction", "N")),
                        bool(body.get("camera_online", True)),
                        bool(body.get("loop_online", True)),
                    )
                    self._send_json(HTTPStatus.OK, updated)
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _handle_sse_stream(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        try:
            while self.server.engine.running:
                payload = json.dumps(self.server.engine.get_state_snapshot())
                chunk = f"event: state\ndata: {payload}\n\n".encode("utf-8")
                self.wfile.write(chunk)
                self.wfile.flush()
                time.sleep(0.25)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            # Normal client disconnect when closing tab or navigating away.
            return


def _is_port_in_use(host: str, port: int) -> bool:
    if port == 0:
        return False
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((probe_host, port)) == 0


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path = BASE_DIR / "traffic_data.db",
    seed: int | None = None,
) -> SmartTrafficHTTPServer:
    """Create and configure the HTTP server, database, and simulation engine."""
    if _is_port_in_use(host, port):
        raise OSError(f"Port {port} is already in use.")
    db = TrafficDatabase(db_path=db_path)
    engine = TrafficNetworkEngine(db=db, seed=seed)
    engine.start_background_loop()
    try:
        return SmartTrafficHTTPServer((host, port), SmartTrafficHandler, engine=engine, db=db)
    except Exception:
        engine.stop_background_loop()
        db.close()
        raise


def create_server_with_fallback(
    host: str = "127.0.0.1",
    preferred_port: int = 8000,
    max_attempts: int = 20,
    db_path: str | Path = BASE_DIR / "traffic_data.db",
    seed: int | None = None,
) -> SmartTrafficHTTPServer:
    """Try binding preferred_port, falling back to subsequent ports if already in use."""
    if preferred_port == 0:
        return create_server(host=host, port=0, db_path=db_path, seed=seed)

    last_err: OSError | None = None
    for offset in range(max_attempts):
        candidate = preferred_port + offset
        try:
            return create_server(host=host, port=candidate, db_path=db_path, seed=seed)
        except OSError as exc:
            last_err = exc
            if offset == 0:
                print(f"Port {candidate} is already in use; trying next available port...")
    raise OSError(
        f"Could not bind any port in range {preferred_port}-{preferred_port + max_attempts - 1}"
    ) from last_err


def main() -> None:
    default_host = os.environ.get("HOST") or ("0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
    default_port = int(os.environ.get("PORT", "8000"))
    parser = argparse.ArgumentParser(description="Smart Traffic Signal Control and Monitoring System")
    parser.add_argument("--host", default=default_host, help=f"Bind host (default: {default_host})")
    parser.add_argument("--port", type=int, default=default_port, help=f"Preferred bind port (default: {default_port})")
    args = parser.parse_args()

    server = create_server_with_fallback(host=args.host, preferred_port=args.port)
    actual_host, actual_port = server.server_address
    print(f"Smart Traffic Signal Control & Monitoring System running at http://{actual_host}:{actual_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Smart Traffic server...")
    finally:
        server.engine.stop_background_loop()
        server.server_close()
        server.db.close()


if __name__ == "__main__":
    main()
