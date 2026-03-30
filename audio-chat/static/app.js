(function () {
  const chat = document.getElementById("chat");
  const btnRecord = document.getElementById("btnRecord");
  const btnStop = document.getElementById("btnStop");
  const recordLabel = document.getElementById("recordLabel");
  const statusEl = document.getElementById("status");
  const autoStopToggle = document.getElementById("autoStopToggle");
  const simCanvas = document.getElementById("simCanvas");
  const simCtx = simCanvas ? simCanvas.getContext("2d") : null;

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

  function drawSimulationFrame(sim, rx, ry, headingDeg) {
    if (!simCtx || !simCanvas || !sim) return;
    const w = simCanvas.width;
    const h = simCanvas.height;
    simCtx.fillStyle = "#0a0e14";
    simCtx.fillRect(0, 0, w, h);
    simCtx.lineWidth = 10;
    simCtx.lineCap = "round";
    simCtx.strokeStyle = "#1a2332";
    (sim.corridors || []).forEach(function (c) {
      simCtx.beginPath();
      simCtx.moveTo(c.x0, c.y0);
      simCtx.lineTo(c.x1, c.y1);
      simCtx.stroke();
    });
    simCtx.strokeStyle = "#2d3a4d";
    simCtx.lineWidth = 2;
    (sim.rooms || []).forEach(function (r) {
      simCtx.strokeRect(r.x, r.y, r.w, r.h);
      simCtx.fillStyle = "#8b9cb3";
      simCtx.font = "14px system-ui,Segoe UI,sans-serif";
      simCtx.fillText(r.id, r.x + 8, r.y + 22);
    });
    (sim.doors || []).forEach(function (d) {
      const s = 9;
      simCtx.fillStyle = "#c4a35a";
      simCtx.fillRect(d.x - s / 2, d.y - s / 2, s, s);
      simCtx.strokeStyle = "#8b7355";
      simCtx.lineWidth = 1;
      simCtx.strokeRect(d.x - s / 2, d.y - s / 2, s, s);
    });
    const pathRooms = sim.path_rooms || [];
    if (pathRooms.length > 1) {
      simCtx.setLineDash([6, 6]);
      simCtx.strokeStyle = "#3d5a80";
      simCtx.beginPath();
      let first = true;
      pathRooms.forEach(function (rid) {
        const room = (sim.rooms || []).find(function (x) {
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

  async function animateMove(sim, x0, y0, x1, y1, ms, heading) {
    if (ms <= 0) {
      drawSimulationFrame(sim, x1, y1, heading);
      return;
    }
    const t0 = performance.now();
    return new Promise(function (resolve) {
      function frame(now) {
        const u = Math.min(1, (now - t0) / ms);
        const x = x0 + (x1 - x0) * u;
        const y = y0 + (y1 - y0) * u;
        drawSimulationFrame(sim, x, y, heading);
        if (u < 1) requestAnimationFrame(frame);
        else resolve();
      }
      requestAnimationFrame(frame);
    });
  }

  async function playSimulation(sim) {
    if (!sim || !simCtx) return;
    const rs = sim.robot_start || { x: 0, y: 0 };
    let x = rs.x;
    let y = rs.y;
    let heading = sim.heading_start_deg || 0;
    drawSimulationFrame(sim, x, y, heading);
    const segs = sim.segments || [];
    for (let i = 0; i < segs.length; i++) {
      const seg = segs[i];
      if (seg.type === "turn") {
        await sleep(seg.duration_ms || 0);
        heading += seg.command === "TURNR" ? 90 : -90;
        drawSimulationFrame(sim, x, y, heading);
      } else if (seg.type === "move") {
        await animateMove(
          sim,
          x,
          y,
          seg.x1,
          seg.y1,
          seg.duration_ms || 0,
          heading
        );
        x = seg.x1;
        y = seg.y1;
      } else if (seg.type === "stop") {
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
      await Promise.all([execRobot(), playSimulation(sim)]);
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
      div.textContent =
        data.text && data.text.trim()
          ? "Nothing to do for that."
          : "No speech detected.";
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
