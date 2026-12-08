"""Core Smart Traffic Signal Control and Simulation Engine.

Provides multi-intersection microscopic vehicle queueing, Webster-inspired adaptive
signal timing, fixed-time comparison mode, safe manual phase overrides, emergency
vehicle preemption (EVP), pedestrian crossing phases, and sensor fault fallback.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import random
import threading
import time
from typing import Any

from database import TrafficDatabase

DIRECTIONS = ("N", "S", "E", "W")
NS_DIRECTIONS = ("N", "S")
EW_DIRECTIONS = ("E", "W")

PHASES = (
    "NS_GREEN",
    "NS_YELLOW",
    "ALL_RED_TO_EW",
    "EW_GREEN",
    "EW_YELLOW",
    "ALL_RED_TO_NS",
    "PED_SCRAMBLE",
    "FLASHING_AMBER",
    "ALL_RED_HOLD",
)

CONTROL_MODES = ("ADAPTIVE", "FIXED", "MANUAL")

DEMAND_PRESETS: dict[str, dict[str, float]] = {
    "OFF_PEAK": {"N": 7.0, "S": 7.0, "E": 6.0, "W": 6.0},
    "OMR_IT_MORNING": {"N": 22.0, "S": 16.0, "E": 13.0, "W": 11.0},
    "ANNA_SALAI_EVENING": {"N": 14.0, "S": 15.0, "E": 22.0, "W": 20.0},
    "MONSOON_SLOWDOWN": {"N": 18.0, "S": 17.0, "E": 17.0, "W": 16.0},
    "FESTIVAL_WEEKEND": {"N": 25.0, "S": 23.0, "E": 24.0, "W": 22.0},
}


@dataclass
class Vehicle:
    """Represents an individual vehicle traversing an approach."""

    id: int
    kind: str  # two_wheeler | auto | car | suv | bus | truck | emergency
    turn: str  # straight | left | right
    pos: float = 0.0  # 0.0 entry -> 0.98 stop line -> 1.35 box exit -> 2.0 despawn
    speed: float = 0.22
    max_speed: float = 0.28
    length: float = 0.075
    wait_sec: float = 0.0
    counted_exit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "turn": self.turn,
            "pos": round(self.pos, 3),
            "speed": round(self.speed, 3),
            "wait_sec": round(self.wait_sec, 1),
        }


@dataclass
class ApproachState:
    """State of one directional approach (N, S, E, W) at an intersection."""

    direction: str
    arrival_rate_vpm: float = 10.0
    camera_online: bool = True
    loop_online: bool = True
    pedestrian_waiting: bool = False
    vehicles: list[Vehicle] = field(default_factory=list)
    total_departed: int = 0
    recent_departures: deque[float] = field(default_factory=deque)
    recent_wait_samples: deque[float] = field(default_factory=deque)

    def signal_color(self, phase: str) -> str:
        if phase == "FLASHING_AMBER":
            return "FLASH_AMBER"
        if phase in ("ALL_RED_TO_EW", "ALL_RED_TO_NS", "ALL_RED_HOLD", "PED_SCRAMBLE"):
            return "RED"
        if self.direction in NS_DIRECTIONS:
            if phase == "NS_GREEN":
                return "GREEN"
            if phase == "NS_YELLOW":
                return "YELLOW"
            return "RED"
        if phase == "EW_GREEN":
            return "GREEN"
        if phase == "EW_YELLOW":
            return "YELLOW"
        return "RED"

    def queue_count(self) -> int:
        return sum(1 for v in self.vehicles if v.pos <= 1.01 and v.speed < 0.08)

    def approaching_count(self) -> int:
        return sum(1 for v in self.vehicles if v.pos <= 1.01)

    def has_emergency(self) -> bool:
        return any(v.kind == "emergency" and v.pos <= 1.32 for v in self.vehicles)

    def avg_wait_sec(self) -> float:
        waiting = [v.wait_sec for v in self.vehicles if v.pos <= 1.01 and v.wait_sec > 0.2]
        if waiting:
            return sum(waiting) / len(waiting)
        if self.recent_wait_samples:
            return sum(self.recent_wait_samples) / len(self.recent_wait_samples)
        return 0.0

    def max_wait_sec(self) -> float:
        waiting = [v.wait_sec for v in self.vehicles if v.pos <= 1.01]
        return max(waiting) if waiting else 0.0


class IntersectionController:
    """Manages signal state machine, adaptive timing, and vehicle physics for one intersection."""

    MIN_GREEN_SEC = 10.0
    MAX_GREEN_SEC = 45.0
    FIXED_GREEN_SEC = 24.0
    YELLOW_SEC = 3.5
    ALL_RED_SEC = 1.5
    PED_SCRAMBLE_SEC = 10.0

    def __init__(
        self,
        intersection_id: str,
        name: str,
        corridor: str,
        initial_rates: dict[str, float] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.id = intersection_id
        self.name = name
        self.corridor = corridor
        self._rng = rng or random.Random()
        self._next_vehicle_id = 1

        rates = initial_rates or {"N": 12.0, "S": 10.0, "E": 9.0, "W": 9.0}
        self.approaches: dict[str, ApproachState] = {
            d: ApproachState(direction=d, arrival_rate_vpm=float(rates.get(d, 10.0)))
            for d in DIRECTIONS
        }

        self.mode: str = "ADAPTIVE"
        self.saved_mode_before_evp: str = "ADAPTIVE"
        self.phase: str = "NS_GREEN"
        self.phase_elapsed: float = 0.0
        self.phase_duration: float = 20.0
        self.sim_time: float = 0.0

        self.last_decision_reason: str = "Initialized in Adaptive AI timing mode."
        self.emergency_active: bool = False
        self.emergency_direction: str | None = None
        self.pedestrian_queued: bool = False
        self.manual_target_phase: str | None = None
        self.weather_speed_factor: float = 1.0
        self.pending_telemetry_callback: Any = None

    def set_mode(self, mode: str) -> str:
        mode_upper = mode.upper()
        if mode_upper not in CONTROL_MODES:
            raise ValueError(f"Unsupported control mode: {mode}")
        self.mode = mode_upper
        if not self.emergency_active:
            self.saved_mode_before_evp = mode_upper
        if mode_upper == "FIXED":
            if self.phase in ("NS_GREEN", "EW_GREEN"):
                self.phase_duration = self.FIXED_GREEN_SEC
            self.last_decision_reason = f"Switched to Fixed-Time cycle ({int(self.FIXED_GREEN_SEC)}s green)."
        elif mode_upper == "ADAPTIVE":
            if self.phase in ("FLASHING_AMBER", "ALL_RED_HOLD"):
                self._enter_phase("ALL_RED_TO_NS", self.ALL_RED_SEC, "Resuming Adaptive AI control from hold.")
            self.last_decision_reason = "Switched to Adaptive AI density-weighted signal control."
        else:
            self.last_decision_reason = "Operator assumed Manual Override control."
        return self.mode

    def request_manual_phase(self, target_phase: str) -> str:
        target = target_phase.upper()
        valid_targets = {"NS_GREEN", "EW_GREEN", "ALL_RED_HOLD", "FLASHING_AMBER", "PED_SCRAMBLE"}
        if target not in valid_targets:
            raise ValueError(f"Invalid manual target phase: {target_phase}")

        self.mode = "MANUAL"
        self.manual_target_phase = target

        if target == self.phase:
            self.last_decision_reason = f"Manual hold confirmed on {target}."
            return self.phase

        # Enforce safe yellow -> all-red clearance before switching active green axis.
        if target in ("FLASHING_AMBER", "ALL_RED_HOLD"):
            if self.phase == "NS_GREEN":
                self._enter_phase("NS_YELLOW", self.YELLOW_SEC, f"Safe yellow clearance before {target}.")
            elif self.phase == "EW_GREEN":
                self._enter_phase("EW_YELLOW", self.YELLOW_SEC, f"Safe yellow clearance before {target}.")
            elif self.phase in ("NS_YELLOW", "EW_YELLOW", "ALL_RED_TO_EW", "ALL_RED_TO_NS"):
                self.last_decision_reason = f"Completing clearance before {target}."
            else:
                self._enter_phase(target, 9999.0, f"Manual phase set to {target}.")
                self.manual_target_phase = None
        elif target == "NS_GREEN":
            if self.phase == "EW_GREEN":
                self._enter_phase("EW_YELLOW", self.YELLOW_SEC, "Manual switch: clearing East-West before NS Green.")
            elif self.phase in ("EW_YELLOW", "ALL_RED_TO_NS"):
                self.last_decision_reason = "Manual switch: completing clearance to NS Green."
            else:
                self._enter_phase("ALL_RED_TO_NS", 1.0, "Safe all-red buffer before Manual NS Green.")
        elif target == "EW_GREEN":
            if self.phase == "NS_GREEN":
                self._enter_phase("NS_YELLOW", self.YELLOW_SEC, "Manual switch: clearing North-South before EW Green.")
            elif self.phase in ("NS_YELLOW", "ALL_RED_TO_EW"):
                self.last_decision_reason = "Manual switch: completing clearance to EW Green."
            else:
                self._enter_phase("ALL_RED_TO_EW", 1.0, "Safe all-red buffer before Manual EW Green.")
        elif target == "PED_SCRAMBLE":
            if self.phase == "NS_GREEN":
                self._enter_phase("NS_YELLOW", self.YELLOW_SEC, "Clearing NS traffic for Pedestrian Scramble.")
            elif self.phase == "EW_GREEN":
                self._enter_phase("EW_YELLOW", self.YELLOW_SEC, "Clearing EW traffic for Pedestrian Scramble.")
            else:
                self._enter_phase("PED_SCRAMBLE", self.PED_SCRAMBLE_SEC, "Manual Pedestrian Scramble active.")
                self.manual_target_phase = None
        return self.phase

    def trigger_emergency(self, direction: str) -> Vehicle:
        d = direction.upper()
        if d not in DIRECTIONS:
            raise ValueError(f"Invalid direction: {direction}")

        # Spawn emergency vehicle near entry or behind last vehicle so it is visibly approaching.
        approach = self.approaches[d]
        tail_pos = min((v.pos - v.length - 0.04 for v in approach.vehicles), default=0.25)
        spawn_pos = max(-0.08, min(0.25, tail_pos))
        ev = Vehicle(
            id=self._next_vehicle_id,
            kind="emergency",
            turn="straight",
            pos=spawn_pos,
            speed=0.34,
            max_speed=0.38,
            length=0.095,
        )
        self._next_vehicle_id += 1
        approach.vehicles.append(ev)
        approach.vehicles.sort(key=lambda v: v.pos, reverse=True)

        if not self.emergency_active:
            self.saved_mode_before_evp = self.mode if self.mode != "MANUAL" else "ADAPTIVE"
        self.emergency_active = True
        self.emergency_direction = d

        target_green = "NS_GREEN" if d in NS_DIRECTIONS else "EW_GREEN"
        if self.phase == target_green:
            self.phase_duration = max(self.phase_duration, self.phase_elapsed + 12.0)
            self.last_decision_reason = f"Emergency Preemption: holding {target_green} for {d}-bound unit."
        elif self.phase in ("NS_GREEN", "EW_GREEN"):
            yellow_phase = "NS_YELLOW" if self.phase == "NS_GREEN" else "EW_YELLOW"
            self._enter_phase(
                yellow_phase,
                2.5,
                f"Emergency Preemption ({d}): rapid safe clearance initiated.",
            )
        elif self.phase in ("FLASHING_AMBER", "ALL_RED_HOLD", "PED_SCRAMBLE"):
            all_red = "ALL_RED_TO_NS" if d in NS_DIRECTIONS else "ALL_RED_TO_EW"
            self._enter_phase(
                all_red,
                1.0,
                f"Emergency Preemption ({d}): clearing intersection for priority corridor.",
            )
        return ev

    def request_pedestrian(self, direction: str | None = None) -> None:
        if direction:
            d = direction.upper()
            if d not in DIRECTIONS:
                raise ValueError(f"Invalid direction: {direction}")
            self.approaches[d].pedestrian_waiting = True
        else:
            for a in self.approaches.values():
                a.pedestrian_waiting = True
        self.pedestrian_queued = True
        self.last_decision_reason = "Pedestrian crossing demand registered; will serve at next safe clearance."

    def set_demand_rates(self, rates: dict[str, float]) -> None:
        for d, rate in rates.items():
            du = d.upper()
            if du in self.approaches:
                self.approaches[du].arrival_rate_vpm = max(0.0, min(40.0, float(rate)))

    def set_sensor_fault(self, direction: str, camera_online: bool, loop_online: bool) -> None:
        du = direction.upper()
        if du not in self.approaches:
            raise ValueError(f"Invalid direction: {direction}")
        app = self.approaches[du]
        app.camera_online = camera_online
        app.loop_online = loop_online
        if not camera_online or not loop_online:
            self.last_decision_reason = (
                f"Sensor fault on {du} approach; adaptive controller using safe backup timing."
            )
        else:
            self.last_decision_reason = f"All sensors restored on {du} approach."

    def compute_adaptive_green(self, axis: str) -> tuple[float, str]:
        """Compute Webster-inspired green split based on queue density, wait aging, and sensor health."""
        target_dirs = NS_DIRECTIONS if axis == "NS" else EW_DIRECTIONS
        cross_dirs = EW_DIRECTIONS if axis == "NS" else NS_DIRECTIONS

        faulted = any(
            not self.approaches[d].camera_online and not self.approaches[d].loop_online
            for d in target_dirs
        )
        if faulted:
            return (
                self.FIXED_GREEN_SEC,
                f"Sensor degraded on {axis}; applying safe fallback green ({int(self.FIXED_GREEN_SEC)}s).",
            )

        target_demand = 0.0
        target_queue = 0
        target_max_wait = 0.0
        for d in target_dirs:
            app = self.approaches[d]
            q = app.approaching_count()
            target_queue += q
            w = app.max_wait_sec()
            target_max_wait = max(target_max_wait, w)
            # Combine queue count, arrival flow, and wait-time starvation penalty.
            sensor_factor = 1.0 if app.camera_online else 0.85
            target_demand += (q * 1.4 + app.arrival_rate_vpm * 0.25 + min(w, 60.0) * 0.12) * sensor_factor

        cross_demand = 0.0
        cross_queue = 0
        for d in cross_dirs:
            app = self.approaches[d]
            q = app.approaching_count()
            cross_queue += q
            cross_demand += q * 1.2 + app.arrival_rate_vpm * 0.2

        total_demand = max(1.0, target_demand + cross_demand)
        share = target_demand / total_demand

        # Map share [0..1] to [MIN_GREEN_SEC..MAX_GREEN_SEC] with queue bonus.
        raw_green = self.MIN_GREEN_SEC + share * (self.MAX_GREEN_SEC - self.MIN_GREEN_SEC)
        if target_queue >= 12 and cross_queue <= 4:
            raw_green = min(self.MAX_GREEN_SEC, raw_green + 6.0)
        elif target_queue == 0 and cross_queue > 0:
            raw_green = self.MIN_GREEN_SEC

        duration = round(max(self.MIN_GREEN_SEC, min(self.MAX_GREEN_SEC, raw_green)), 1)
        reason = (
            f"Adaptive AI assigned {duration:.0f}s to {axis} "
            f"(queue={target_queue} vs cross={cross_queue}, max wait={target_max_wait:.0f}s)."
        )
        return duration, reason

    def _enter_phase(self, new_phase: str, duration: float, reason: str) -> None:
        self.phase = new_phase
        self.phase_elapsed = 0.0
        self.phase_duration = duration
        self.last_decision_reason = reason

    def _next_phase_after_transition(self) -> None:
        # Handle emergency preemption priority first.
        if self.emergency_active and self.emergency_direction:
            ev_axis = "NS" if self.emergency_direction in NS_DIRECTIONS else "EW"
            target_green = f"{ev_axis}_GREEN"
            if self.phase in ("NS_YELLOW", "EW_YELLOW"):
                next_all_red = "ALL_RED_TO_NS" if ev_axis == "NS" else "ALL_RED_TO_EW"
                self._enter_phase(
                    next_all_red,
                    1.2,
                    f"Emergency Preemption ({self.emergency_direction}): all-red safety clearance.",
                )
                return
            if self.phase in ("ALL_RED_TO_NS", "ALL_RED_TO_EW"):
                self._enter_phase(
                    target_green,
                    16.0,
                    f"Emergency Preemption active: {target_green} cleared for {self.emergency_direction}-bound unit.",
                )
                return

        # Handle manual override pending target.
        if self.mode == "MANUAL" and self.manual_target_phase:
            target = self.manual_target_phase
            if self.phase in ("NS_YELLOW", "EW_YELLOW"):
                if target in ("FLASHING_AMBER", "ALL_RED_HOLD", "PED_SCRAMBLE"):
                    dur = self.PED_SCRAMBLE_SEC if target == "PED_SCRAMBLE" else 9999.0
                    self._enter_phase(target, dur, f"Manual override active: {target}.")
                    self.manual_target_phase = None
                    return
                all_red = "ALL_RED_TO_NS" if target == "NS_GREEN" else "ALL_RED_TO_EW"
                self._enter_phase(all_red, self.ALL_RED_SEC, f"All-red clearance before {target}.")
                return
            if self.phase in ("ALL_RED_TO_NS", "ALL_RED_TO_EW"):
                self._enter_phase(target, 9999.0, f"Manual hold active on {target}.")
                self.manual_target_phase = None
                return

        if self.phase == "NS_GREEN":
            self._enter_phase("NS_YELLOW", self.YELLOW_SEC, "North-South yellow clearance.")
        elif self.phase == "NS_YELLOW":
            self._enter_phase("ALL_RED_TO_EW", self.ALL_RED_SEC, "All-red intersection clearance.")
        elif self.phase == "ALL_RED_TO_EW":
            if self.pedestrian_queued:
                self._enter_phase("PED_SCRAMBLE", self.PED_SCRAMBLE_SEC, "Serving queued pedestrian crosswalk phase.")
                self._clear_pedestrians()
                return
            if self.mode == "ADAPTIVE":
                dur, reason = self.compute_adaptive_green("EW")
            else:
                dur = self.FIXED_GREEN_SEC
                reason = f"Fixed-Time East-West green ({int(dur)}s)."
            self._enter_phase("EW_GREEN", dur, reason)
        elif self.phase == "EW_GREEN":
            self._enter_phase("EW_YELLOW", self.YELLOW_SEC, "East-West yellow clearance.")
        elif self.phase == "EW_YELLOW":
            self._enter_phase("ALL_RED_TO_NS", self.ALL_RED_SEC, "All-red intersection clearance.")
        elif self.phase in ("ALL_RED_TO_NS", "PED_SCRAMBLE"):
            if self.phase == "ALL_RED_TO_NS" and self.pedestrian_queued:
                self._enter_phase("PED_SCRAMBLE", self.PED_SCRAMBLE_SEC, "Serving queued pedestrian crosswalk phase.")
                self._clear_pedestrians()
                return
            if self.mode == "ADAPTIVE":
                dur, reason = self.compute_adaptive_green("NS")
            else:
                dur = self.FIXED_GREEN_SEC
                reason = f"Fixed-Time North-South green ({int(dur)}s)."
            self._enter_phase("NS_GREEN", dur, reason)

    def _clear_pedestrians(self) -> None:
        self.pedestrian_queued = False
        for app in self.approaches.values():
            app.pedestrian_waiting = False

    def step(self, dt: float) -> list[dict[str, Any]]:
        """Advance simulation by dt seconds (sub-stepped at <= 0.1s for stability)."""
        events: list[dict[str, Any]] = []
        remaining = max(0.0, dt)
        while remaining > 1e-6:
            sub_dt = min(0.1, remaining)
            events.extend(self._step_sub(sub_dt))
            remaining -= sub_dt
        return events

    def _step_sub(self, dt: float) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        self.sim_time += dt
        self.phase_elapsed += dt

        # Update emergency status if active emergency vehicle has cleared the box.
        if self.emergency_active and self.emergency_direction:
            ev_app = self.approaches[self.emergency_direction]
            if not ev_app.has_emergency():
                cleared_dir = self.emergency_direction
                self.emergency_active = False
                self.emergency_direction = None
                self.mode = self.saved_mode_before_evp
                self.last_decision_reason = (
                    f"Emergency unit cleared {cleared_dir} corridor; resuming {self.mode} control."
                )
                events.append(
                    {
                        "type": "EVP_CLEARED",
                        "intersection_id": self.id,
                        "details": f"Emergency preemption cleared on {cleared_dir}; resumed {self.mode}.",
                    }
                )
                # Cap current green reasonably so normal cycling resumes cleanly.
                self.phase_duration = min(self.phase_duration, self.phase_elapsed + 4.0)

        # Adaptive early gap-out or dynamic green extension.
        if (
            self.mode == "ADAPTIVE"
            and not self.emergency_active
            and self.phase in ("NS_GREEN", "EW_GREEN")
            and self.phase_elapsed >= self.MIN_GREEN_SEC
        ):
            active_dirs = NS_DIRECTIONS if self.phase == "NS_GREEN" else EW_DIRECTIONS
            cross_dirs = EW_DIRECTIONS if self.phase == "NS_GREEN" else NS_DIRECTIONS
            active_q = sum(self.approaches[d].approaching_count() for d in active_dirs)
            cross_q = sum(self.approaches[d].approaching_count() for d in cross_dirs)

            if active_q == 0 and cross_q >= 2 and self.phase_duration - self.phase_elapsed > 1.5:
                self.phase_duration = self.phase_elapsed + 0.5
                self.last_decision_reason = (
                    f"Adaptive gap-out: {self.phase[:2]} cleared while {cross_q} vehicles wait on cross street."
                )
            elif active_q >= 8 and cross_q <= 2 and self.phase_duration < self.MAX_GREEN_SEC:
                extension = min(self.MAX_GREEN_SEC, self.phase_duration + 0.4)
                if extension > self.phase_duration:
                    self.phase_duration = extension

        # Phase transition check (manual holds stay indefinite unless overridden or EVP).
        if self.phase not in ("FLASHING_AMBER", "ALL_RED_HOLD") or self.emergency_active:
            if self.mode != "MANUAL" or self.manual_target_phase or self.phase not in ("NS_GREEN", "EW_GREEN"):
                if self.phase_elapsed >= self.phase_duration:
                    self._next_phase_after_transition()

        # Spawn and advance vehicles for each approach.
        for d in DIRECTIONS:
            self._update_approach_vehicles(self.approaches[d], dt)

        return events

    def _update_approach_vehicles(self, app: ApproachState, dt: float) -> None:
        # Spawn vehicles based on arrival rate (vehicles per minute -> probability per second).
        if len(app.vehicles) < 34 and app.arrival_rate_vpm > 0:
            prob = (app.arrival_rate_vpm / 60.0) * dt
            if self._rng.random() < prob:
                # Check space near entry (pos = 0.0).
                last_pos = min((v.pos for v in app.vehicles), default=1.0)
                if last_pos > 0.13:
                    roll = self._rng.random()
                    if roll < 0.36:
                        kind, length, max_spd = "two_wheeler", 0.048, 0.33
                    elif roll < 0.52:
                        kind, length, max_spd = "auto", 0.058, 0.25
                    elif roll < 0.76:
                        kind, length, max_spd = "car", 0.070, 0.29
                    elif roll < 0.86:
                        kind, length, max_spd = "suv", 0.080, 0.27
                    elif roll < 0.95:
                        kind, length, max_spd = "bus", 0.105, 0.21
                    else:
                        kind, length, max_spd = "truck", 0.100, 0.21
                    turn_roll = self._rng.random()
                    turn = "left" if turn_roll < 0.18 else ("right" if turn_roll < 0.36 else "straight")
                    app.vehicles.append(
                        Vehicle(
                            id=self._next_vehicle_id,
                            kind=kind,
                            turn=turn,
                            pos=0.0,
                            speed=max_spd * 0.85,
                            max_speed=max_spd,
                            length=length,
                        )
                    )
                    self._next_vehicle_id += 1

        # Sort front-to-back (largest pos first).
        app.vehicles.sort(key=lambda v: v.pos, reverse=True)
        signal = app.signal_color(self.phase)

        surviving: list[Vehicle] = []
        for idx, veh in enumerate(app.vehicles):
            desired_speed = veh.max_speed * self.weather_speed_factor
            if signal == "FLASH_AMBER":
                desired_speed = desired_speed * 0.55

            # Stop-line constraint if vehicle hasn't crossed stop line (pos <= 0.985).
            if veh.pos <= 0.985:
                must_stop = signal == "RED" or (signal == "YELLOW" and veh.pos < 0.86)
                if must_stop:
                    dist_to_stop = 0.98 - veh.pos
                    if dist_to_stop <= 0.02:
                        desired_speed = 0.0
                    elif dist_to_stop < 0.22:
                        desired_speed = min(desired_speed, dist_to_stop * 1.1)

            # Car-following constraint against the vehicle directly ahead.
            if idx > 0:
                ahead = app.vehicles[idx - 1]
                gap = ahead.pos - ahead.length - veh.pos
                min_gap = 0.032
                if gap <= min_gap:
                    desired_speed = 0.0
                elif gap < 0.18:
                    desired_speed = min(desired_speed, max(0.0, (gap - min_gap) * 1.8))

            # Smooth acceleration / braking.
            if desired_speed > veh.speed:
                veh.speed = min(desired_speed, veh.speed + 0.32 * dt)
            else:
                veh.speed = max(desired_speed, veh.speed - 0.55 * dt)

            veh.pos += veh.speed * dt

            if veh.pos <= 1.01 and veh.speed < 0.08:
                veh.wait_sec += dt

            if not veh.counted_exit and veh.pos > 1.06:
                veh.counted_exit = True
                app.total_departed += 1
                app.recent_departures.append(self.sim_time)
                app.recent_wait_samples.append(veh.wait_sec)
                if len(app.recent_wait_samples) > 30:
                    app.recent_wait_samples.popleft()

            if veh.pos < 2.05:
                surviving.append(veh)

        app.vehicles = surviving

        # Prune departure timestamps older than 60 simulated seconds.
        cutoff = self.sim_time - 60.0
        while app.recent_departures and app.recent_departures[0] < cutoff:
            app.recent_departures.popleft()

    def metrics(self) -> dict[str, Any]:
        total_queue = sum(a.queue_count() for a in self.approaches.values())
        total_approaching = sum(a.approaching_count() for a in self.approaches.values())
        waits = [a.avg_wait_sec() for a in self.approaches.values() if a.avg_wait_sec() > 0]
        avg_wait = sum(waits) / len(waits) if waits else 0.0
        throughput_per_min = float(sum(len(a.recent_departures) for a in self.approaches.values()))

        # Congestion index [0..100] combining queue occupancy and average wait time.
        congestion_index = min(100.0, (total_approaching * 2.1) + (avg_wait * 0.9))
        if congestion_index < 25:
            congestion_level = "LOW"
        elif congestion_index < 55:
            congestion_level = "MODERATE"
        elif congestion_index < 80:
            congestion_level = "HEAVY"
        else:
            congestion_level = "CRITICAL"

        return {
            "total_queue": total_queue,
            "total_approaching": total_approaching,
            "avg_wait_sec": round(avg_wait, 1),
            "throughput_per_min": round(throughput_per_min, 1),
            "total_departed": sum(a.total_departed for a in self.approaches.values()),
            "congestion_index": round(congestion_index, 1),
            "congestion_level": congestion_level,
        }

    def to_dict(self) -> dict[str, Any]:
        remaining = max(0.0, self.phase_duration - self.phase_elapsed)
        if self.phase in ("FLASHING_AMBER", "ALL_RED_HOLD") or (
            self.mode == "MANUAL" and self.phase in ("NS_GREEN", "EW_GREEN") and not self.manual_target_phase
        ):
            countdown: float | None = None
        else:
            countdown = round(remaining, 1)

        return {
            "id": self.id,
            "name": self.name,
            "corridor": self.corridor,
            "mode": self.mode,
            "phase": self.phase,
            "phase_elapsed": round(self.phase_elapsed, 1),
            "phase_duration": round(self.phase_duration, 1),
            "countdown_sec": countdown,
            "decision_reason": self.last_decision_reason,
            "emergency_active": self.emergency_active,
            "emergency_direction": self.emergency_direction,
            "pedestrian_queued": self.pedestrian_queued,
            "metrics": self.metrics(),
            "approaches": {
                d: {
                    "direction": d,
                    "signal": app.signal_color(self.phase),
                    "queue_count": app.queue_count(),
                    "approaching_count": app.approaching_count(),
                    "avg_wait_sec": round(app.avg_wait_sec(), 1),
                    "max_wait_sec": round(app.max_wait_sec(), 1),
                    "arrival_rate_vpm": round(app.arrival_rate_vpm, 1),
                    "throughput_per_min": len(app.recent_departures),
                    "pedestrian_waiting": app.pedestrian_waiting,
                    "camera_online": app.camera_online,
                    "loop_online": app.loop_online,
                    "has_emergency": app.has_emergency(),
                    "vehicles": [v.to_dict() for v in app.vehicles],
                }
                for d, app in self.approaches.items()
            },
        }


class TrafficNetworkEngine:
    """Manages the 4-intersection urban network, background tick loop, alerts, and DB persistence."""

    def __init__(self, db: TrafficDatabase, seed: int | None = None) -> None:
        self.db = db
        self._lock = threading.Lock()
        self._rng = random.Random(seed)
        self.running = True
        self.paused = False
        self.speed_multiplier = 1.0
        self.active_preset = "OMR_IT_MORNING"
        self.monsoon_rain = False
        self._last_telemetry_ts = 0.0
        self._thread: threading.Thread | None = None

        self.intersections: dict[str, IntersectionController] = {
            "CHN-01": IntersectionController(
                "CHN-01",
                "Kathipara Junction (Guindy)",
                "GST Rd & Anna Salai / Inner Ring Rd",
                {"N": 21.0, "S": 18.0, "E": 14.0, "W": 13.0},
                rng=random.Random(self._rng.randint(1, 100000)),
            ),
            "CHN-02": IntersectionController(
                "CHN-02",
                "Madhya Kailash (Tidel Park)",
                "OMR IT Corridor & Sardar Patel Rd",
                {"N": 23.0, "S": 16.0, "E": 15.0, "W": 12.0},
                rng=random.Random(self._rng.randint(1, 100000)),
            ),
            "CHN-03": IntersectionController(
                "CHN-03",
                "Gemini Circle (Anna Flyover)",
                "Anna Salai & Nungambakkam High Rd",
                {"N": 14.0, "S": 15.0, "E": 17.0, "W": 15.0},
                rng=random.Random(self._rng.randint(1, 100000)),
            ),
            "CHN-04": IntersectionController(
                "CHN-04",
                "Koyambedu CMBT Signal",
                "100 Feet Rd & Poonamallee High Rd",
                {"N": 17.0, "S": 16.0, "E": 19.0, "W": 18.0},
                rng=random.Random(self._rng.randint(1, 100000)),
            ),
        }

        # Warm up simulation for 18 seconds so dashboard opens with active traffic queues.
        self.step(18.0, record_db=True)
        self.db.log_event(
            "NETWORK",
            "SYSTEM_BOOT",
            "Greater Chennai Smart Traffic Signal Control & Monitoring Engine initialized (4 junctions, LHT).",
            actor="SYSTEM",
        )

    def start_background_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.running = True
        self._thread = threading.Thread(target=self._run_loop, name="TrafficSimLoop", daemon=True)
        self._thread.start()

    def stop_background_loop(self) -> None:
        self.running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        last_wall = time.monotonic()
        while self.running:
            time.sleep(0.1)
            now = time.monotonic()
            wall_dt = min(0.5, now - last_wall)
            last_wall = now
            with self._lock:
                if not self.paused:
                    self.step(wall_dt * self.speed_multiplier, record_db=True)

    def step(self, dt: float, record_db: bool = False) -> None:
        """Advance all intersections by dt simulated seconds."""
        for inter in self.intersections.values():
            events = inter.step(dt)
            for ev in events:
                self.db.log_event(ev["intersection_id"], ev["type"], ev["details"], actor="SYSTEM")
                if ev["type"] == "EVP_CLEARED":
                    self.db.resolve_alerts(inter.id, "EMERGENCY")

        now_wall = time.time()
        if record_db and (now_wall - self._last_telemetry_ts >= 2.0 or self._last_telemetry_ts == 0.0):
            self._last_telemetry_ts = now_wall
            for inter in self.intersections.values():
                m = inter.metrics()
                self.db.record_telemetry(
                    intersection_id=inter.id,
                    mode=inter.mode,
                    phase=inter.phase,
                    total_queue=m["total_queue"],
                    avg_wait_sec=m["avg_wait_sec"],
                    throughput_per_min=m["throughput_per_min"],
                    congestion_index=m["congestion_index"],
                    timestamp=now_wall,
                )
                if m["congestion_index"] >= 75.0:
                    self.db.create_alert(
                        inter.id,
                        "HIGH",
                        "CONGESTION",
                        f"Heavy congestion detected at {inter.name} (index {m['congestion_index']:.0f}%, queue {m['total_queue']}).",
                        timestamp=now_wall,
                    )
                elif m["congestion_index"] < 55.0:
                    self.db.resolve_alerts(inter.id, "CONGESTION")

    def _get_intersection(self, intersection_id: str) -> IntersectionController:
        if intersection_id not in self.intersections:
            raise KeyError(f"Unknown intersection: {intersection_id}")
        return self.intersections[intersection_id]

    def set_mode(self, intersection_id: str, mode: str) -> dict[str, Any]:
        with self._lock:
            inter = self._get_intersection(intersection_id)
            chosen = inter.set_mode(mode)
            self.db.log_event(
                intersection_id,
                "MODE_CHANGE",
                f"Control mode changed to {chosen}.",
                actor="OPERATOR",
            )
            return inter.to_dict()

    def set_all_modes(self, mode: str) -> list[dict[str, Any]]:
        with self._lock:
            result = []
            for inter in self.intersections.values():
                chosen = inter.set_mode(mode)
                result.append(inter.to_dict())
            self.db.log_event(
                "NETWORK",
                "NETWORK_MODE_CHANGE",
                f"All intersections switched to {chosen} mode.",
                actor="OPERATOR",
            )
            return result

    def manual_override(self, intersection_id: str, target_phase: str) -> dict[str, Any]:
        with self._lock:
            inter = self._get_intersection(intersection_id)
            phase = inter.request_manual_phase(target_phase)
            self.db.log_event(
                intersection_id,
                "MANUAL_OVERRIDE",
                f"Operator requested manual phase {target_phase} (active transition: {phase}).",
                actor="OPERATOR",
            )
            return inter.to_dict()

    def trigger_emergency(self, intersection_id: str, direction: str) -> dict[str, Any]:
        with self._lock:
            inter = self._get_intersection(intersection_id)
            ev = inter.trigger_emergency(direction)
            self.db.log_event(
                intersection_id,
                "EMERGENCY_PREEMPTION",
                f"Emergency vehicle #{ev.id} approaching from {direction.upper()}; EVP corridor activated.",
                actor="DISPATCH",
            )
            self.db.create_alert(
                intersection_id,
                "CRITICAL",
                "EMERGENCY",
                f"Emergency Vehicle Preemption active on {direction.upper()} approach at {inter.name}.",
            )
            return inter.to_dict()

    def request_pedestrian(self, intersection_id: str, direction: str | None = None) -> dict[str, Any]:
        with self._lock:
            inter = self._get_intersection(intersection_id)
            inter.request_pedestrian(direction)
            self.db.log_event(
                intersection_id,
                "PEDESTRIAN_REQUEST",
                f"Crosswalk signal requested ({direction.upper() if direction else 'ALL'}).",
                actor="FIELD_SENSOR",
            )
            return inter.to_dict()

    def set_demand(self, intersection_id: str, rates: dict[str, float]) -> dict[str, Any]:
        with self._lock:
            inter = self._get_intersection(intersection_id)
            inter.set_demand_rates(rates)
            summary = ", ".join(f"{k.upper()}={float(v):.0f}/m" for k, v in rates.items())
            self.db.log_event(
                intersection_id,
                "DEMAND_UPDATE",
                f"Arrival rates adjusted: {summary}.",
                actor="OPERATOR",
            )
            return inter.to_dict()

    def set_sensor_fault(
        self, intersection_id: str, direction: str, camera_online: bool, loop_online: bool
    ) -> dict[str, Any]:
        with self._lock:
            inter = self._get_intersection(intersection_id)
            inter.set_sensor_fault(direction, camera_online, loop_online)
            if not camera_online or not loop_online:
                self.db.log_event(
                    intersection_id,
                    "SENSOR_FAULT",
                    f"Sensor fault on {direction.upper()} (camera={camera_online}, loop={loop_online}).",
                    actor="DIAGNOSTICS",
                )
                self.db.create_alert(
                    intersection_id,
                    "MEDIUM",
                    "SENSOR_FAULT",
                    f"Sensor degradation on {direction.upper()} approach at {inter.name}; fallback timing active.",
                )
            else:
                self.db.log_event(
                    intersection_id,
                    "SENSOR_RESTORED",
                    f"Sensors restored on {direction.upper()} approach.",
                    actor="DIAGNOSTICS",
                )
                self.db.resolve_alerts(intersection_id, "SENSOR_FAULT")
            return inter.to_dict()

    def apply_preset(self, preset_name: str) -> dict[str, Any]:
        key = preset_name.upper()
        if key not in DEMAND_PRESETS:
            raise ValueError(f"Unknown preset: {preset_name}")
        with self._lock:
            self.active_preset = key
            self.monsoon_rain = key == "MONSOON_SLOWDOWN"
            weather_factor = 0.68 if self.monsoon_rain else 1.0
            base_rates = DEMAND_PRESETS[key]
            for idx, inter in enumerate(self.intersections.values()):
                # Slight variation across junctions for realistic corridor dynamics.
                adjusted = {
                    d: max(2.0, rate + ((idx % 2) * 2.0 - 1.0))
                    for d, rate in base_rates.items()
                }
                inter.set_demand_rates(adjusted)
                inter.weather_speed_factor = weather_factor
            self.db.log_event(
                "NETWORK",
                "SCENARIO_PRESET",
                f"Applied Chennai traffic scenario: {key} (monsoon_rain={self.monsoon_rain}).",
                actor="OPERATOR",
            )
            return self._get_state_snapshot_unlocked()

    def set_simulation_control(
        self,
        paused: bool | None = None,
        speed_multiplier: float | None = None,
        monsoon_rain: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if paused is not None:
                self.paused = bool(paused)
            if speed_multiplier is not None:
                self.speed_multiplier = max(0.5, min(8.0, float(speed_multiplier)))
            if monsoon_rain is not None:
                self.monsoon_rain = bool(monsoon_rain)
                factor = 0.68 if self.monsoon_rain else 1.0
                for inter in self.intersections.values():
                    inter.weather_speed_factor = factor
                self.db.log_event(
                    "NETWORK",
                    "WEATHER_MODE",
                    f"NE Monsoon rain mode {'ENABLED (32% speed reduction)' if self.monsoon_rain else 'CLEARED'}.",
                    actor="OPERATOR",
                )
            return {
                "paused": self.paused,
                "speed_multiplier": self.speed_multiplier,
                "monsoon_rain": self.monsoon_rain,
            }

    def _get_state_snapshot_unlocked(self) -> dict[str, Any]:
        intersections_data = {iid: inter.to_dict() for iid, inter in self.intersections.items()}
        total_vehicles = sum(
            sum(len(a.vehicles) for a in inter.approaches.values())
            for inter in self.intersections.values()
        )
        total_queue = sum(d["metrics"]["total_queue"] for d in intersections_data.values())
        avg_wait = sum(d["metrics"]["avg_wait_sec"] for d in intersections_data.values()) / len(intersections_data)
        total_throughput = sum(d["metrics"]["throughput_per_min"] for d in intersections_data.values())
        avg_congestion = sum(d["metrics"]["congestion_index"] for d in intersections_data.values()) / len(
            intersections_data
        )
        active_evp = sum(1 for d in intersections_data.values() if d["emergency_active"])

        return {
            "timestamp": time.time(),
            "city": "Chennai",
            "driving_side": "LHT",
            "simulation": {
                "paused": self.paused,
                "speed_multiplier": self.speed_multiplier,
                "active_preset": self.active_preset,
                "monsoon_rain": self.monsoon_rain,
            },
            "network_summary": {
                "active_vehicles": total_vehicles,
                "total_queue": total_queue,
                "avg_wait_sec": round(avg_wait, 1),
                "total_throughput_per_min": round(total_throughput, 1),
                "avg_congestion_index": round(avg_congestion, 1),
                "active_emergency_count": active_evp,
            },
            "intersections": intersections_data,
            "alerts": self.db.get_alerts(include_resolved=False, limit=15),
            "recent_events": self.db.get_events(limit=25),
        }

    def get_state_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._get_state_snapshot_unlocked()
