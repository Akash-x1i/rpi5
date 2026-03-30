(function () {
  const chat = document.getElementById("chat");
  const btnRecord = document.getElementById("btnRecord");
  const btnStop = document.getElementById("btnStop");
  const recordLabel = document.getElementById("recordLabel");
  const statusEl = document.getElementById("status");
  const autoStopToggle = document.getElementById("autoStopToggle");
  const simCanvas = document.getElementById("simCanvas");
  const simCtx = simCanvas ? simCanvas.getContext("2d") : null;

  /** Matches navigation.py geometry when API omits layers (cached static / old Pi). */
  const FLOOR_FALLBACK = {
    canvas: { width: 462, height: 472 },
    corridor_rects: [
      { x: 35.8, y: 154.56, w: 405.6, h: 59.28 },
      { x: 198.56, y: 213.84, w: 64.48, h: 131.56 },
      { x: 124.2, y: 345.4, w: 317.2, h: 43.16 },
    ],
    door_segments: [
      { x0: 72.2, y0: 154.56, x1: 103.4, y1: 154.56, kind: "single" },
      { x0: 212.6, y0: 154.56, x1: 254.2, y1: 154.56, kind: "double" },
      { x0: 347.8, y0: 154.56, x1: 394.6, y1: 154.56, kind: "double" },
      { x0: 212.6, y0: 213.84, x1: 249.0, y1: 213.84, kind: "double" },
      { x0: 223.0, y0: 345.4, x1: 238.6, y1: 345.4, kind: "single" },
      { x0: 176.2, y0: 388.56, x1: 264.6, y1: 388.56, kind: "double" },
      { x0: 306.2, y0: 388.56, x1: 410.2, y1: 388.56, kind: "double" },
      { x0: 283.84, y0: 428.6, x1: 292.16, y1: 428.6, kind: "double" },
    ],
  };

  function augmentSimForDrawing(sim) {
    if (!sim) return sim;
    var missCorr =
      (!sim.corridor_rects || !sim.corridor_rects.length) &&
      (!sim.corridors || !sim.corridors.length);
    var missDoors =
      (!sim.door_segments || !sim.door_segments.length) &&
      (!sim.doors || !sim.doors.length);
    var missCanvas = !sim.canvas || !(sim.canvas.width > 0);
    if (!missCorr && !missDoors && !missCanvas) return sim;
    var o = Object.assign({}, sim);
    if (missCorr) {
      o.corridor_rects = FLOOR_FALLBACK.corridor_rects.map(function (r) {
        return { x: r.x, y: r.y, w: r.w, h: r.h };
      });
    }
    if (missDoors) {
      o.door_segments = FLOOR_FALLBACK.door_segments.map(function (d) {
        return Object.assign({}, d);
      });
    }
    if (missCanvas) {
      o.canvas = Object.assign({}, FLOOR_FALLBACK.canvas);
    }
    return o;
  }

  function fitCanvasToContainer() {
    var wrap = document.querySelector(".sim-canvas-wrap");
    if (!wrap || !simCanvas) return;
    var cw = simCanvas.width;
    var ch = simCanvas.height;
    if (!cw || !ch) return;
    var ar = cw / ch;
    var rw = wrap.clientWidth;
    var rh = wrap.clientHeight;
    if (rw <= 0 || rh <= 0) return;
    var tw = rw;
    var th = tw / ar;
    if (th > rh) {
      th = rh;
      tw = th * ar;
    }
    simCanvas.style.width = Math.floor(tw) + "px";
    simCanvas.style.height = Math.floor(th) + "px";
  }

  let mediaRecorder = null;
  let chunks = [];
  let stream = null;
  let recording = false;

  function setStatus(text) {
    statusEl.textContent = text || "";
  }

  function pickMimeType() {
    const types = [
      "audio/webm;codecs=opus",
      "audio/webm",
      "audio/ogg;codecs=opus",
      "audio/mp4",
    ];
    for (const t of types) {
      if (MediaRecorder.isTypeSupported(t)) return t;
    }
    return "";
  }

  function appendUserVoice() {
    const div = document.createElement("div");
    div.className = "msg user";
    div.innerHTML =
      '<div class="msg-label">You · voice message</div><div>Recording sent…</div>';
    chat.appendChild(div);
    chat.scrollTop = chat.scrollHeight;
    return div;
  }

  function appendAssistantPending() {
    const div = document.createElement("div");
    div.className = "msg assistant pending";
    div.textContent = "Working…";
    chat.appendChild(div);
    chat.scrollTop = chat.scrollHeight;
    return div;
  }

  function sleep(ms) {
    return new Promise(function (resolve) {
      setTimeout(resolve, ms);
    });
  }

  function waitUntil(performanceTime) {
    return new Promise(function (resolve) {
      function tick() {
        if (performance.now() >= performanceTime) resolve();
        else requestAnimationFrame(tick);
      }
      tick();
    });
  }

  function segmentsToMotionTimeline(segments) {
    if (!segments || !segments.length) return [];
    return segments
      .map(function (seg) {
        if (seg.type === "turn") {
          return {
            kind: "turn",
            command: seg.command,
            duration_ms: seg.duration_ms || 0,
            uart_index: seg.uart_index,
          };
        }
        if (seg.type === "move") {
          return {
            kind: "move",
            duration_ms: seg.duration_ms || 0,
            uart_index: seg.uart_index,
            x0: seg.x0,
            y0: seg.y0,
            x1: seg.x1,
            y1: seg.y1,
          };
        }
        if (seg.type === "stop") {
          return {
            kind: "stop",
            duration_ms: seg.duration_ms || 0,
            uart_index: seg.uart_index,
          };
        }
        return null;
      })
      .filter(Boolean);
  }

  function buildTimelineFromSteps(steps, sim) {
    if (!steps || !steps.length) return [];
    const rs = sim.robot_start || { x: 0, y: 0 };
    let x = rs.x;
    let y = rs.y;
    let heading = sim.heading_start_deg || 0;
    const scale = sim.scale_px_per_m || 50;
    const mps =
      sim.timing && typeof sim.timing.robot_speed_mps === "number"
        ? sim.timing.robot_speed_mps
        : 1;
    const tl = [];
    for (let ui = 0; ui < steps.length; ui++) {
      const st = steps[ui];
      const cmd = (st.command || "").toUpperCase();
      const d = Math.max(0, parseInt(st.delay_ms, 10) || 0);
      if (cmd === "TURNL" || cmd === "TURNR") {
        tl.push({
          kind: "turn",
          command: cmd,
          duration_ms: d,
          uart_index: ui,
        });
        heading += cmd === "TURNR" ? 90 : -90;
      } else if (cmd === "GOFWD" || cmd === "GOBCK") {
        const distM = (mps * d) / 1000;
        const distPx = distM * scale * (cmd === "GOBCK" ? -1 : 1);
        const rad = (heading * Math.PI) / 180;
        const x1 = x + distPx * Math.cos(rad);
        const y1 = y + distPx * Math.sin(rad);
        tl.push({
          kind: "move",
          duration_ms: d,
          uart_index: ui,
          x0: x,
          y0: y,
          x1: x1,
          y1: y1,
        });
        x = x1;
        y = y1;
      } else if (cmd === "STOPX") {
        tl.push({ kind: "stop", duration_ms: d, uart_index: ui });
      }
    }
    return tl;
  }

  function motionTimelineForPlayback(sim, voiceSteps) {
    if (sim.motion_timeline && sim.motion_timeline.length)
      return sim.motion_timeline;
    if (sim.segments && sim.segments.length)
      return segmentsToMotionTimeline(sim.segments);
    if (voiceSteps && voiceSteps.length) return buildTimelineFromSteps(voiceSteps, sim);
    return [];
  }

  function applyCanvasFromSim(sim) {
    if (!simCanvas || !sim) return;
    var c = sim.canvas;
    if (c && c.width > 0 && c.height > 0) {
      if (simCanvas.width !== c.width || simCanvas.height !== c.height) {
        simCanvas.width = c.width;
        simCanvas.height = c.height;
      }
    }
  }

  function drawDoorSegments(ctx, segments) {
    (segments || []).forEach(function (d) {
      var x0 = d.x0;
      var y0 = d.y0;
      var x1 = d.x1;
      var y1 = d.y1;
      var kind = d.kind === "double" ? "double" : "single";
      var dx = x1 - x0;
      var dy = y1 - y0;
      var len = Math.hypot(dx, dy) || 1;
      var horiz = Math.abs(dy) <= Math.abs(dx) * 0.15;
      ctx.strokeStyle = "#1e2d3d";
      ctx.lineWidth = 9;
      ctx.lineCap = "butt";
      ctx.beginPath();
      ctx.moveTo(x0, y0);
      ctx.lineTo(x1, y1);
      ctx.stroke();
      ctx.fillStyle = "#6e5438";
      ctx.strokeStyle = "#3d2e1f";
      ctx.lineWidth = 1;
      var dep = 8;
      if (horiz) {
        var lo = Math.min(x0, x1);
        var hi = Math.max(x0, x1);
        var y = (y0 + y1) / 2;
        if (kind === "double") {
          var mid = (lo + hi) / 2;
          ctx.fillRect(lo + 1, y - dep / 2, mid - lo - 2, dep);
          ctx.strokeRect(lo + 1, y - dep / 2, mid - lo - 2, dep);
          ctx.fillRect(mid + 1, y - dep / 2, hi - mid - 2, dep);
          ctx.strokeRect(mid + 1, y - dep / 2, hi - mid - 2, dep);
        } else {
          var pad = len * 0.12;
          ctx.fillRect(lo + pad, y - dep / 2, len - 2 * pad, dep);
          ctx.strokeRect(lo + pad, y - dep / 2, len - 2 * pad, dep);
        }
      } else {
        var x = (x0 + x1) / 2;
        var lo = Math.min(y0, y1);
        var hi = Math.max(y0, y1);
        if (kind === "double") {
          var mid = (lo + hi) / 2;
          ctx.fillRect(x - dep / 2, lo + 1, dep, mid - lo - 2);
          ctx.strokeRect(x - dep / 2, lo + 1, dep, mid - lo - 2);
          ctx.fillRect(x - dep / 2, mid + 1, dep, hi - mid - 2);
          ctx.strokeRect(x - dep / 2, mid + 1, dep, hi - mid - 2);
        } else {
          var pad2 = len * 0.12;
          ctx.fillRect(x - dep / 2, lo + pad2, dep, len - 2 * pad2);
          ctx.strokeRect(x - dep / 2, lo + pad2, dep, len - 2 * pad2);
        }
      }
    });
  }

  function drawSimulationFrame(sim, rx, ry, headingDeg) {
    if (!simCtx || !simCanvas || !sim) return;
    var dsim = augmentSimForDrawing(sim);
    applyCanvasFromSim(dsim);
    var w = simCanvas.width;
    var h = simCanvas.height;
    simCtx.fillStyle = "#0c1218";
    simCtx.fillRect(0, 0, w, h);
    if (dsim.corridor_rects && dsim.corridor_rects.length) {
      simCtx.fillStyle = "#1a2838";
      simCtx.strokeStyle = "#2a3d52";
      simCtx.lineWidth = 1;
      dsim.corridor_rects.forEach(function (cr) {
        simCtx.fillRect(cr.x, cr.y, cr.w, cr.h);
        simCtx.strokeRect(cr.x, cr.y, cr.w, cr.h);
      });
    } else {
      simCtx.lineWidth = 10;
      simCtx.lineCap = "round";
      simCtx.strokeStyle = "#1a2332";
      (dsim.corridors || []).forEach(function (c) {
        simCtx.beginPath();
        simCtx.moveTo(c.x0, c.y0);
        simCtx.lineTo(c.x1, c.y1);
        simCtx.stroke();
      });
    }
    (dsim.rooms || []).forEach(function (r) {
      simCtx.fillStyle = "#222e40";
      simCtx.fillRect(r.x, r.y, r.w, r.h);
      simCtx.strokeStyle = "#5a6d82";
      simCtx.lineWidth = 3;
      simCtx.strokeRect(r.x, r.y, r.w, r.h);
      simCtx.fillStyle = "#b8c5d6";
      simCtx.font = "600 15px system-ui,Segoe UI,sans-serif";
      simCtx.fillText(r.id, r.x + 10, r.y + 26);
    });
    if (dsim.door_segments && dsim.door_segments.length) {
      drawDoorSegments(simCtx, dsim.door_segments);
    } else {
      (dsim.doors || []).forEach(function (d) {
        var s = 9;
        simCtx.fillStyle = "#c4a35a";
        simCtx.fillRect(d.x - s / 2, d.y - s / 2, s, s);
        simCtx.strokeStyle = "#8b7355";
        simCtx.lineWidth = 1;
        simCtx.strokeRect(d.x - s / 2, d.y - s / 2, s, s);
      });
    }
    const pathRooms = dsim.path_rooms || [];
    if (pathRooms.length > 1) {
      simCtx.setLineDash([6, 6]);
      simCtx.strokeStyle = "#5b8abf";
      simCtx.lineWidth = 2;
      simCtx.beginPath();
      let first = true;
      pathRooms.forEach(function (rid) {
        const room = (dsim.rooms || []).find(function (x) {
          return x.id === rid;
        });
        if (!room) return;
        const cx = room.x + room.w / 2;
        const cy = room.y + room.h / 2;
        if (first) {
          simCtx.moveTo(cx, cy);
          first = false;
        } else simCtx.lineTo(cx, cy);
      });
      simCtx.stroke();
      simCtx.setLineDash([]);
    }
    simCtx.save();
    simCtx.translate(rx, ry);
    simCtx.rotate((headingDeg * Math.PI) / 180);
    simCtx.fillStyle = "#22c55e";
    simCtx.beginPath();
    simCtx.moveTo(14, 0);
    simCtx.lineTo(-10, -9);
    simCtx.lineTo(-10, 9);
    simCtx.closePath();
    simCtx.fill();
    simCtx.restore();
  }

  function animateMoveClocked(
    sim,
    x0,
    y0,
    x1,
    y1,
    tStart,
    tEnd,
    heading
  ) {
    const dur = Math.max(0, tEnd - tStart);
    if (dur <= 0) {
      drawSimulationFrame(sim, x1, y1, heading);
      return Promise.resolve();
    }
    return new Promise(function (resolve) {
      function frame() {
        const now = performance.now();
        const u = Math.min(1, Math.max(0, (now - tStart) / dur));
        const xa = x0 + (x1 - x0) * u;
        const ya = y0 + (y1 - y0) * u;
        drawSimulationFrame(sim, xa, ya, heading);
        if (u < 1) requestAnimationFrame(frame);
        else resolve();
      }
      requestAnimationFrame(frame);
    });
  }

  /**
   * Drive the map on a shared wall-clock origin so segment lengths match UART delay_ms.
   * Run with Promise.all(execRobot, this) where exec uses the same step list in one batch.
   */
  async function playSimulationClocked(sim, tWall0, voiceSteps) {
    if (!sim || !simCtx) return;
    const tl = motionTimelineForPlayback(sim, voiceSteps || []);
    const rs = sim.robot_start || { x: 0, y: 0 };
    let x = rs.x;
    let y = rs.y;
    let heading = sim.heading_start_deg || 0;
    drawSimulationFrame(sim, x, y, heading);
    requestAnimationFrame(fitCanvasToContainer);
    let tCursor = tWall0;
    for (let i = 0; i < tl.length; i++) {
      const ev = tl[i];
      const d = ev.duration_ms || 0;
      const tStart = tCursor;
      const tSegEnd = tStart + d;
      tCursor = tSegEnd;
      if (ev.kind === "turn") {
        await waitUntil(tSegEnd);
        heading += ev.command === "TURNR" ? 90 : -90;
        drawSimulationFrame(sim, x, y, heading);
      } else if (ev.kind === "move") {
        await animateMoveClocked(
          sim,
          ev.x0,
          ev.y0,
          ev.x1,
          ev.y1,
          tStart,
          tSegEnd,
          heading
        );
        x = ev.x1;
        y = ev.y1;
      } else if (ev.kind === "stop") {
        await waitUntil(tSegEnd);
        break;
      }
    }
    drawSimulationFrame(sim, x, y, heading);
  }

  async function runPlanOnRobotAndSim(data) {
    const g = data.gemini;
    const sim = data.simulation;
    if (!g || !g.steps || !g.steps.length) {
      if (sim) {
        drawSimulationFrame(
          sim,
          sim.robot_start.x,
          sim.robot_start.y,
          sim.heading_start_deg || 0
        );
      }
      return;
    }
    const payload = {
      steps: g.steps.map(function (s) {
        const o = { command: s.command, delay_ms: s.delay_ms };
        if (s.state_after && typeof s.state_after === "object") {
          o.state_after = s.state_after;
        }
        return o;
      }),
      navigation_end_state: data.navigation_end_state || null,
    };
    async function execRobot() {
      if (!data.robot_can_execute) return;
      const res = await fetch("/api/execute_steps", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        const t = await res.text();
        throw new Error(t || res.statusText);
      }
    }
    try {
      var tAlign = performance.now();
      await Promise.all([
        execRobot(),
        playSimulationClocked(sim, tAlign, g.steps),
      ]);
    } catch (e) {
      appendError(
        "Robot run failed (simulation may have finished): " +
          (e.message || String(e))
      );
    }
    try {
      const fr = await fetch("/api/floorplan");
      const fresh = await fr.json();
      drawSimulationFrame(
        fresh,
        fresh.robot_start.x,
        fresh.robot_start.y,
        fresh.heading_start_deg || 0
      );
      requestAnimationFrame(fitCanvasToContainer);
    } catch (e2) {}
  }

  async function loadFloorplan() {
    try {
      const r = await fetch("/api/floorplan");
      const sim = await r.json();
      drawSimulationFrame(
        sim,
        sim.robot_start.x,
        sim.robot_start.y,
        sim.heading_start_deg || 0
      );
    } catch (e) {}
    requestAnimationFrame(fitCanvasToContainer);
  }

  function detailToString(detail) {
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail) && detail.length)
      return detail.map((x) => x.msg || JSON.stringify(x)).join(" ");
    return "";
  }

  function appendAssistantResult(data) {
    if (data.gemini_error) {
      const err = document.createElement("div");
      err.className = "msg assistant error";
      err.textContent =
        "Could not plan that. " + (data.gemini_error || "Try again.");
      chat.appendChild(err);
      chat.scrollTop = chat.scrollHeight;
      return;
    }

    if (!data.gemini) {
      const div = document.createElement("div");
      div.className = "msg assistant";
      var loc =
        data.robot_context && data.robot_context.summary
          ? " " + data.robot_context.summary
          : "";
      div.textContent =
        data.text && data.text.trim()
          ? "Nothing to do for that." + loc
          : "No speech detected." + loc;
      chat.appendChild(div);
      if (data.uart_error) {
        const ue = document.createElement("div");
        ue.className = "msg assistant error";
        ue.textContent =
          "Could not run the plan: " + data.uart_error;
        chat.appendChild(ue);
      }
      chat.scrollTop = chat.scrollHeight;
      return;
    }

    const g = data.gemini;
    const gm = document.createElement("div");
    gm.className = "msg assistant plan";
    const sum = document.createElement("div");
    sum.textContent = g.summary || "Done.";
    gm.appendChild(sum);

    const metaLines = [];
    if (data.robot_context && data.robot_context.summary)
      metaLines.push("Position (before this reply): " + data.robot_context.summary);
    if (g.navigation_target)
      metaLines.push("Route to room " + g.navigation_target);
    if (g.navigation_error) metaLines.push("Map: " + g.navigation_error);
    if (g.intent) metaLines.push("Intent: " + g.intent);
    if (g.context_notes) metaLines.push(g.context_notes);
    if (Array.isArray(g.steps) && g.steps.length) {
      metaLines.push(
        "Steps: " +
          g.steps
            .map(function (s) {
              return (
                (s.command || "?") + " (" + (s.delay_ms ?? 0) + " ms)"
              );
            })
            .join(" → ")
      );
    }
    if (metaLines.length) {
      const meta = document.createElement("div");
      meta.className = "plan-meta";
      meta.textContent = metaLines.join("\n");
      gm.appendChild(meta);
    }
    chat.appendChild(gm);

    if (data.uart_error) {
      const ue = document.createElement("div");
      ue.className = "msg assistant error";
      ue.textContent = "Could not run the plan: " + data.uart_error;
      chat.appendChild(ue);
    }

    chat.scrollTop = chat.scrollHeight;
  }

  function appendError(msg) {
    const div = document.createElement("div");
    div.className = "msg assistant error";
    div.textContent = msg;
    chat.appendChild(div);
    chat.scrollTop = chat.scrollHeight;
  }

  function ensureHintGone() {
    const hint = chat.querySelector(".empty-hint");
    if (hint) hint.remove();
  }

  function showEmptyHint() {
    if (chat.children.length) return;
    const div = document.createElement("div");
    div.className = "empty-hint";
    div.textContent = "Hold the button below and speak, then release to send.";
    chat.appendChild(div);
  }

  showEmptyHint();
  loadFloorplan();

  var simWrapEl = document.querySelector(".sim-canvas-wrap");
  if (simWrapEl && typeof ResizeObserver !== "undefined") {
    new ResizeObserver(function () {
      fitCanvasToContainer();
    }).observe(simWrapEl);
  }

  async function startRecording() {
    if (recording) return;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
        },
      });
    } catch (e) {
      appendError("Microphone permission denied or unavailable.");
      setStatus("");
      return;
    }

    const mime = pickMimeType();
    try {
      mediaRecorder = mime
        ? new MediaRecorder(stream, { mimeType: mime })
        : new MediaRecorder(stream);
    } catch {
      mediaRecorder = new MediaRecorder(stream);
    }

    chunks = [];
    mediaRecorder.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) chunks.push(ev.data);
    };

    mediaRecorder.onerror = () => {
      setStatus("");
      appendError("Recording error.");
    };

    mediaRecorder.start(100);
    recording = true;
    btnRecord.classList.add("recording");
    btnRecord.setAttribute("aria-pressed", "true");
    recordLabel.textContent = "Release to send";
    setStatus("Listening…");
  }

  function stopStream() {
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      stream = null;
    }
  }

  async function stopRecordingAndSend() {
    if (!recording || !mediaRecorder) return;

    recording = false;
    btnRecord.classList.remove("recording");
    btnRecord.setAttribute("aria-pressed", "false");
    recordLabel.textContent = "Hold to talk";
    setStatus("");

    const mr = mediaRecorder;
    mediaRecorder = null;

    await new Promise((resolve) => {
      mr.onstop = resolve;
      try {
        mr.stop();
      } catch {
        resolve();
      }
    });
    stopStream();

    const blob = new Blob(chunks, { type: mr.mimeType || "audio/webm" });
    chunks = [];

    if (!blob.size) {
      setStatus("");
      appendError("Recording was empty.");
      return;
    }

    ensureHintGone();
    appendUserVoice();
    const pending = appendAssistantPending();

    const ext = blob.type.includes("webm")
      ? ".webm"
      : blob.type.includes("ogg")
        ? ".ogg"
        : blob.type.includes("mp4")
          ? ".m4a"
          : ".webm";
    const form = new FormData();
    form.append("audio", blob, `recording${ext}`);
    form.append(
      "auto_stop",
      autoStopToggle && autoStopToggle.checked ? "1" : "0"
    );

    try {
      const res = await fetch("/api/transcribe", {
        method: "POST",
        body: form,
      });
      const data = await res.json().catch(() => ({}));
      pending.remove();

      if (!res.ok) {
        let errMsg = res.statusText || "Transcription failed.";
        const d = data.detail;
        if (typeof d === "string") errMsg = d;
        else if (Array.isArray(d) && d.length)
          errMsg = d.map((x) => x.msg || JSON.stringify(x)).join(" ");
        appendError(errMsg);
        setStatus("");
        return;
      }

      appendAssistantResult(data);
      setStatus("Running plan…");
      await runPlanOnRobotAndSim(data);
      setStatus("");
    } catch (e) {
      pending.remove();
      appendError("Network error — is the server running?");
      setStatus("");
    }
  }

  btnStop.addEventListener("click", async () => {
    btnStop.disabled = true;
    setStatus("Sending stop…");
    try {
      const res = await fetch("/api/stop_robot", { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const msg =
          detailToString(data.detail) || res.statusText || "Stop failed.";
        appendError(msg);
        setStatus("");
      } else {
        setStatus("Stop sent.");
        setTimeout(function () {
          setStatus("");
        }, 2200);
      }
    } catch (e) {
      appendError("Network error — could not send stop.");
      setStatus("");
    } finally {
      btnStop.disabled = false;
    }
  });

  btnRecord.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    startRecording();
  });

  btnRecord.addEventListener("pointerup", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    stopRecordingAndSend();
  });

  btnRecord.addEventListener("pointerleave", (e) => {
    if (recording && e.buttons === 0) stopRecordingAndSend();
  });

  btnRecord.addEventListener("keydown", (e) => {
    if (e.key === " " || e.key === "Enter") {
      e.preventDefault();
      if (!recording) startRecording();
    }
  });

  btnRecord.addEventListener("keyup", (e) => {
    if (e.key === " " || e.key === "Enter") {
      e.preventDefault();
      stopRecordingAndSend();
    }
  });
})();
