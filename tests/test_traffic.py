"""Automated unit and HTTP API integration tests for Smart Traffic Control System."""

from __future__ import annotations

import json
from pathlib import Path
import random
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import create_server, create_server_with_fallback
from database import TrafficDatabase
from traffic_engine import IntersectionController, TrafficNetworkEngine, Vehicle


class TestIntersectionController(unittest.TestCase):
    def setUp(self) -> None:
        self.ctrl = IntersectionController(
            "INT-TEST",
            "Test Ave & 1st St",
            "Test Corridor",
            initial_rates={"N": 20.0, "S": 18.0, "E": 4.0, "W": 4.0},
            rng=random.Random(42),
        )

    def test_adaptive_green_favors_heavier_axis(self) -> None:
        # Populate Northbound queue heavily while East-West has 1 car.
        for i in range(12):
            self.ctrl.approaches["N"].vehicles.append(Vehicle(id=i + 1, kind="car", turn="straight", pos=0.6 + i * 0.02))
        self.ctrl.approaches["E"].vehicles.append(Vehicle(id=99, kind="car", turn="straight", pos=0.8))

        ns_green, _ = self.ctrl.compute_adaptive_green("NS")
        ew_green, _ = self.ctrl.compute_adaptive_green("EW")
        self.assertGreater(ns_green, ew_green)
        self.assertGreaterEqual(ns_green, self.ctrl.MIN_GREEN_SEC)
        self.assertLessEqual(ns_green, self.ctrl.MAX_GREEN_SEC)

    def test_safe_manual_override_uses_yellow_and_all_red_clearance(self) -> None:
        self.assertEqual(self.ctrl.phase, "NS_GREEN")
        self.ctrl.request_manual_phase("EW_GREEN")
        # Must transition through NS_YELLOW -> ALL_RED_TO_EW -> EW_GREEN, never jump directly.
        self.assertEqual(self.ctrl.phase, "NS_YELLOW")

        self.ctrl.step(4.0)
        self.assertEqual(self.ctrl.phase, "ALL_RED_TO_EW")

        self.ctrl.step(2.0)
        self.assertEqual(self.ctrl.phase, "EW_GREEN")

    def test_emergency_preemption_clears_cross_axis_and_resumes(self) -> None:
        self.assertEqual(self.ctrl.phase, "NS_GREEN")
        ev = self.ctrl.trigger_emergency("E")
        self.assertTrue(self.ctrl.emergency_active)
        self.assertEqual(self.ctrl.emergency_direction, "E")
        self.assertEqual(self.ctrl.phase, "NS_YELLOW")

        # Advance through yellow + all-red -> EW_GREEN
        self.ctrl.step(4.2)
        self.assertEqual(self.ctrl.phase, "EW_GREEN")

        # Advance until emergency vehicle clears intersection box (pos > 1.32)
        for _ in range(30):
            events = self.ctrl.step(0.5)
            if any(e["type"] == "EVP_CLEARED" for e in events):
                break
        self.assertFalse(self.ctrl.emergency_active)
        self.assertGreater(ev.pos, 1.32)

    def test_sensor_fault_falls_back_to_fixed_duration(self) -> None:
        self.ctrl.set_sensor_fault("N", camera_online=False, loop_online=False)
        dur, reason = self.ctrl.compute_adaptive_green("NS")
        self.assertEqual(dur, self.ctrl.FIXED_GREEN_SEC)
        self.assertIn("fallback", reason.lower())


class TestDatabaseAndNetwork(unittest.TestCase):
    def test_database_logs_and_csv_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            db = TrafficDatabase(db_path)
            try:
                engine = TrafficNetworkEngine(db=db, seed=123)
                engine.step(5.0, record_db=True)
                snap = engine.get_state_snapshot()
                self.assertEqual(len(snap["intersections"]), 4)
                self.assertEqual(snap["city"], "Chennai")
                self.assertEqual(snap["driving_side"], "LHT")

                csv_text = db.export_telemetry_csv("CHN-01")
                self.assertIn("intersection_id", csv_text)
                self.assertIn("CHN-01", csv_text)

                events = db.get_events(limit=10)
                self.assertGreaterEqual(len(events), 1)
            finally:
                db.close()


class TestHTTPServerAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = Path(self.tmpdir.name) / "api_test.db"
        self.server = create_server(host="127.0.0.1", port=0, db_path=db_path, seed=7)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        _, self.port = self.server.server_address
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.engine.stop_background_loop()
        self.server.shutdown()
        self.server.server_close()
        self.server.db.close()
        self.tmpdir.cleanup()

    def _get(self, path: str) -> tuple[int, str]:
        with urlopen(f"{self.base_url}{path}", timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_html_and_static_assets_served(self) -> None:
        status, html = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("Smart Traffic Signal Control", html)

        css_status, css = self._get("/static/css/styles.css")
        self.assertEqual(css_status, 200)
        self.assertIn("--bg-main", css)

        js_status, js = self._get("/static/js/app.js")
        self.assertEqual(js_status, 200)
        self.assertIn("EventSource", js)

    def test_rest_endpoints_end_to_end(self) -> None:
        status, raw = self._get("/api/state")
        self.assertEqual(status, 200)
        state = json.loads(raw)
        self.assertIn("CHN-01", state["intersections"])
        self.assertEqual(state["city"], "Chennai")
        self.assertEqual(state["driving_side"], "LHT")

        st_mode, mode_res = self._post("/api/intersections/CHN-01/mode", {"mode": "FIXED"})
        self.assertEqual(st_mode, 200)
        self.assertEqual(mode_res["mode"], "FIXED")

        st_evp, evp_res = self._post("/api/intersections/CHN-02/emergency", {"direction": "W"})
        self.assertEqual(st_evp, 200)
        self.assertTrue(evp_res["emergency_active"])
        self.assertEqual(evp_res["emergency_direction"], "W")

        st_preset, preset_res = self._post("/api/simulation/preset", {"preset": "MONSOON_SLOWDOWN"})
        self.assertEqual(st_preset, 200)
        self.assertEqual(preset_res["simulation"]["active_preset"], "MONSOON_SLOWDOWN")
        self.assertTrue(preset_res["simulation"]["monsoon_rain"])

        st_ctrl, ctrl_res = self._post("/api/simulation/control", {"monsoon_rain": False})
        self.assertEqual(st_ctrl, 200)
        self.assertFalse(ctrl_res["monsoon_rain"])

        csv_status, csv_body = self._get("/api/export/csv?intersection_id=CHN-01")
        self.assertEqual(csv_status, 200)
        self.assertIn("congestion_index", csv_body)

    def test_invalid_intersection_returns_404(self) -> None:
        req = Request(
            f"{self.base_url}/api/intersections/INT-99/mode",
            data=json.dumps({"mode": "ADAPTIVE"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

    def test_port_fallback_when_preferred_port_is_busy(self) -> None:
        db_path = Path(self.tmpdir.name) / "fallback_test.db"
        fallback_server = create_server_with_fallback(
            host="127.0.0.1",
            preferred_port=self.port,
            max_attempts=5,
            db_path=db_path,
            seed=11,
        )
        try:
            _, chosen_port = fallback_server.server_address
            self.assertGreater(chosen_port, self.port)
        finally:
            fallback_server.engine.stop_background_loop()
            fallback_server.server_close()
            fallback_server.db.close()


if __name__ == "__main__":
    unittest.main()
