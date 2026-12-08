
(() => {
  "use strict";

  // Render-hosted Python backend
  const API_BASE = "https://smart-traffic-t660.onrender.com";
  const apiUrl = (path) => `${API_BASE}${path}`;

  const DIRECTIONS = ["N", "S", "E", "W"];
  const DIR_LABELS = {
    N: "North Approach",
    S: "South Approach",
    E: "East Approach",
    W: "West Approach",
  };

  let latestState = null;
  let selectedId = "CHN-01";
  let logFilterSelectedOnly = false;
  let telemetryHistory = [];
  let lastAnalyticsFetch = 0;
  let demandControlsBoundFor = null;
  let blinkPhase = 0;

  // DOM references
  const connStatusEl = document.getElementById("conn-status");
  const presetSelect = document.getElementById("preset-select");
  const monsoonBtn = document.getElementById("btn-monsoon");
  const pauseBtn = document.getElementById("btn-pause");
  const speedButtons = document.getElementById("speed-buttons");
  const intersectionListEl = document.getElementById("intersection-list");
  const alertsListEl = document.getElementById("alerts-list");
  const alertCountBadgeEl = document.getElementById("alert-count-badge");
  const approachMetricsEl = document.getElementById("approach-metrics-grid");
  const demandControlsEl = document.getElementById("demand-controls");
  const auditLogBodyEl = document.getElementById("audit-log-body");
  const exportCsvBtn = document.getElementById("btn-export-csv");

  const interCanvas = document.getElementById("intersection-canvas");
  const interCtx = interCanvas.getContext("2d");
  const chartCanvas = document.getElementById("telemetry-chart");
  const chartCtx = chartCanvas.getContext("2d");

  async function apiPost(url, payload = {}) {
    const resp = await fetch(apiUrl(url), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ error: resp.statusText }));
      throw new Error(err.error || resp.statusText);
    }

    return resp.json();
  }

  async function fetchInitialState() {
    try {
      const resp = await fetch(apiUrl("/api/state"));

      if (resp.ok) {
        handleStateUpdate(await resp.json());
      }
    } catch (err) {
      console.error("Initial fetch failed:", err);
    }
  }

  async function fetchAnalytics(force = false) {
    const now = Date.now();

    if (!force && now - lastAnalyticsFetch < 2000) return;

    lastAnalyticsFetch = now;

    try {
      const resp = await fetch(
        apiUrl(`/api/analytics?intersection_id=${encodeURIComponent(selectedId)}&limit=45`)
      );

      if (resp.ok) {
        const data = await resp.json();
        telemetryHistory = data.history || [];
        drawTelemetryChart();
      }
    } catch (err) {
      console.error("Analytics fetch failed:", err);
    }
  }

  function connectSSE() {
    const es = new EventSource(apiUrl("/api/stream"));

    es.addEventListener("state", (evt) => {
      connStatusEl.textContent = "LIVE STREAM";
      connStatusEl.className = "status-pill live";

      try {
        const snapshot = JSON.parse(evt.data);
        handleStateUpdate(snapshot);
      } catch (e) {
        console.error("Invalid SSE JSON", e);
      }
    });

    es.onerror = () => {
      connStatusEl.textContent = "RECONNECTING";
      connStatusEl.className = "status-pill connecting";
    };
  }

  function handleStateUpdate(snapshot) {
    latestState = snapshot;

    if (!snapshot.intersections[selectedId]) {
      selectedId = Object.keys(snapshot.intersections)[0];
    }

    updateTopBar(snapshot);
    updateKPIs(snapshot.network_summary);
    renderIntersectionCards(snapshot.intersections);
    renderAlerts(snapshot.alerts || []);
    renderSelectedIntersection(snapshot.intersections[selectedId]);
    renderAuditLogs(snapshot.recent_events || []);

    fetchAnalytics(false);
  }

  function updateTopBar(snapshot) {
    const sim = snapshot.simulation;

    if (sim.active_preset && presetSelect.value !== sim.active_preset) {
      presetSelect.value = sim.active_preset;
    }

    monsoonBtn.textContent = sim.monsoon_rain
      ? "Monsoon: Heavy Rain"
      : "Monsoon: Clear";

    monsoonBtn.classList.toggle("active", Boolean(sim.monsoon_rain));

    pauseBtn.textContent = sim.paused ? "Resume" : "Pause";
    pauseBtn.classList.toggle("active", sim.paused);

    speedButtons.querySelectorAll("button").forEach((btn) => {
      const val = parseFloat(btn.dataset.speed);
      btn.classList.toggle(
        "active",
        Math.abs(val - sim.speed_multiplier) < 0.01
      );
    });

    exportCsvBtn.href = apiUrl(
      `/api/export/csv?intersection_id=${encodeURIComponent(selectedId)}`
    );
  }

  function updateKPIs(summary) {
    document.getElementById("kpi-vehicles").textContent =
      summary.active_vehicles;

    document.getElementById("kpi-queue").textContent =
      summary.total_queue;

    document.getElementById("kpi-wait").textContent =
      `${summary.avg_wait_sec.toFixed(1)} s`;

    document.getElementById("kpi-throughput").textContent =
      `${summary.total_throughput_per_min.toFixed(0)} veh/m`;

    document.getElementById("kpi-congestion").textContent =
      `Avg Congestion Index: ${summary.avg_congestion_index.toFixed(1)}%` +
      (summary.active_emergency_count > 0
        ? ` • ${summary.active_emergency_count} EVP Active`
        : "");
  }

  function renderIntersectionCards(intersections) {
    intersectionListEl.innerHTML = "";

    Object.values(intersections).forEach((inter) => {
      const card = document.createElement("div");

      card.className =
        `inter-card ${inter.id === selectedId ? "selected" : ""}`;

      card.onclick = () => {
        selectedId = inter.id;
        demandControlsBoundFor = null;
        fetchAnalytics(true);
        handleStateUpdate(latestState);
      };

      const m = inter.metrics;

      card.innerHTML = `
        <div class="inter-card-top">
          <span class="inter-id">${inter.id} • ${inter.mode}</span>
          <span class="cong-badge cong-${m.congestion_level}">
            ${m.congestion_level}
          </span>
        </div>
        <div class="inter-name">${inter.name}</div>
        <div class="inter-card-meta">
          <span>Phase: <strong>${inter.phase}</strong></span>
          <span>Q: ${m.total_queue} | ${m.avg_wait_sec.toFixed(1)}s</span>
        </div>
        ${
          inter.emergency_active
            ? `<span class="evp-flag">EMERGENCY PREEMPTION (${inter.emergency_direction})</span>`
            : ""
        }
      `;

      intersectionListEl.appendChild(card);
    });
  }

  function renderAlerts(alerts) {
    alertCountBadgeEl.textContent = alerts.length;

    if (!alerts.length) {
      alertsListEl.innerHTML =
        '<div class="empty-state">No active system alerts.</div>';
      return;
    }

    alertsListEl.innerHTML = "";

    alerts.forEach((al) => {
      const item = document.createElement("div");
      item.className = `alert-item ${al.severity}`;

      item.innerHTML = `
        <div class="alert-top">
          <span>${al.intersection_id} • ${al.category}</span>
          <button class="alert-resolve-btn" data-id="${al.id}">
            Resolve
          </button>
        </div>
        <div>${al.message}</div>
      `;

      item.querySelector(".alert-resolve-btn").onclick = async () => {
        try {
          await apiPost(`/api/alerts/${al.id}/resolve`);
          fetchInitialState();
        } catch (err) {
          console.error("Alert resolution failed:", err);
        }
      };

      alertsListEl.appendChild(item);
    });
  }

  function renderSelectedIntersection(inter) {
    document.getElementById("selected-title").textContent =
      `${inter.id}: ${inter.name}`;

    document.getElementById("selected-corridor").textContent =
      inter.corridor;

    document.getElementById("selected-mode").textContent =
      inter.mode;

    document.getElementById("ctrl-node-id").textContent =
      inter.id;

    const phaseEl = document.getElementById("selected-phase");

    phaseEl.textContent = inter.phase;
    phaseEl.className = "phase-pill";

    if (
      inter.phase.includes("YELLOW") ||
      inter.phase === "FLASHING_AMBER"
    ) {
      phaseEl.classList.add("yellow");
    } else if (
      inter.phase.includes("RED") ||
      inter.phase === "PED_SCRAMBLE"
    ) {
      phaseEl.classList.add("red");
    }

    document.getElementById("selected-countdown").textContent =
      inter.countdown_sec !== null
        ? `${inter.countdown_sec.toFixed(1)}s`
        : "HOLD";

    document.getElementById("decision-reason").textContent =
      inter.decision_reason;

    document.querySelectorAll(".mode-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === inter.mode);
    });

    approachMetricsEl.innerHTML = "";

    DIRECTIONS.forEach((d) => {
      const app = inter.approaches[d];
      const box = document.createElement("div");

      box.className = "approach-stat";

      box.innerHTML = `
        <div class="approach-stat-head">
          <span>${d} (${app.signal})</span>
          <span class="sig-dot ${app.signal}"></span>
        </div>
        <div>Queue: <strong>${app.queue_count}</strong> (Total ${app.approaching_count})</div>
        <div>Avg Wait: <strong>${app.avg_wait_sec.toFixed(1)}s</strong></div>
        <div>Flow: <strong>${app.throughput_per_min} veh/m</strong></div>
      `;

      approachMetricsEl.appendChild(box);
    });

    renderDemandAndSensorControls(inter);
    drawIntersectionCanvas(inter);
  }

  function renderDemandAndSensorControls(inter) {
    if (demandControlsBoundFor === inter.id) {
      DIRECTIONS.forEach((d) => {
        const app = inter.approaches[d];
        const valSpan = document.getElementById(`demand-val-${d}`);
        const slider = document.getElementById(`demand-slider-${d}`);

        if (valSpan && document.activeElement !== slider) {
          valSpan.textContent = `${app.arrival_rate_vpm.toFixed(0)} veh/m`;
          slider.value = app.arrival_rate_vpm;
        }

        const camBtn = document.getElementById(`cam-btn-${d}`);
        const loopBtn = document.getElementById(`loop-btn-${d}`);

        if (camBtn) {
          camBtn.classList.toggle("fault", !app.camera_online);
          camBtn.textContent = app.camera_online ? "Cam: OK" : "Cam: FAULT";
        }

        if (loopBtn) {
          loopBtn.classList.toggle("fault", !app.loop_online);
          loopBtn.textContent = app.loop_online ? "Loop: OK" : "Loop: FAULT";
        }
      });

      return;
    }

    demandControlsBoundFor = inter.id;
    demandControlsEl.innerHTML = "";

    DIRECTIONS.forEach((d) => {
      const app = inter.approaches[d];
      const row = document.createElement("div");

      row.className = "demand-row";

      row.innerHTML = `
        <div class="demand-row-top">
          <span>${DIR_LABELS[d]}</span>
          <span id="demand-val-${d}">${app.arrival_rate_vpm.toFixed(0)} veh/m</span>
        </div>
        <input type="range" min="0" max="35" step="1"
          value="${app.arrival_rate_vpm}"
          class="demand-slider" id="demand-slider-${d}" />
        <div class="sensor-toggles">
          <button class="sensor-btn ${app.camera_online ? "" : "fault"}"
            id="cam-btn-${d}">
            ${app.camera_online ? "Cam: OK" : "Cam: FAULT"}
          </button>
          <button class="sensor-btn ${app.loop_online ? "" : "fault"}"
            id="loop-btn-${d}">
            ${app.loop_online ? "Loop: OK" : "Loop: FAULT"}
          </button>
        </div>
      `;

      const slider = row.querySelector(`#demand-slider-${d}`);
      const valSpan = row.querySelector(`#demand-val-${d}`);

      slider.addEventListener("input", () => {
        valSpan.textContent = `${slider.value} veh/m`;
      });

      slider.addEventListener("change", async () => {
        try {
          await apiPost(`/api/intersections/${selectedId}/demand`, {
            [d]: parseFloat(slider.value),
          });
        } catch (err) {
          console.error("Demand update failed:", err);
        }
      });

      row.querySelector(`#cam-btn-${d}`).addEventListener("click", async () => {
        try {
          const cur = latestState.intersections[selectedId].approaches[d];

          await apiPost(`/api/intersections/${selectedId}/fault`, {
            direction: d,
            camera_online: !cur.camera_online,
            loop_online: cur.loop_online,
          });
        } catch (err) {
          console.error("Camera control failed:", err);
        }
      });

      row.querySelector(`#loop-btn-${d}`).addEventListener("click", async () => {
        try {
          const cur = latestState.intersections[selectedId].approaches[d];

          await apiPost(`/api/intersections/${selectedId}/fault`, {
            direction: d,
            camera_online: cur.camera_online,
            loop_online: !cur.loop_online,
          });
        } catch (err) {
          console.error("Loop sensor control failed:", err);
        }
      });

      demandControlsEl.appendChild(row);
    });
  }

  function renderAuditLogs(events) {
    const filtered = logFilterSelectedOnly
      ? events.filter(
          (e) =>
            e.intersection_id === selectedId ||
            e.intersection_id === "NETWORK"
        )
      : events;

    auditLogBodyEl.innerHTML = "";

    filtered.forEach((ev) => {
      const tr = document.createElement("tr");
      const dt = new Date(ev.timestamp * 1000);
      const timeStr = dt.toLocaleTimeString([], { hour12: false });

      tr.innerHTML = `
        <td>${timeStr}</td>
        <td><strong>${ev.intersection_id}</strong></td>
        <td>${ev.actor}</td>
        <td>${ev.event_type}</td>
        <td>${ev.details}</td>
      `;

      auditLogBodyEl.appendChild(tr);
    });
  }

  // ---- Intersection Digital Twin Canvas ----
  function drawIntersectionCanvas(inter) {
    const ctx = interCtx;
    const W = interCanvas.width;
    const H = interCanvas.height;
    const cx = W / 2;
    const cy = H / 2;
    const roadHalf = 68;
    const laneOffset = 34;
    const boxHalf = 74;

    ctx.clearRect(0, 0, W, H);

    // Urban background terrain
    ctx.fillStyle = "#0b131e";
    ctx.fillRect(0, 0, W, H);

    // City blocks / sidewalk quadrants
    ctx.fillStyle = "#131e2e";

    const pad = 12;

    ctx.fillRect(
      pad, pad,
      cx - roadHalf - pad * 1.5,
      cy - roadHalf - pad * 1.5
    );

    ctx.fillRect(
      cx + roadHalf + pad * 0.5,
      pad,
      cx - roadHalf - pad * 1.5,
      cy - roadHalf - pad * 1.5
    );

    ctx.fillRect(
      pad,
      cy + roadHalf + pad * 0.5,
      cx - roadHalf - pad * 1.5,
      cy - roadHalf - pad * 1.5
    );

    ctx.fillRect(
      cx + roadHalf + pad * 0.5,
      cy + roadHalf + pad * 0.5,
      cx - roadHalf - pad * 1.5,
      cy - roadHalf - pad * 1.5
    );

    // Road asphalt
    ctx.fillStyle = "#1f2937";
    ctx.fillRect(cx - roadHalf, 0, roadHalf * 2, H);
    ctx.fillRect(0, cy - roadHalf, W, roadHalf * 2);

    // Intersection central box
    ctx.fillStyle = "#263244";
    ctx.fillRect(
      cx - roadHalf,
      cy - roadHalf,
      roadHalf * 2,
      roadHalf * 2
    );

    // Yellow center double lines
    ctx.strokeStyle = "#eab308";
    ctx.lineWidth = 2;

    [
      [cx - 2, 0, cx - 2, cy - boxHalf],
      [cx + 2, 0, cx + 2, cy - boxHalf],
      [cx - 2, cy + boxHalf, cx - 2, H],
      [cx + 2, cy + boxHalf, cx + 2, H],
      [0, cy - 2, cx - boxHalf, cy - 2],
      [0, cy + 2, cx - boxHalf, cy + 2],
      [cx + boxHalf, cy - 2, W, cy - 2],
      [cx + boxHalf, cy + 2, W, cy + 2],
    ].forEach(([x1, y1, x2, y2]) => {
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.stroke();
    });

    // Crosswalks
    ctx.fillStyle =
      inter.phase === "PED_SCRAMBLE"
        ? "rgba(56, 189, 248, 0.85)"
        : "rgba(226, 232, 240, 0.45)";

    for (let i = -roadHalf + 8; i <= roadHalf - 16; i += 16) {
      ctx.fillRect(cx + i, cy - boxHalf - 12, 9, 10);
      ctx.fillRect(cx + i, cy + boxHalf + 2, 9, 10);
      ctx.fillRect(cx - boxHalf - 12, cy + i, 10, 9);
      ctx.fillRect(cx + boxHalf + 2, cy + i, 10, 9);
    }

    // Stop lines - Indian Left-Hand Traffic
    ctx.strokeStyle = "#f8fafc";
    ctx.lineWidth = 3;
    ctx.beginPath();

    ctx.moveTo(cx, cy - boxHalf - 16);
    ctx.lineTo(cx + roadHalf, cy - boxHalf - 16);

    ctx.moveTo(cx - roadHalf, cy + boxHalf + 16);
    ctx.lineTo(cx, cy + boxHalf + 16);

    ctx.moveTo(cx - boxHalf - 16, cy - roadHalf);
    ctx.lineTo(cx - boxHalf - 16, cy);

    ctx.moveTo(cx + boxHalf + 16, cy);
    ctx.lineTo(cx + boxHalf + 16, cy + roadHalf);

    ctx.stroke();

    // Inductive Loop Sensors
    drawLoopSensor(
      ctx, cx + laneOffset, cy - boxHalf - 34,
      26, 14, inter.approaches.N
    );

    drawLoopSensor(
      ctx, cx - laneOffset, cy + boxHalf + 34,
      26, 14, inter.approaches.S
    );

    drawLoopSensor(
      ctx, cx - boxHalf - 34, cy - laneOffset,
      14, 26, inter.approaches.W
    );

    drawLoopSensor(
      ctx, cx + boxHalf + 34, cy + laneOffset,
      14, 26, inter.approaches.E
    );

    // Vehicles - Chennai Left-Hand Traffic
    const stopDistN = cy - boxHalf - 18;
    const stopDistS = H - (cy + boxHalf + 18);
    const stopDistW = cx - boxHalf - 18;
    const stopDistE = W - (cx + boxHalf + 18);

    inter.approaches.N.vehicles.forEach((v) => {
      const y = mapPosToCoord(v.pos, 0, stopDistN, H);
      drawVehicle(ctx, cx + laneOffset, y, Math.PI / 2, v);
    });

    inter.approaches.S.vehicles.forEach((v) => {
      const y = H - mapPosToCoord(v.pos, 0, stopDistS, H);
      drawVehicle(ctx, cx - laneOffset, y, -Math.PI / 2, v);
    });

    inter.approaches.W.vehicles.forEach((v) => {
      const x = mapPosToCoord(v.pos, 0, stopDistW, W);
      drawVehicle(ctx, x, cy - laneOffset, 0, v);
    });

    inter.approaches.E.vehicles.forEach((v) => {
      const x = W - mapPosToCoord(v.pos, 0, stopDistE, W);
      drawVehicle(ctx, x, cy + laneOffset, Math.PI, v);
    });

    // Signal Heads
    drawSignalHead(
      ctx, cx + roadHalf + 10, cy - boxHalf - 52,
      inter.approaches.N.signal, "N"
    );

    drawSignalHead(
      ctx, cx - roadHalf - 28, cy + boxHalf + 14,
      inter.approaches.S.signal, "S"
    );

    drawSignalHead(
      ctx, cx - boxHalf - 52, cy - roadHalf - 28,
      inter.approaches.W.signal, "W"
    );

    drawSignalHead(
      ctx, cx + boxHalf + 14, cy + roadHalf + 10,
      inter.approaches.E.signal, "E"
    );

    // Pedestrian Scramble Overlay
    if (inter.phase === "PED_SCRAMBLE") {
      ctx.fillStyle = "rgba(14, 165, 233, 0.18)";
      ctx.fillRect(
        cx - boxHalf, cy - boxHalf,
        boxHalf * 2, boxHalf * 2
      );

      ctx.fillStyle = "#e0f2fe";
      ctx.font = "bold 14px Inter, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("PEDESTRIAN WALK", cx, cy + 5);
    }

    // Approach Queue HUD labels
    drawApproachHud(
      ctx, cx + laneOffset + 56, 28,
      `N  Q:${inter.approaches.N.queue_count}`
    );

    drawApproachHud(
      ctx, cx - laneOffset - 56, H - 16,
      `S  Q:${inter.approaches.S.queue_count}`
    );

    drawApproachHud(
      ctx, 44, cy - laneOffset - 42,
      `W  Q:${inter.approaches.W.queue_count}`
    );

    drawApproachHud(
      ctx, W - 44, cy + laneOffset + 48,
      `E  Q:${inter.approaches.E.queue_count}`
    );

    // NE Monsoon rain streaks
    if (
      latestState &&
      latestState.simulation &&
      latestState.simulation.monsoon_rain
    ) {
      ctx.save();
      ctx.strokeStyle = "rgba(125, 211, 252, 0.25)";
      ctx.lineWidth = 1.2;

      for (let i = 0; i < 42; i++) {
        const rx = ((i * 73 + blinkPhase * 19) % W);
        const ry = ((i * 59 + blinkPhase * 27) % H);

        ctx.beginPath();
        ctx.moveTo(rx, ry);
        ctx.lineTo(rx - 6, ry + 14);
        ctx.stroke();
      }

      ctx.restore();
    }
  }

  function mapPosToCoord(pos, start, stopLineDist, totalSpan) {
    if (pos <= 0.98) {
      return start + (pos / 0.98) * stopLineDist;
    }

    const postFrac = (pos - 0.98) / 1.02;
    return stopLineDist + postFrac * (totalSpan - stopLineDist);
  }

  function drawLoopSensor(ctx, x, y, w, h, app) {
    ctx.save();

    const occupied = app.vehicles.some(
      (v) => v.pos >= 0.72 && v.pos <= 1.02
    );

    ctx.strokeStyle = !app.loop_online
      ? "#ef4444"
      : occupied
        ? "#22d3ee"
        : "rgba(148, 163, 184, 0.35)";

    ctx.lineWidth = occupied ? 2.2 : 1.3;
    ctx.strokeRect(x - w / 2, y - h / 2, w, h);

    ctx.restore();
  }

  function drawVehicle(ctx, x, y, angle, v) {
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angle);

    let len = 24;
    let wid = 13;
    let bodyColor = "#38bdf8";

    if (v.kind === "two_wheeler") {
      len = 15;
      wid = 7;
      bodyColor = "#cbd5e1";
    } else if (v.kind === "auto") {
      len = 19;
      wid = 11;
      bodyColor = "#facc15";
    } else if (v.kind === "suv") {
      len = 27;
      wid = 14;
      bodyColor = "#818cf8";
    } else if (v.kind === "bus") {
      len = 36;
      wid = 16;
      bodyColor = "#dc2626";
    } else if (v.kind === "truck") {
      len = 34;
      wid = 15;
      bodyColor = "#fb923c";
    } else if (v.kind === "emergency") {
      len = 32;
      wid = 15;
      bodyColor = "#f8fafc";
    }

    // Chassis
    ctx.fillStyle = bodyColor;
    ctx.beginPath();
    ctx.roundRect(-len / 2, -wid / 2, len, wid, 3);
    ctx.fill();

    // Auto-rickshaw hood and bus roof stripe
    if (v.kind === "auto") {
      ctx.fillStyle = "#1e293b";
      ctx.fillRect(
        -len / 2 + 1, -wid / 2 + 1.5,
        len * 0.45, wid - 3
      );
    } else if (v.kind === "bus") {
      ctx.fillStyle = "#f8fafc";
      ctx.fillRect(
        -len / 2 + 4, -wid / 2 + 4,
        len - 12, wid - 8
      );
    }

    // Windshield
    ctx.fillStyle = "#0f172a";
    ctx.fillRect(
      len * 0.12, -wid / 2 + 2,
      len * 0.22, wid - 4
    );

    // Headlights
    ctx.fillStyle = "#fef08a";
    ctx.fillRect(len / 2 - 2, -wid / 2 + 2, 2, 3);
    ctx.fillRect(len / 2 - 2, wid / 2 - 5, 2, 3);

    // Brake lights
    if (v.speed < 0.08) {
      ctx.fillStyle = "#ef4444";
      ctx.fillRect(-len / 2, -wid / 2 + 1.5, 2.5, 3.5);
      ctx.fillRect(-len / 2, wid / 2 - 5, 2.5, 3.5);
    }

    // Emergency lightbar
    if (v.kind === "emergency") {
      const flashRed = Math.floor(blinkPhase / 4) % 2 === 0;
      ctx.fillStyle = flashRed ? "#ef4444" : "#3b82f6";
      ctx.fillRect(-3, -wid / 2 + 2, 6, wid - 4);
    }

    ctx.restore();
  }

  function drawSignalHead(ctx, x, y, signal, label) {
    ctx.save();

    ctx.fillStyle = "#090d14";
    ctx.strokeStyle = "#334155";
    ctx.lineWidth = 1.5;

    ctx.beginPath();
    ctx.roundRect(x, y, 18, 42, 4);
    ctx.fill();
    ctx.stroke();

    const blinkOn = Math.floor(blinkPhase / 6) % 2 === 0;
    const redOn = signal === "RED";
    const amberOn =
      signal === "YELLOW" ||
      (signal === "FLASH_AMBER" && blinkOn);
    const greenOn = signal === "GREEN";

    drawLightBulb(
      ctx, x + 9, y + 8, 4,
      redOn ? "#ef4444" : "#3f1d1d", redOn
    );

    drawLightBulb(
      ctx, x + 9, y + 21, 4,
      amberOn ? "#f59e0b" : "#3d2c10", amberOn
    );

    drawLightBulb(
      ctx, x + 9, y + 34, 4,
      greenOn ? "#10b981" : "#113327", greenOn
    );

    ctx.fillStyle = "#94a3b8";
    ctx.font = "bold 10px Inter, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(label, x + 9, y - 4);

    ctx.restore();
  }

  function drawLightBulb(ctx, x, y, r, color, glow) {
    ctx.save();

    if (glow) {
      ctx.shadowColor = color;
      ctx.shadowBlur = 10;
    }

    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.fill();

    ctx.restore();
  }

  function drawApproachHud(ctx, x, y, text) {
    ctx.save();

    ctx.fillStyle = "rgba(15, 23, 42, 0.85)";
    ctx.strokeStyle = "#334155";
    ctx.lineWidth = 1;

    ctx.beginPath();
    ctx.roundRect(x - 32, y - 11, 64, 20, 4);
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = "#e2e8f0";
    ctx.font = "bold 11px Inter, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(text, x, y + 3);

    ctx.restore();
  }

  // ---- Real-Time Telemetry Chart ----
  function drawTelemetryChart() {
    const ctx = chartCtx;
    const W = chartCanvas.width;
    const H = chartCanvas.height;

    ctx.clearRect(0, 0, W, H);

    ctx.fillStyle = "#080d14";
    ctx.fillRect(0, 0, W, H);

    const padL = 36;
    const padR = 14;
    const padT = 14;
    const padB = 24;

    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    // Horizontal grid
    ctx.strokeStyle = "#1a2436";
    ctx.lineWidth = 1;
    ctx.fillStyle = "#64748b";
    ctx.font = "10px Inter, sans-serif";
    ctx.textAlign = "right";

    for (let i = 0; i <= 4; i++) {
      const y = padT + (plotH * i) / 4;

      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(W - padR, y);
      ctx.stroke();

      const val = Math.round(100 - i * 25);
      ctx.fillText(`${val}`, padL - 6, y + 3);
    }

    if (telemetryHistory.length < 2) {
      ctx.fillStyle = "#94a3b8";
      ctx.textAlign = "center";
      ctx.font = "12px Inter, sans-serif";
      ctx.fillText(
        "Collecting live telemetry samples...",
        W / 2,
        H / 2
      );
      return;
    }

    const drawSeries = (getter, color, maxVal) => {
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.beginPath();

      telemetryHistory.forEach((pt, idx) => {
        const x =
          padL + (idx / (telemetryHistory.length - 1)) * plotW;

        const norm = Math.min(
          1,
          Math.max(0, getter(pt) / maxVal)
        );

        const y = padT + plotH * (1 - norm);

        if (idx === 0) {
          ctx.moveTo(x, y);
        } else {
          ctx.lineTo(x, y);
        }
      });

      ctx.stroke();
    };

    drawSeries((p) => p.congestion_index, "#22d3ee", 100);
    drawSeries((p) => p.avg_wait_sec, "#f59e0b", 60);
    drawSeries((p) => p.throughput_per_min, "#10b981", 80);
  }

  // ---- Event Listeners ----

  presetSelect.addEventListener("change", async () => {
    try {
      const snapshot = await apiPost(
        "/api/simulation/preset",
        { preset: presetSelect.value }
      );

      handleStateUpdate(snapshot);
    } catch (err) {
      console.error("Preset update failed:", err);
    }
  });

  monsoonBtn.addEventListener("click", async () => {
    try {
      const nextRain = latestState
        ? !latestState.simulation.monsoon_rain
        : true;

      await apiPost("/api/simulation/control", {
        monsoon_rain: nextRain,
      });

      fetchInitialState();
    } catch (err) {
      console.error("Monsoon control failed:", err);
    }
  });

  document
    .getElementById("btn-all-adaptive")
    .addEventListener("click", async () => {
      try {
        await apiPost("/api/network/mode", {
          mode: "ADAPTIVE",
        });
      } catch (err) {
        console.error("Adaptive mode failed:", err);
      }
    });

  document
    .getElementById("btn-all-fixed")
    .addEventListener("click", async () => {
      try {
        await apiPost("/api/network/mode", {
          mode: "FIXED",
        });
      } catch (err) {
        console.error("Fixed mode failed:", err);
      }
    });

  pauseBtn.addEventListener("click", async () => {
    try {
      const isPaused = latestState
        ? !latestState.simulation.paused
        : true;

      await apiPost("/api/simulation/control", {
        paused: isPaused,
      });

      fetchInitialState();
    } catch (err) {
      console.error("Pause control failed:", err);
    }
  });

  speedButtons.querySelectorAll("button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await apiPost("/api/simulation/control", {
          speed_multiplier: parseFloat(btn.dataset.speed),
        });

        fetchInitialState();
      } catch (err) {
        console.error("Speed control failed:", err);
      }
    });
  });

  document.querySelectorAll(".mode-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await apiPost(
          `/api/intersections/${selectedId}/mode`,
          { mode: btn.dataset.mode }
        );
      } catch (err) {
        console.error("Intersection mode update failed:", err);
      }
    });
  });

  document.querySelectorAll(".btn-override").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await apiPost(
          `/api/intersections/${selectedId}/override`,
          { phase: btn.dataset.phase }
        );
      } catch (err) {
        console.error("Signal override failed:", err);
      }
    });
  });

  document.querySelectorAll("[data-evp]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await apiPost(
          `/api/intersections/${selectedId}/emergency`,
          { direction: btn.dataset.evp }
        );
      } catch (err) {
        console.error("Emergency preemption failed:", err);
      }
    });
  });

  document
    .getElementById("btn-ped-request")
    .addEventListener("click", async () => {
      try {
        await apiPost(
          `/api/intersections/${selectedId}/pedestrian`,
          {}
        );
      } catch (err) {
        console.error("Pedestrian request failed:", err);
      }
    });

  document.getElementById("btn-log-all").addEventListener("click", () => {
    logFilterSelectedOnly = false;

    document.getElementById("btn-log-all").classList.add("active");
    document.getElementById("btn-log-selected").classList.remove("active");

    if (latestState) {
      renderAuditLogs(latestState.recent_events || []);
    }
  });

  document
    .getElementById("btn-log-selected")
    .addEventListener("click", () => {
      logFilterSelectedOnly = true;

      document.getElementById("btn-log-selected").classList.add("active");
      document.getElementById("btn-log-all").classList.remove("active");

      if (latestState) {
        renderAuditLogs(latestState.recent_events || []);
      }
    });

  // Animation heartbeat for emergency lights and amber signals
  setInterval(() => {
    blinkPhase = (blinkPhase + 1) % 1000;

    if (latestState && latestState.intersections[selectedId]) {
      drawIntersectionCanvas(
        latestState.intersections[selectedId]
      );
    }
  }, 150);

  // Start frontend
  fetchInitialState();
  connectSSE();
})();
