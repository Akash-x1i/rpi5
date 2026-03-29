(function () {
  const chat = document.getElementById("chat");
  const btnRecord = document.getElementById("btnRecord");
  const recordLabel = document.getElementById("recordLabel");
  const statusEl = document.getElementById("status");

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
    div.textContent = "Transcribing…";
    chat.appendChild(div);
    chat.scrollTop = chat.scrollHeight;
    return div;
  }

  function appendAssistantText(text) {
    const div = document.createElement("div");
    div.className = "msg assistant";
    div.textContent = text || "(no speech detected)";
    chat.appendChild(div);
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
    setStatus("Sending…");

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

      appendAssistantText(data.text);
      setStatus("");
    } catch (e) {
      pending.remove();
      appendError("Network error — is the server running?");
      setStatus("");
    }
  }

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
